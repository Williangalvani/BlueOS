import asyncio
import contextlib
from typing import Any, Awaitable, Callable, Dict, List, Optional

from bluetooth_wifi.gatt import ADV_PATH, APP_PATH, Advertisement, GattApplication
from bluetooth_wifi.protocol import SERVICE_UUID, CommandHandler
from dbus_next.aio.message_bus import MessageBus
from dbus_next.constants import BusType, MessageType
from dbus_next.errors import DBusError
from dbus_next.message import Message
from dbus_next.signature import Variant
from loguru import logger

BLUEZ_SERVICE = "org.bluez"
ADAPTER_IFACE = "org.bluez.Adapter1"
GATT_MANAGER_IFACE = "org.bluez.GattManager1"
LE_ADV_MANAGER_IFACE = "org.bluez.LEAdvertisingManager1"
DBUS_SERVICE = "org.freedesktop.DBus"
DBUS_PATH = "/org/freedesktop/DBus"
DBUS_OM_IFACE = "org.freedesktop.DBus.ObjectManager"
DBUS_PROP_IFACE = "org.freedesktop.DBus.Properties"

DEFAULT_ADAPTER = "hci0"
RETRY_INTERVAL_S = 30.0
UNREGISTER_TIMEOUT_S = 2.0

ManagedObjects = Dict[str, Dict[str, Dict[str, Variant]]]
BusFactory = Callable[[], Awaitable["PatchedMessageBus"]]


class BluetoothUnavailable(Exception):
    """BlueZ or a suitable adapter is not available (yet)."""


class PatchedMessageBus(MessageBus):
    """dbus-next 0.2.3 sends the error reply for a DBusError raised by a service method, but its SendReply.__exit__
    drops the "handled" result, so the error is re-raised and logged as an unexpected failure (or as an asyncio
    callback exception for coroutine methods)."""

    def _send_reply(self, msg: Message) -> Any:
        send_reply = super()._send_reply(msg)  # type: ignore[no-untyped-call]
        type(send_reply).__exit__ = type(send_reply)._exit
        return send_reply

    def close(self) -> None:
        """Release the socket, which dbus-next keeps open after the bus disconnects."""
        self._stream.close()
        self._sock.close()


async def connect_system_bus() -> PatchedMessageBus:
    bus = await PatchedMessageBus(bus_type=BusType.SYSTEM).connect()
    assert isinstance(bus, PatchedMessageBus)
    return bus


async def call(  # pylint: disable=too-many-arguments
    bus: MessageBus,
    destination: str,
    path: str,
    interface: str,
    member: str,
    signature: str = "",
    body: Optional[List[Any]] = None,
) -> List[Any]:
    reply = await bus.call(
        Message(
            destination=destination,
            path=path,
            interface=interface,
            member=member,
            signature=signature,
            body=body or [],
        )
    )
    assert reply is not None
    if reply.message_type == MessageType.ERROR:
        raise DBusError._from_message(reply)  # type: ignore[no-untyped-call]
    return list(reply.body)


async def get_managed_objects(bus: MessageBus) -> ManagedObjects:
    (objects,) = await call(bus, BLUEZ_SERVICE, "/", DBUS_OM_IFACE, "GetManagedObjects")
    return dict(objects)


def find_adapter(objects: ManagedObjects, name: str) -> Optional[str]:
    for path, interfaces in objects.items():
        if path.endswith(f"/{name}") and ADAPTER_IFACE in interfaces:
            return path
    return None


async def prepare_adapter(bus: MessageBus, name: str) -> str:
    """Return the path of a powered adapter that supports GATT servers and LE advertising."""
    (bluez_running,) = await call(bus, DBUS_SERVICE, DBUS_PATH, DBUS_SERVICE, "NameHasOwner", "s", [BLUEZ_SERVICE])
    if not bluez_running:
        raise BluetoothUnavailable("BlueZ (org.bluez) is not running on the system bus")

    objects = await get_managed_objects(bus)
    path = find_adapter(objects, name)
    if path is None:
        raise BluetoothUnavailable(f"Bluetooth adapter {name} not found")

    powered = objects[path][ADAPTER_IFACE].get("Powered")
    if powered is None or not powered.value:
        # Only the adapter is powered on: bluetoothd is never restarted, since the Pi 4 shares
        # one chip between Wi-Fi and Bluetooth and a restart can disturb the Wi-Fi link.
        logger.info(f"Powering on Bluetooth adapter {path}")
        await call(
            bus,
            BLUEZ_SERVICE,
            path,
            DBUS_PROP_IFACE,
            "Set",
            "ssv",
            [ADAPTER_IFACE, "Powered", Variant("b", True)],
        )
        objects = await get_managed_objects(bus)

    interfaces = objects.get(path, {})
    missing = [iface for iface in (GATT_MANAGER_IFACE, LE_ADV_MANAGER_IFACE) if iface not in interfaces]
    if missing:
        raise BluetoothUnavailable(f"Bluetooth adapter {name} does not provide {', '.join(missing)}")
    return path


async def watch_name_lost(bus: MessageBus, name: str) -> asyncio.Event:
    """Return an event that is set when ``name`` loses its owner on the bus."""
    lost = asyncio.Event()

    def on_message(message: Message) -> None:
        if (
            message.message_type == MessageType.SIGNAL
            and message.interface == DBUS_SERVICE
            and message.member == "NameOwnerChanged"
            and message.body[0] == name
            and not message.body[2]
        ):
            lost.set()

    bus.add_message_handler(on_message)
    rule = f"type='signal',sender='{DBUS_SERVICE}',interface='{DBUS_SERVICE}',member='NameOwnerChanged',arg0='{name}'"
    await call(bus, DBUS_SERVICE, DBUS_PATH, DBUS_SERVICE, "AddMatch", "s", [rule])
    return lost


class BluetoothWifiPeripheral:
    """Keeps the GATT application and advertisement registered with BlueZ while it is available."""

    def __init__(  # pylint: disable=too-many-arguments
        self,
        handler: CommandHandler,
        adapter: str = DEFAULT_ADAPTER,
        local_name: str = "BlueOS-WiFi",
        allow_unencrypted: bool = False,
        bus_factory: BusFactory = connect_system_bus,
        retry_interval: float = RETRY_INTERVAL_S,
    ) -> None:
        self.handler = handler
        self.adapter = adapter
        self.local_name = local_name
        self.allow_unencrypted = allow_unencrypted
        self.bus_factory = bus_factory
        self.retry_interval = retry_interval
        self._last_problem: Optional[str] = None

    async def run(self) -> None:
        """Serve forever, waiting for BlueZ instead of failing when Bluetooth is unavailable."""
        while True:
            try:
                await self.serve()
                problem = "BlueZ or the system D-Bus went away"
            except BluetoothUnavailable as error:
                problem = str(error)
            except DBusError as error:
                problem = f"{error.type}: {error.text}"
            except Exception as error:
                problem = f"{error.__class__.__name__}: {error}"

            if problem != self._last_problem:
                logger.warning(
                    f"Bluetooth Wi-Fi control unavailable: {problem}. Retrying every {self.retry_interval:g}s"
                )
            else:
                logger.debug(f"Bluetooth Wi-Fi control still unavailable: {problem}")
            self._last_problem = problem
            await asyncio.sleep(self.retry_interval)

    async def serve(self) -> None:
        """Register with BlueZ and return once BlueZ or the bus connection goes away."""
        try:
            bus = await self.bus_factory()
        except OSError as error:
            raise BluetoothUnavailable(f"system D-Bus unavailable ({error})") from error
        # Never cancelled: cancelling a task that awaits it would cancel the bus' own disconnect future.
        disconnected = asyncio.ensure_future(bus.wait_for_disconnect())  # type: ignore[no-untyped-call]
        app: Optional[GattApplication] = None
        advertisement: Optional[Advertisement] = None
        adapter_path: Optional[str] = None
        try:
            bluez_lost = await watch_name_lost(bus, BLUEZ_SERVICE)
            adapter_path = await prepare_adapter(bus, self.adapter)

            app = GattApplication(bus, self.handler, self.allow_unencrypted)
            app.export()
            advertisement = Advertisement(self.local_name)
            bus.export(advertisement.path, advertisement)

            # BlueZ calls back into GetManagedObjects before replying, which the bus serves while we await.
            await call(
                bus,
                BLUEZ_SERVICE,
                adapter_path,
                GATT_MANAGER_IFACE,
                "RegisterApplication",
                "oa{sv}",
                [APP_PATH, {}],
            )
            logger.info(f"GATT application registered on {adapter_path} (service {SERVICE_UUID})")
            await call(
                bus,
                BLUEZ_SERVICE,
                adapter_path,
                LE_ADV_MANAGER_IFACE,
                "RegisterAdvertisement",
                "oa{sv}",
                [ADV_PATH, {}],
            )
            logger.info(f"Advertising as {self.local_name!r} on {adapter_path}")
            self._last_problem = None

            lost = asyncio.ensure_future(bluez_lost.wait())
            try:
                await asyncio.wait({lost, disconnected}, return_when=asyncio.FIRST_COMPLETED)
            finally:
                lost.cancel()
        finally:
            await self._unregister(bus, adapter_path)
            if app is not None:
                app.close()
            if advertisement is not None:
                bus.unexport(advertisement.path, advertisement)
            if bus.connected:
                bus.disconnect()  # type: ignore[no-untyped-call]
            with contextlib.suppress(Exception):
                await asyncio.wait_for(disconnected, UNREGISTER_TIMEOUT_S)
            # Cancelled means dbus-next has not finalized the bus yet and may still be watching the socket.
            if disconnected.done() and not disconnected.cancelled():
                bus.close()

    @staticmethod
    async def _unregister(bus: MessageBus, adapter_path: Optional[str]) -> None:
        if not bus.connected or adapter_path is None:
            return
        for interface, member, path in (
            (LE_ADV_MANAGER_IFACE, "UnregisterAdvertisement", ADV_PATH),
            (GATT_MANAGER_IFACE, "UnregisterApplication", APP_PATH),
        ):
            with contextlib.suppress(Exception):
                await asyncio.wait_for(
                    call(bus, BLUEZ_SERVICE, adapter_path, interface, member, "o", [path]),
                    UNREGISTER_TIMEOUT_S,
                )
