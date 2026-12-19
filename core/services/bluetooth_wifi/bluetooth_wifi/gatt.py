import asyncio
import time
from typing import TYPE_CHECKING, Any, Coroutine, Dict, List, Optional, Set, Union

from bluetooth_wifi.protocol import (
    COMMAND_CHAR_UUID,
    SERVICE_UUID,
    STATUS_CHAR_UUID,
    ChunkedWriteBuffer,
    CommandHandler,
    InvalidWriteOffset,
    WriteBufferOverflow,
    slice_for_offset,
)
from dbus_next.aio.message_bus import MessageBus
from dbus_next.constants import PropertyAccess
from dbus_next.errors import DBusError
from dbus_next.message import Message
from dbus_next.service import ServiceInterface, dbus_property, method
from dbus_next.signature import Variant
from loguru import logger

GATT_SERVICE_IFACE = "org.bluez.GattService1"
GATT_CHRC_IFACE = "org.bluez.GattCharacteristic1"
LE_ADV_IFACE = "org.bluez.LEAdvertisement1"
DBUS_PROP_IFACE = "org.freedesktop.DBus.Properties"

BLUEZ_ERROR_FAILED = "org.bluez.Error.Failed"
BLUEZ_ERROR_INVALID_OFFSET = "org.bluez.Error.InvalidOffset"
BLUEZ_ERROR_INVALID_VALUE_LENGTH = "org.bluez.Error.InvalidValueLength"

# dbus-next answers GetManagedObjects with every object exported below the requested path,
# so the advertisement lives outside the GATT application subtree.
APP_PATH = "/org/blueos/bluetooth_wifi/gatt"
SERVICE_PATH = f"{APP_PATH}/service0"
STATUS_CHAR_PATH = f"{SERVICE_PATH}/char0"
COMMAND_CHAR_PATH = f"{SERVICE_PATH}/char1"
ADV_PATH = "/org/blueos/bluetooth_wifi/advertisement0"

STATUS_FLAGS = ["read", "notify"]
COMMAND_FLAGS = ["encrypt-authenticated-write"]
UNENCRYPTED_COMMAND_FLAGS = ["write"]

READ_SNAPSHOT_TTL_S = 2.0
NOTIFY_POLL_INTERVAL_S = 10.0
MAX_TRACKED_WRITERS = 16

# dbus-next reads D-Bus signatures from the annotations at runtime, while mypy needs Python types.
if TYPE_CHECKING:
    Bool = bool
    Bytes = bytes
    ObjectPath = str
    ObjectPaths = List[str]
    Options = Dict[str, Variant]
    Str = str
    Strs = List[str]
else:
    Bool = "b"
    Bytes = "ay"
    ObjectPath = "o"
    ObjectPaths = "ao"
    Options = "a{sv}"
    Str = "s"
    Strs = "as"


def option(options: Dict[str, Variant], key: str, default: Any) -> Any:
    variant = options.get(key)
    return default if variant is None else variant.value


class BackgroundTasks:
    def __init__(self) -> None:
        self._tasks: Set["asyncio.Task[None]"] = set()

    def spawn(self, coroutine: Coroutine[Any, Any, None]) -> "asyncio.Task[None]":
        task = asyncio.create_task(coroutine)
        self._tasks.add(task)
        task.add_done_callback(self._tasks.discard)
        return task

    def cancel(self) -> None:
        for task in list(self._tasks):
            task.cancel()


class GattService(ServiceInterface):
    def __init__(self, path: str, uuid: str, characteristic_paths: List[str]) -> None:
        super().__init__(GATT_SERVICE_IFACE)
        self.path = path
        self.uuid = uuid
        self.characteristic_paths = characteristic_paths

    @dbus_property(access=PropertyAccess.READ)
    def UUID(self) -> Str:
        return self.uuid

    @dbus_property(access=PropertyAccess.READ)
    def Primary(self) -> Bool:
        return True

    @dbus_property(access=PropertyAccess.READ)
    def Characteristics(self) -> ObjectPaths:
        return self.characteristic_paths


class Characteristic(ServiceInterface):
    def __init__(self, path: str, uuid: str, flags: List[str], service_path: str) -> None:
        super().__init__(GATT_CHRC_IFACE)
        self.tasks = BackgroundTasks()
        self.path = path
        self.uuid = uuid
        self.flags = flags
        self.service_path = service_path

    @dbus_property(access=PropertyAccess.READ)
    def UUID(self) -> Str:
        return self.uuid

    @dbus_property(access=PropertyAccess.READ)
    def Service(self) -> ObjectPath:
        return self.service_path

    @dbus_property(access=PropertyAccess.READ)
    def Flags(self) -> Strs:
        return self.flags


class StatusCharacteristic(Characteristic):
    """Read/notify compact JSON status."""

    def __init__(self, bus: MessageBus, handler: CommandHandler) -> None:
        super().__init__(STATUS_CHAR_PATH, STATUS_CHAR_UUID, STATUS_FLAGS, SERVICE_PATH)
        self._bus = bus
        self._handler = handler
        self.notifying = False
        self._snapshot: Optional[bytes] = None
        self._snapshot_time = 0.0
        self._last_notified: Optional[bytes] = None
        self._poll_task: Optional["asyncio.Task[None]"] = None

    async def build_payload(self) -> bytes:
        payload = await self._handler.build_status_payload()
        self._snapshot = payload
        self._snapshot_time = time.monotonic()
        return payload

    def _recent_snapshot(self) -> Optional[bytes]:
        if self._snapshot is not None and time.monotonic() - self._snapshot_time <= READ_SNAPSHOT_TTL_S:
            return self._snapshot
        return None

    @method()
    async def ReadValue(self, options: Options) -> Bytes:
        offset = int(option(options, "offset", 0))
        # Continuation reads (Read Blob) must see the same bytes as the first
        # read, so they are served from the snapshot taken at offset 0.
        payload = self._recent_snapshot() if offset > 0 else None
        if payload is None:
            try:
                payload = await self.build_payload()
            except Exception as error:
                logger.exception("Failed to build status payload")
                raise DBusError(BLUEZ_ERROR_FAILED, "status unavailable") from error  # type: ignore[no-untyped-call]
        try:
            return slice_for_offset(payload, offset)
        except ValueError as error:
            raise DBusError(BLUEZ_ERROR_INVALID_OFFSET, str(error)) from error  # type: ignore[no-untyped-call]

    @method()
    def StartNotify(self) -> None:
        if self.notifying:
            return
        logger.info("Status notifications enabled")
        self.notifying = True
        self._last_notified = None
        self._poll_task = self.tasks.spawn(self._poll())
        self.tasks.spawn(self.refresh(force=True))

    @method()
    def StopNotify(self) -> None:
        if not self.notifying:
            return
        logger.info("Status notifications disabled")
        self.notifying = False
        if self._poll_task is not None:
            self._poll_task.cancel()
            self._poll_task = None

    async def _poll(self) -> None:
        while True:
            await asyncio.sleep(NOTIFY_POLL_INTERVAL_S)
            await self.refresh(force=False)

    async def refresh(self, force: bool) -> None:
        """Fetch fresh status and notify subscribers."""
        try:
            payload = await self.build_payload()
        except Exception:
            logger.exception("Failed to build status payload")
            return
        if not self.notifying or (not force and payload == self._last_notified):
            return
        self._last_notified = payload
        if not self._bus.connected:
            return
        # BlueZ truncates notifications to ATT MTU - 3; clients should
        # re-read the characteristic if the notification is not valid JSON.
        self._bus.send(
            Message.new_signal(
                self.path,
                DBUS_PROP_IFACE,
                "PropertiesChanged",
                "sa{sv}as",
                [GATT_CHRC_IFACE, {"Value": Variant("ay", payload)}, []],
            )
        )


class CommandCharacteristic(Characteristic):
    def __init__(
        self,
        handler: CommandHandler,
        status: StatusCharacteristic,
        allow_unencrypted: bool,
    ) -> None:
        flags = UNENCRYPTED_COMMAND_FLAGS if allow_unencrypted else COMMAND_FLAGS
        super().__init__(COMMAND_CHAR_PATH, COMMAND_CHAR_UUID, flags, SERVICE_PATH)
        self._handler = handler
        self._status = status
        self._buffers: Dict[str, ChunkedWriteBuffer] = {}

    def _buffer_for(self, device: str) -> ChunkedWriteBuffer:
        if device not in self._buffers and len(self._buffers) >= MAX_TRACKED_WRITERS:
            self._buffers.clear()
        return self._buffers.setdefault(device, ChunkedWriteBuffer())

    @method()
    def WriteValue(self, value: Bytes, options: Options) -> None:
        offset = int(option(options, "offset", 0))
        buffer = self._buffer_for(str(option(options, "device", "")))
        try:
            messages = buffer.feed(value, offset)
        except WriteBufferOverflow as error:
            self._handler.record_result(None, False, str(error))
            self.tasks.spawn(self._status.refresh(force=True))
            raise DBusError(BLUEZ_ERROR_INVALID_VALUE_LENGTH, str(error)) from error  # type: ignore[no-untyped-call]
        except InvalidWriteOffset as error:
            raise DBusError(BLUEZ_ERROR_INVALID_OFFSET, str(error)) from error  # type: ignore[no-untyped-call]
        # Replying before the Wi-Fi Manager answers keeps slow connects from timing out the ATT write.
        if messages:
            self.tasks.spawn(self._execute(messages))

    async def _execute(self, messages: List[bytes]) -> None:
        for message in messages:
            await self._handler.handle_raw(message)
        await self._status.refresh(force=True)


class Advertisement(ServiceInterface):
    def __init__(self, local_name: str) -> None:
        super().__init__(LE_ADV_IFACE)
        self.path = ADV_PATH
        self.local_name = local_name

    @dbus_property(access=PropertyAccess.READ)
    def Type(self) -> Str:
        return "peripheral"

    @dbus_property(access=PropertyAccess.READ)
    def ServiceUUIDs(self) -> Strs:
        return [SERVICE_UUID]

    @dbus_property(access=PropertyAccess.READ)
    def LocalName(self) -> Str:
        return self.local_name

    @dbus_property(access=PropertyAccess.READ)
    def Discoverable(self) -> Bool:
        return True

    @method()
    def Release(self) -> None:
        logger.info("Advertisement released by BlueZ")


class GattApplication:
    """The BlueZ GATT application: one primary service with the status and command characteristics.

    BlueZ discovers it through org.freedesktop.DBus.ObjectManager.GetManagedObjects on APP_PATH,
    which dbus-next answers for every interface exported below that path.
    """

    def __init__(self, bus: MessageBus, handler: CommandHandler, allow_unencrypted: bool = False) -> None:
        self.path = APP_PATH
        self.status = StatusCharacteristic(bus, handler)
        self.command = CommandCharacteristic(handler, self.status, allow_unencrypted)
        self.service = GattService(SERVICE_PATH, SERVICE_UUID, [self.status.path, self.command.path])
        self._bus = bus

    def _interfaces(self) -> List[Union[GattService, Characteristic]]:
        return [self.service, self.status, self.command]

    def export(self) -> None:
        for interface in self._interfaces():
            self._bus.export(interface.path, interface)

    def close(self) -> None:
        for characteristic in (self.status, self.command):
            characteristic.tasks.cancel()
        for interface in self._interfaces():
            self._bus.unexport(interface.path, interface)
