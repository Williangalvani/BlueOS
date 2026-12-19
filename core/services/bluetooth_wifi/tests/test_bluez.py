# pylint: disable=redefined-outer-name
import asyncio
import contextlib
import json
import shutil
import subprocess
from pathlib import Path
from typing import Any, AsyncIterator, Dict, List, Optional
from unittest import mock

import pytest
from bluetooth_wifi import bluez
from bluetooth_wifi.bluez import (
    ADAPTER_IFACE,
    BLUEZ_SERVICE,
    DBUS_OM_IFACE,
    DBUS_PROP_IFACE,
    DBUS_SERVICE,
    GATT_MANAGER_IFACE,
    LE_ADV_MANAGER_IFACE,
    BluetoothUnavailable,
    BluetoothWifiPeripheral,
    PatchedMessageBus,
    prepare_adapter,
)
from bluetooth_wifi.gatt import (
    APP_PATH,
    COMMAND_CHAR_PATH,
    GATT_CHRC_IFACE,
    LE_ADV_IFACE,
    SCAN_CHAR_PATH,
    SERVICE_PATH,
    STATUS_CHAR_PATH,
    Bool,
)
from bluetooth_wifi.protocol import SERVICE_UUID, CommandHandler
from dbus_next.constants import MessageType
from dbus_next.errors import DBusError
from dbus_next.message import Message
from dbus_next.service import ServiceInterface, dbus_property
from dbus_next.signature import Variant
from tests.helpers import (
    WIFI_PASSWORD,
    FakeBus,
    FakeSystem,
    FakeWifi,
    LogCapture,
    wait_until,
)

ADAPTER_PATH = "/org/bluez/hci0"
# Everything the service may ask of the system bus; notably nothing that restarts bluetoothd.
ALLOWED_CALLS = {
    (DBUS_SERVICE, "AddMatch"),
    (DBUS_SERVICE, "NameHasOwner"),
    (DBUS_OM_IFACE, "GetManagedObjects"),
    (DBUS_PROP_IFACE, "Set"),
    (GATT_MANAGER_IFACE, "RegisterApplication"),
    (GATT_MANAGER_IFACE, "UnregisterApplication"),
    (LE_ADV_MANAGER_IFACE, "RegisterAdvertisement"),
    (LE_ADV_MANAGER_IFACE, "UnregisterAdvertisement"),
}


class FakeBluez:
    """Answers the calls the service makes to org.bluez and the bus daemon, like BlueZ would."""

    def __init__(self) -> None:
        self.running = True
        self.adapter_name = "hci0"
        self.powered = False
        self.managers_require_power = True
        self.register_error: Optional[str] = None
        self.app_objects: Optional[Dict[str, Any]] = None
        self.adv_properties: Optional[Dict[str, Variant]] = None

    def managed_objects(self) -> Dict[str, Dict[str, Dict[str, Variant]]]:
        adapter: Dict[str, Dict[str, Variant]] = {ADAPTER_IFACE: {"Powered": Variant("b", self.powered)}}
        if self.powered or not self.managers_require_power:
            adapter[GATT_MANAGER_IFACE] = {}
            adapter[LE_ADV_MANAGER_IFACE] = {}
        return {"/org/bluez": {}, f"/org/bluez/{self.adapter_name}": adapter}

    async def reply(self, bus: FakeBus, msg: Message) -> Message:  # pylint: disable=too-many-return-statements
        if msg.member == "NameHasOwner":
            return Message.new_method_return(msg, "b", [self.running])
        if msg.member == "AddMatch":
            return Message.new_method_return(msg)
        if not self.running:
            return Message.new_error(
                msg,
                "org.freedesktop.DBus.Error.ServiceUnknown",
                "org.bluez not running",
            )
        if msg.member == "GetManagedObjects":
            return Message.new_method_return(msg, "a{oa{sa{sv}}}", [self.managed_objects()])
        if msg.member == "Set":
            assert msg.signature == "ssv"
            assert msg.body == [ADAPTER_IFACE, "Powered", Variant("b", True)]
            self.powered = True
            return Message.new_method_return(msg)
        if msg.member == "RegisterApplication":
            assert msg.signature == "oa{sv}"
            if self.register_error:
                return Message.new_error(msg, self.register_error, "registration refused")
            # BlueZ walks the application before replying.
            objects = await bus.invoke(msg.body[0], DBUS_OM_IFACE, "GetManagedObjects")
            self.app_objects = objects.body[0]
            return Message.new_method_return(msg)
        if msg.member == "RegisterAdvertisement":
            assert msg.signature == "oa{sv}"
            properties = await bus.invoke(msg.body[0], DBUS_PROP_IFACE, "GetAll", "s", [LE_ADV_IFACE])
            self.adv_properties = properties.body[0]
            return Message.new_method_return(msg)
        return Message.new_method_return(msg)

    @staticmethod
    def lose_name(bus: FakeBus) -> None:
        signal = Message.new_signal(
            "/org/freedesktop/DBus",
            DBUS_SERVICE,
            "NameOwnerChanged",
            "sss",
            [BLUEZ_SERVICE, ":1.7", ""],
        )
        signal.sender = DBUS_SERVICE
        bus._process_message(signal)  # type: ignore[no-untyped-call]


class FakeBluezBus(FakeBus):
    def __init__(self, bluez_state: FakeBluez) -> None:
        super().__init__()
        self.bluez = bluez_state
        self.calls: List[Message] = []

    async def call(self, msg: Message) -> Optional[Message]:
        msg.serial = self.next_serial()
        self.calls.append(msg)
        return await self.bluez.reply(self, msg)

    def members(self) -> List[str]:
        return [msg.member for msg in self.calls]


@pytest.fixture
def fake_bluez() -> FakeBluez:
    return FakeBluez()


@pytest.fixture
async def bluez_bus(fake_bluez: FakeBluez) -> AsyncIterator[FakeBluezBus]:
    bus = FakeBluezBus(fake_bluez)
    yield bus
    bus.close()
    assert {(msg.interface, msg.member) for msg in bus.calls} <= ALLOWED_CALLS


@pytest.fixture
def handler() -> CommandHandler:
    return CommandHandler(FakeWifi(), FakeSystem())


class TestPrepareAdapter:
    @pytest.mark.asyncio
    async def test_powers_on_adapter_and_waits_for_managers(
        self, bluez_bus: FakeBluezBus, fake_bluez: FakeBluez
    ) -> None:
        assert await prepare_adapter(bluez_bus, "hci0") == ADAPTER_PATH
        assert fake_bluez.powered
        assert bluez_bus.members() == [
            "NameHasOwner",
            "GetManagedObjects",
            "Set",
            "GetManagedObjects",
        ]

    @pytest.mark.asyncio
    async def test_powered_adapter_is_left_alone(self, bluez_bus: FakeBluezBus, fake_bluez: FakeBluez) -> None:
        fake_bluez.powered = True
        assert await prepare_adapter(bluez_bus, "hci0") == ADAPTER_PATH
        assert "Set" not in bluez_bus.members()

    @pytest.mark.asyncio
    async def test_bluez_not_running(self, bluez_bus: FakeBluezBus, fake_bluez: FakeBluez) -> None:
        fake_bluez.running = False
        with pytest.raises(BluetoothUnavailable, match="not running"):
            await prepare_adapter(bluez_bus, "hci0")

    @pytest.mark.asyncio
    async def test_adapter_missing(self, bluez_bus: FakeBluezBus) -> None:
        with pytest.raises(BluetoothUnavailable, match="hci1 not found"):
            await prepare_adapter(bluez_bus, "hci1")

    @pytest.mark.asyncio
    async def test_adapter_name_must_match_the_last_path_element(
        self, bluez_bus: FakeBluezBus, fake_bluez: FakeBluez
    ) -> None:
        fake_bluez.adapter_name = "hci10"
        with pytest.raises(BluetoothUnavailable, match="not found"):
            await prepare_adapter(bluez_bus, "hci0")

    @pytest.mark.asyncio
    async def test_adapter_without_le_support(self, bluez_bus: FakeBluezBus, fake_bluez: FakeBluez) -> None:
        objects = {
            ADAPTER_PATH: {
                ADAPTER_IFACE: {"Powered": Variant("b", True)},
                GATT_MANAGER_IFACE: {},
            }
        }
        with mock.patch.object(fake_bluez, "managed_objects", return_value=objects):
            with pytest.raises(BluetoothUnavailable, match=LE_ADV_MANAGER_IFACE):
                await prepare_adapter(bluez_bus, "hci0")


class TestServe:
    @pytest.mark.asyncio
    async def test_registers_application_and_advertisement(
        self,
        bluez_bus: FakeBluezBus,
        fake_bluez: FakeBluez,
        handler: CommandHandler,
        logs: LogCapture,
    ) -> None:
        async def factory() -> PatchedMessageBus:
            return bluez_bus

        peripheral = BluetoothWifiPeripheral(handler, local_name="MyBoat", bus_factory=factory)
        serving = asyncio.ensure_future(peripheral.serve())
        await wait_until(lambda: "RegisterAdvertisement" in bluez_bus.members())
        assert not serving.done()

        register = next(msg for msg in bluez_bus.calls if msg.member == "RegisterApplication")
        assert register.path == ADAPTER_PATH
        assert register.body == [APP_PATH, {}]
        assert fake_bluez.app_objects is not None
        assert set(fake_bluez.app_objects) == {
            SERVICE_PATH,
            STATUS_CHAR_PATH,
            COMMAND_CHAR_PATH,
            SCAN_CHAR_PATH,
        }
        assert fake_bluez.adv_properties is not None
        assert fake_bluez.adv_properties["LocalName"] == Variant("s", "MyBoat")
        assert fake_bluez.adv_properties["ServiceUUIDs"] == Variant("as", [SERVICE_UUID])
        assert "Advertising as 'MyBoat'" in logs.text

        fake_bluez.lose_name(bluez_bus)
        await asyncio.wait_for(serving, 5)
        assert bluez_bus.members()[-2:] == [
            "UnregisterAdvertisement",
            "UnregisterApplication",
        ]
        assert not bluez_bus.connected
        assert not bluez_bus._path_exports

    @pytest.mark.asyncio
    async def test_returns_when_bus_disconnects(self, bluez_bus: FakeBluezBus, handler: CommandHandler) -> None:
        async def factory() -> PatchedMessageBus:
            return bluez_bus

        serving = asyncio.ensure_future(BluetoothWifiPeripheral(handler, bus_factory=factory).serve())
        await wait_until(lambda: "RegisterAdvertisement" in bluez_bus.members())
        bluez_bus._finalize(ConnectionResetError())  # type: ignore[no-untyped-call]
        await asyncio.wait_for(serving, 5)

    @pytest.mark.asyncio
    async def test_unavailable_bus_is_reported(self, handler: CommandHandler) -> None:
        async def factory() -> PatchedMessageBus:
            raise FileNotFoundError(2, "No such file or directory")

        with pytest.raises(BluetoothUnavailable, match="system D-Bus unavailable"):
            await BluetoothWifiPeripheral(handler, bus_factory=factory).serve()

    @pytest.mark.asyncio
    async def test_registration_failure_cleans_up(
        self, bluez_bus: FakeBluezBus, fake_bluez: FakeBluez, handler: CommandHandler
    ) -> None:
        fake_bluez.register_error = "org.bluez.Error.AlreadyExists"

        async def factory() -> PatchedMessageBus:
            return bluez_bus

        with pytest.raises(DBusError):
            await BluetoothWifiPeripheral(handler, bus_factory=factory).serve()
        assert not bluez_bus._path_exports
        assert not bluez_bus.connected


class TestRun:
    @pytest.mark.asyncio
    async def test_waits_quietly_without_dbus(self, handler: CommandHandler, logs: LogCapture) -> None:
        attempts = 0

        async def factory() -> PatchedMessageBus:
            nonlocal attempts
            attempts += 1
            raise FileNotFoundError(2, "No such file or directory")

        running = asyncio.ensure_future(
            BluetoothWifiPeripheral(handler, bus_factory=factory, retry_interval=0.01).run()
        )
        await wait_until(lambda: attempts >= 4)
        assert not running.done()
        running.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await running
        assert logs.text.count("Bluetooth Wi-Fi control unavailable: system D-Bus unavailable") == 1
        assert "still unavailable" in logs.text

    @pytest.mark.asyncio
    async def test_retries_until_bluez_appears(
        self, fake_bluez: FakeBluez, handler: CommandHandler, logs: LogCapture
    ) -> None:
        fake_bluez.running = False
        buses: List[FakeBluezBus] = []

        async def factory() -> PatchedMessageBus:
            buses.append(FakeBluezBus(fake_bluez))
            return buses[-1]

        running = asyncio.ensure_future(
            BluetoothWifiPeripheral(handler, bus_factory=factory, retry_interval=0.01).run()
        )
        await wait_until(lambda: len(buses) >= 2)
        assert "BlueZ (org.bluez) is not running" in logs.text
        fake_bluez.running = True
        await wait_until(lambda: fake_bluez.adv_properties is not None)
        assert not running.done()
        running.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await running
        for bus in buses:
            bus.close()

    @pytest.mark.asyncio
    async def test_dbus_errors_are_logged_with_their_name(
        self, fake_bluez: FakeBluez, handler: CommandHandler, logs: LogCapture
    ) -> None:
        fake_bluez.register_error = "org.bluez.Error.Failed"
        buses: List[FakeBluezBus] = []

        async def factory() -> PatchedMessageBus:
            buses.append(FakeBluezBus(fake_bluez))
            return buses[-1]

        running = asyncio.ensure_future(
            BluetoothWifiPeripheral(handler, bus_factory=factory, retry_interval=0.01).run()
        )
        await wait_until(lambda: len(buses) >= 2)
        running.cancel()
        with contextlib.suppress(asyncio.CancelledError):
            await running
        assert "org.bluez.Error.Failed: registration refused" in logs.text
        for bus in buses:
            bus.close()


class Adapter(ServiceInterface):
    def __init__(self) -> None:
        super().__init__(ADAPTER_IFACE)
        self.powered = False

    @dbus_property()
    def Powered(self) -> Bool:
        return self.powered

    @Powered.setter  # type: ignore[no-redef]
    def Powered(self, value: Bool) -> None:
        self.powered = value


class Interface(ServiceInterface):
    pass


async def connect(address: str) -> PatchedMessageBus:
    bus = await PatchedMessageBus(bus_address=address).connect()
    assert isinstance(bus, PatchedMessageBus)
    return bus


@pytest.fixture
async def dbus_daemon(tmp_path: Path) -> AsyncIterator[str]:
    executable = shutil.which("dbus-daemon")
    if executable is None:
        pytest.skip("dbus-daemon is not installed")
    with subprocess.Popen(
        [
            executable,
            "--session",
            "--nofork",
            "--print-address=1",
            f"--address=unix:path={tmp_path}/bus",
        ],
        stdout=subprocess.PIPE,
    ) as daemon:
        assert daemon.stdout is not None
        address = daemon.stdout.readline().decode().strip()
        yield address
        daemon.terminate()


@pytest.mark.timeout(30)
@pytest.mark.asyncio
async def test_end_to_end_over_a_real_bus(  # pylint: disable=too-many-locals,too-many-statements
    dbus_daemon: str,
) -> None:
    """Run the service against a fake bluetoothd on a private dbus-daemon, calling it the way BlueZ does."""
    bluez_bus = await connect(dbus_daemon)
    adapter = Adapter()
    bluez_bus.export("/org/bluez/hci0", adapter)
    bluez_bus.export("/org/bluez/hci0", Interface(GATT_MANAGER_IFACE))
    bluez_bus.export("/org/bluez/hci0", Interface(LE_ADV_MANAGER_IFACE))
    registered: Dict[str, Any] = {}
    notifications: List[bytes] = []

    async def register(msg: Message) -> None:
        if msg.member == "RegisterApplication":
            call = Message(
                destination=msg.sender,
                path=msg.body[0],
                interface=DBUS_OM_IFACE,
                member="GetManagedObjects",
            )
        else:
            call = Message(
                destination=msg.sender,
                path=msg.body[0],
                interface=DBUS_PROP_IFACE,
                member="GetAll",
                signature="s",
                body=[LE_ADV_IFACE],
            )
        reply = await bluez_bus.call(call)
        assert reply is not None and reply.message_type == MessageType.METHOD_RETURN
        registered[msg.member] = (msg.sender, reply.body[0])
        bluez_bus.send(Message.new_method_return(msg))

    def on_message(msg: Message) -> bool:
        if msg.message_type == MessageType.METHOD_CALL and msg.member in (
            "RegisterApplication",
            "RegisterAdvertisement",
        ):
            asyncio.ensure_future(register(msg))
            return True
        if (
            msg.message_type == MessageType.SIGNAL
            and msg.member == "PropertiesChanged"
            and msg.path == STATUS_CHAR_PATH
        ):
            notifications.append(msg.body[1]["Value"].value)
        return False

    bluez_bus.add_message_handler(on_message)
    await bluez_bus.request_name(BLUEZ_SERVICE)
    await bluez.call(
        bluez_bus,
        DBUS_SERVICE,
        "/org/freedesktop/DBus",
        DBUS_SERVICE,
        "AddMatch",
        "s",
        ["type='signal'"],
    )

    wifi = FakeWifi()

    async def factory() -> PatchedMessageBus:
        return await connect(dbus_daemon)

    serving = asyncio.ensure_future(
        BluetoothWifiPeripheral(CommandHandler(wifi, FakeSystem()), bus_factory=factory).serve()
    )
    await wait_until(lambda: "RegisterAdvertisement" in registered, timeout=10)
    assert adapter.powered
    service_name, objects = registered["RegisterApplication"]
    assert objects[COMMAND_CHAR_PATH][GATT_CHRC_IFACE]["Flags"] == Variant("as", ["write"])
    assert registered["RegisterAdvertisement"][1]["LocalName"] == Variant("s", "BlueOS-WiFi")

    async def characteristic(path: str, member: str, signature: str = "", body: Optional[List[Any]] = None) -> Message:
        reply = await bluez_bus.call(
            Message(
                destination=service_name,
                path=path,
                interface=GATT_CHRC_IFACE,
                member=member,
                signature=signature,
                body=body or [],
            )
        )
        assert reply is not None
        return reply

    reply = await characteristic(STATUS_CHAR_PATH, "ReadValue", "a{sv}", [{"offset": Variant("q", 0)}])
    assert reply.signature == "ay"
    assert json.loads(reply.body[0])["wifi"]["ssid"] == "BoatNet"

    await characteristic(STATUS_CHAR_PATH, "StartNotify")
    await wait_until(lambda: len(notifications) == 1)

    device = Variant("o", "/org/bluez/hci0/dev_11_22_33_44_55_66")
    reply = await characteristic(COMMAND_CHAR_PATH, "WriteValue", "aya{sv}", [b"x" * 5000, {"device": device}])
    assert reply.error_name == "org.bluez.Error.InvalidValueLength"

    command = json.dumps(
        {
            "cmd": "connect_wifi",
            "ssid": "BoatNet",
            "password": WIFI_PASSWORD,
        }
    ).encode()
    for start in range(0, len(command), 20):
        options = {"offset": Variant("q", 0), "device": device}
        reply = await characteristic(
            COMMAND_CHAR_PATH,
            "WriteValue",
            "aya{sv}",
            [command[start : start + 20], options],
        )
        assert reply.message_type == MessageType.METHOD_RETURN

    def last_cmd() -> Any:
        return json.loads(notifications[-1]).get("last_cmd")

    await wait_until(lambda: last_cmd() is not None and last_cmd().get("cmd") == "connect_wifi")
    assert last_cmd()["ok"] is True
    assert "error" not in last_cmd()
    assert ("connect", "BoatNet", WIFI_PASSWORD, False) in wifi.calls

    bluez_bus.disconnect()  # type: ignore[no-untyped-call]
    await asyncio.wait_for(serving, 10)
    await bluez_bus.wait_for_disconnect()  # type: ignore[no-untyped-call]
    bluez_bus.close()
