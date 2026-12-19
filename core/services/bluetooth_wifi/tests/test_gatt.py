# pylint: disable=redefined-outer-name
# pylint: disable=unused-argument
import json
from typing import Any, AsyncIterator, Dict, List
from unittest import mock

import pytest
from bluetooth_wifi import gatt
from bluetooth_wifi.gatt import (
    ADV_PATH,
    APP_PATH,
    COMMAND_CHAR_PATH,
    DBUS_PROP_IFACE,
    GATT_CHRC_IFACE,
    GATT_SERVICE_IFACE,
    LE_ADV_IFACE,
    SCAN_CHAR_PATH,
    SERVICE_PATH,
    STATUS_CHAR_PATH,
    Advertisement,
    GattApplication,
)
from bluetooth_wifi.protocol import (
    COMMAND_CHAR_UUID,
    MAX_ATTRIBUTE_BYTES,
    SCAN_CHAR_UUID,
    SERVICE_UUID,
    STATUS_CHAR_UUID,
    CommandHandler,
)
from dbus_next.constants import MessageType
from dbus_next.message import Message
from dbus_next.service import ServiceInterface
from dbus_next.signature import Variant
from tests.helpers import (
    SCAN_NETWORKS,
    WIFI_PASSWORD,
    FakeBus,
    FakeSystem,
    FakeWifi,
    assert_no_secrets,
    wait_until,
)

DBUS_OM_IFACE = "org.freedesktop.DBus.ObjectManager"
DEVICE_A = "/org/bluez/hci0/dev_AA_AA_AA_AA_AA_AA"
DEVICE_B = "/org/bluez/hci0/dev_BB_BB_BB_BB_BB_BB"
CONNECT = json.dumps(
    {
        "cmd": "connect_wifi",
        "ssid": "BoatNet",
        "password": WIFI_PASSWORD,
        "hidden": False,
    },
    separators=(",", ":"),
).encode()


def write_options(offset: int = 0, device: str = DEVICE_A) -> Dict[str, Variant]:
    # The options BlueZ passes to WriteValue.
    return {
        "offset": Variant("q", offset),
        "device": Variant("o", device),
        "mtu": Variant("q", 185),
    }


@pytest.fixture
def wifi() -> FakeWifi:
    return FakeWifi()


@pytest.fixture
def system() -> FakeSystem:
    return FakeSystem()


@pytest.fixture
def handler(wifi: FakeWifi, system: FakeSystem) -> CommandHandler:
    return CommandHandler(wifi, system)


@pytest.fixture
async def bus() -> AsyncIterator[FakeBus]:
    fake = FakeBus()
    yield fake
    fake.close()


@pytest.fixture
async def app(bus: FakeBus, handler: CommandHandler) -> AsyncIterator[GattApplication]:
    application = GattApplication(bus, handler)
    application.export()
    yield application
    application.close()


async def read(bus: FakeBus, offset: int = 0, path: str = STATUS_CHAR_PATH) -> Message:
    return await bus.invoke(path, GATT_CHRC_IFACE, "ReadValue", "a{sv}", [{"offset": Variant("q", offset)}])


async def read_with(bus: FakeBus, options: Dict[str, Variant], path: str = STATUS_CHAR_PATH) -> Message:
    return await bus.invoke(path, GATT_CHRC_IFACE, "ReadValue", "a{sv}", [options])


async def write(bus: FakeBus, value: bytes, offset: int = 0, device: str = DEVICE_A) -> Message:
    return await bus.invoke(
        COMMAND_CHAR_PATH,
        GATT_CHRC_IFACE,
        "WriteValue",
        "aya{sv}",
        [value, write_options(offset, device)],
    )


def value_notifications(bus: FakeBus, path: str = STATUS_CHAR_PATH) -> List[bytes]:
    values = []
    for signal in bus.signals("PropertiesChanged"):
        if signal.path != path:
            continue
        assert signal.interface == DBUS_PROP_IFACE
        assert signal.signature == "sa{sv}as"
        interface, changed, invalidated = signal.body
        assert interface == GATT_CHRC_IFACE
        assert invalidated == []
        assert changed["Value"].signature == "ay"
        values.append(changed["Value"].value)
    return values


def last_status(bus: FakeBus) -> Dict[str, Any]:
    return json.loads(value_notifications(bus)[-1])  # type: ignore[no-any-return]


class TestDBusSignatures:
    @staticmethod
    def signatures(interface: ServiceInterface) -> Dict[str, tuple[str, str]]:
        methods = ServiceInterface._get_methods(interface)  # type: ignore[no-untyped-call]
        return {m.name: (m.in_signature, m.out_signature) for m in methods}

    def test_characteristic_methods_match_bluez_api(self, app: GattApplication) -> None:
        readable = {
            "ReadValue": ("a{sv}", "ay"),
            "StartNotify": ("", ""),
            "StopNotify": ("", ""),
        }
        assert self.signatures(app.status) == readable
        assert self.signatures(app.scan) == readable
        assert self.signatures(app.command) == {"WriteValue": ("aya{sv}", "")}

    def test_advertisement_methods_match_bluez_api(self) -> None:
        assert self.signatures(Advertisement("x")) == {"Release": ("", "")}

    def test_property_signatures(self, app: GattApplication) -> None:
        def props(interface: ServiceInterface) -> Dict[str, str]:
            properties = ServiceInterface._get_properties(interface)  # type: ignore[no-untyped-call]
            return {p.name: p.signature for p in properties}

        assert props(app.service) == {
            "UUID": "s",
            "Primary": "b",
            "Characteristics": "ao",
        }
        for characteristic in (app.status, app.command, app.scan):
            assert props(characteristic) == {"UUID": "s", "Service": "o", "Flags": "as"}
        assert props(Advertisement("x")) == {
            "Type": "s",
            "ServiceUUIDs": "as",
            "LocalName": "s",
            "Discoverable": "b",
        }

    @pytest.mark.asyncio
    async def test_wrong_signature_is_rejected(self, bus: FakeBus, app: GattApplication) -> None:
        reply = await bus.invoke(STATUS_CHAR_PATH, GATT_CHRC_IFACE, "ReadValue")
        assert reply.message_type == MessageType.ERROR
        assert reply.error_name == "org.freedesktop.DBus.Error.UnknownMethod"


class TestObjectManager:
    @pytest.mark.asyncio
    async def test_get_managed_objects(self, bus: FakeBus, app: GattApplication) -> None:
        bus.export(ADV_PATH, Advertisement("BlueOS-WiFi"))
        reply = await bus.invoke(APP_PATH, DBUS_OM_IFACE, "GetManagedObjects")
        assert reply.message_type == MessageType.METHOD_RETURN
        assert reply.signature == "a{oa{sa{sv}}}"
        (objects,) = reply.body
        assert set(objects) == {SERVICE_PATH, STATUS_CHAR_PATH, COMMAND_CHAR_PATH, SCAN_CHAR_PATH}

        service = objects[SERVICE_PATH][GATT_SERVICE_IFACE]
        assert service["UUID"] == Variant("s", SERVICE_UUID)
        assert service["Primary"] == Variant("b", True)
        assert service["Characteristics"] == Variant("ao", [STATUS_CHAR_PATH, COMMAND_CHAR_PATH, SCAN_CHAR_PATH])

        status = objects[STATUS_CHAR_PATH][GATT_CHRC_IFACE]
        assert status["UUID"] == Variant("s", STATUS_CHAR_UUID)
        assert status["Service"] == Variant("o", SERVICE_PATH)
        assert status["Flags"] == Variant("as", ["read", "notify"])

        command = objects[COMMAND_CHAR_PATH][GATT_CHRC_IFACE]
        assert command["UUID"] == Variant("s", COMMAND_CHAR_UUID)
        assert command["Service"] == Variant("o", SERVICE_PATH)
        assert command["Flags"] == Variant("as", ["write"])

        scan = objects[SCAN_CHAR_PATH][GATT_CHRC_IFACE]
        assert scan["UUID"] == Variant("s", SCAN_CHAR_UUID)
        assert scan["Service"] == Variant("o", SERVICE_PATH)
        assert scan["Flags"] == Variant("as", ["read", "notify"])

    @pytest.mark.asyncio
    async def test_close_unexports_everything(self, bus: FakeBus, handler: CommandHandler) -> None:
        application = GattApplication(bus, handler)
        application.export()
        application.close()
        (objects,) = (await bus.invoke(APP_PATH, DBUS_OM_IFACE, "GetManagedObjects")).body
        assert objects == {}


class TestAdvertisement:
    @pytest.mark.parametrize("name", ["BlueOS-WiFi", "MyBoat"])
    @pytest.mark.asyncio
    async def test_properties(self, bus: FakeBus, name: str) -> None:
        bus.export(ADV_PATH, Advertisement(name))
        reply = await bus.invoke(ADV_PATH, DBUS_PROP_IFACE, "GetAll", "s", [LE_ADV_IFACE])
        assert reply.signature == "a{sv}"
        assert reply.body[0] == {
            "Type": Variant("s", "peripheral"),
            "ServiceUUIDs": Variant("as", [SERVICE_UUID]),
            "LocalName": Variant("s", name),
            "Discoverable": Variant("b", True),
        }

    @pytest.mark.asyncio
    async def test_release(self, bus: FakeBus) -> None:
        bus.export(ADV_PATH, Advertisement("BlueOS-WiFi"))
        reply = await bus.invoke(ADV_PATH, LE_ADV_IFACE, "Release")
        assert reply.message_type == MessageType.METHOD_RETURN


class TestStatusCharacteristic:
    @pytest.mark.asyncio
    async def test_read_returns_status_json(self, bus: FakeBus, app: GattApplication) -> None:
        reply = await read(bus)
        assert reply.message_type == MessageType.METHOD_RETURN
        assert reply.signature == "ay"
        status = json.loads(reply.body[0])
        assert status["v"] == "0.2"
        assert status["wifi"]["ssid"] == "BoatNet"
        assert status["ethernet"]["ips"] == ["192.168.2.2"]
        assert "last_cmd" not in status
        assert "signal" not in status["wifi"]
        assert "ssid" not in status

    @pytest.mark.asyncio
    async def test_oversized_status_is_reduced_to_one_attribute(
        self, bus: FakeBus, app: GattApplication, wifi: FakeWifi, system: FakeSystem
    ) -> None:
        wifi.status.update(ssid="\U0001f6a4" * 8, error="\u00e7" * 300)
        system.status["ethernet"]["ips"] = [f"192.168.2.{index}" for index in range(10)]
        system.status["zerotier"] = [f"10.147.17.{index}" for index in range(10)]
        system.status["hostname"] = "blueos-" + "x" * 56
        full = (await read(bus)).body[0]
        assert len(full) <= MAX_ATTRIBUTE_BYTES
        status = json.loads(full)
        assert status["wifi"]["ssid"] == "\U0001f6a4" * 8
        assert status["ethernet"]["ips"] == ["192.168.2.0", "192.168.2.1"]
        mtu_payload = 22
        received = full[:mtu_payload]
        while True:
            chunk = (await read(bus, len(received))).body[0][:mtu_payload]
            received += chunk
            if len(chunk) < mtu_payload:
                break
        assert received == full

    @pytest.mark.asyncio
    async def test_long_read_is_served_from_one_snapshot(
        self, bus: FakeBus, app: GattApplication, wifi: FakeWifi
    ) -> None:
        mtu_payload = 22
        received = (await read(bus)).body[0][:mtu_payload]
        wifi.status["ssid"] = "Changed-Mid-Read"
        while True:
            chunk = (await read(bus, len(received))).body[0][:mtu_payload]
            received += chunk
            if len(chunk) < mtu_payload:
                break
        assert json.loads(received)["wifi"]["ssid"] == "BoatNet"
        assert wifi.calls == [("status",)]

    @pytest.mark.asyncio
    async def test_read_blob_without_snapshot_fetches_fresh_status(
        self, bus: FakeBus, app: GattApplication, wifi: FakeWifi
    ) -> None:
        reply = await read(bus, 3)
        assert reply.message_type == MessageType.METHOD_RETURN
        assert wifi.calls == [("status",)]

    @pytest.mark.asyncio
    async def test_read_past_end_is_empty(self, bus: FakeBus, app: GattApplication) -> None:
        await read(bus)
        reply = await read(bus, 10_000)
        assert reply.message_type == MessageType.METHOD_RETURN
        assert reply.body[0] == b""

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "options",
        [{}, {"mtu": Variant("q", 185)}, {"offset": Variant("s", "x")}, {"offset": Variant("i", -3)}],
    )
    async def test_missing_or_invalid_offset_reads_from_start(
        self, bus: FakeBus, app: GattApplication, options: Dict[str, Variant]
    ) -> None:
        reply = await read_with(bus, options)
        assert reply.message_type == MessageType.METHOD_RETURN
        assert json.loads(reply.body[0])["v"] == "0.2"

    @pytest.mark.asyncio
    async def test_read_failure_is_bluez_failed(
        self, bus: FakeBus, app: GattApplication, handler: CommandHandler
    ) -> None:
        with mock.patch.object(handler, "build_status", side_effect=RuntimeError("boom")):
            reply = await read(bus)
        assert reply.message_type == MessageType.ERROR
        assert reply.error_name == "org.bluez.Error.Failed"

    @pytest.mark.asyncio
    async def test_start_notify_sends_properties_changed(self, bus: FakeBus, app: GattApplication) -> None:
        reply = await bus.invoke(STATUS_CHAR_PATH, GATT_CHRC_IFACE, "StartNotify")
        assert reply.message_type == MessageType.METHOD_RETURN
        await wait_until(lambda: len(value_notifications(bus)) == 1)
        assert last_status(bus)["wifi"]["ssid"] == "BoatNet"
        assert app.status.notifying

    @pytest.mark.asyncio
    async def test_poll_notifies_only_on_change(
        self, bus: FakeBus, app: GattApplication, wifi: FakeWifi, system: FakeSystem
    ) -> None:
        with mock.patch.object(gatt, "NOTIFY_POLL_INTERVAL_S", 0.01):
            await bus.invoke(STATUS_CHAR_PATH, GATT_CHRC_IFACE, "StartNotify")
            await wait_until(lambda: len(value_notifications(bus)) == 1)
            await wait_until(lambda: len(wifi.calls) >= 4)
            assert len(value_notifications(bus)) == 1
            wifi.status["ssid"] = "OtherNet"
            await wait_until(lambda: len(value_notifications(bus)) == 2)
            assert last_status(bus)["wifi"]["ssid"] == "OtherNet"
            system.status["autopilot"] = {**system.status["autopilot"], "connected": False}
            await wait_until(lambda: len(value_notifications(bus)) == 3)
            assert last_status(bus)["autopilot"]["connected"] is False

    @pytest.mark.asyncio
    async def test_volatile_fields_do_not_trigger_notifications(
        self, bus: FakeBus, app: GattApplication, system: FakeSystem, handler: CommandHandler
    ) -> None:
        clock = [1000.0]
        with mock.patch.object(gatt, "NOTIFY_POLL_INTERVAL_S", 0.01), mock.patch.object(
            handler, "_clock", lambda: clock[0]
        ):
            await bus.invoke(STATUS_CHAR_PATH, GATT_CHRC_IFACE, "StartNotify")
            await wait_until(lambda: len(value_notifications(bus)) == 1)
            calls = system.calls
            clock[0] += 50
            system.status["uptime_s"] += 50
            await wait_until(lambda: system.calls >= calls + 3)
        assert len(value_notifications(bus)) == 1

    @pytest.mark.asyncio
    async def test_stop_notify_stops_notifications(self, bus: FakeBus, app: GattApplication, wifi: FakeWifi) -> None:
        with mock.patch.object(gatt, "NOTIFY_POLL_INTERVAL_S", 0.01):
            await bus.invoke(STATUS_CHAR_PATH, GATT_CHRC_IFACE, "StartNotify")
            await wait_until(lambda: len(value_notifications(bus)) == 1)
            await bus.invoke(STATUS_CHAR_PATH, GATT_CHRC_IFACE, "StopNotify")
            assert not app.status.notifying
            wifi.status["ssid"] = "OtherNet"
            calls_before = len(wifi.calls)
            await write(bus, b'{"cmd":"refresh"}')
            await wait_until(lambda: len(wifi.calls) > calls_before)
        assert len(value_notifications(bus)) == 1

    @pytest.mark.asyncio
    async def test_start_notify_twice_is_harmless(self, bus: FakeBus, app: GattApplication) -> None:
        await bus.invoke(STATUS_CHAR_PATH, GATT_CHRC_IFACE, "StartNotify")
        await bus.invoke(STATUS_CHAR_PATH, GATT_CHRC_IFACE, "StartNotify")
        await wait_until(lambda: len(value_notifications(bus)) >= 1)
        assert len(value_notifications(bus)) == 1

    @pytest.mark.asyncio
    async def test_refresh_command_forces_notification(self, bus: FakeBus, app: GattApplication) -> None:
        await bus.invoke(STATUS_CHAR_PATH, GATT_CHRC_IFACE, "StartNotify")
        await wait_until(lambda: len(value_notifications(bus)) == 1)
        await write(bus, b'{"cmd":"refresh"}')
        await wait_until(lambda: len(value_notifications(bus)) == 2)
        assert value_notifications(bus)[0] == value_notifications(bus)[1]


class TestScanCharacteristic:
    @pytest.mark.asyncio
    async def test_read_before_any_scan(self, bus: FakeBus, app: GattApplication, wifi: FakeWifi) -> None:
        reply = await read(bus, path=SCAN_CHAR_PATH)
        assert reply.message_type == MessageType.METHOD_RETURN
        assert reply.body[0] == b'{"ok":true,"networks":[],"ts":null}'
        assert not wifi.calls

    @pytest.mark.asyncio
    async def test_scan_command_updates_value_and_notifies(
        self, bus: FakeBus, app: GattApplication, wifi: FakeWifi
    ) -> None:
        await bus.invoke(SCAN_CHAR_PATH, GATT_CHRC_IFACE, "StartNotify")
        await bus.invoke(STATUS_CHAR_PATH, GATT_CHRC_IFACE, "StartNotify")
        await wait_until(lambda: len(value_notifications(bus, SCAN_CHAR_PATH)) == 1)
        assert json.loads(value_notifications(bus, SCAN_CHAR_PATH)[0])["ts"] is None
        await wait_until(lambda: len(value_notifications(bus)) == 1)

        await write(bus, b'{"cmd":"scan_wifi"}')
        await wait_until(lambda: len(value_notifications(bus, SCAN_CHAR_PATH)) == 2)
        scan = json.loads(value_notifications(bus, SCAN_CHAR_PATH)[1])
        assert scan["ok"] is True
        assert scan["networks"] == SCAN_NETWORKS
        assert isinstance(scan["ts"], int)
        assert json.loads((await read(bus, path=SCAN_CHAR_PATH)).body[0]) == scan

        await wait_until(lambda: len(value_notifications(bus)) == 2)
        assert last_status(bus)["last_cmd"]["cmd"] == "scan_wifi"
        assert last_status(bus)["last_cmd"]["ok"] is True
        assert ("scan",) in wifi.calls

    @pytest.mark.asyncio
    async def test_other_commands_do_not_renotify_scan(self, bus: FakeBus, app: GattApplication) -> None:
        await bus.invoke(SCAN_CHAR_PATH, GATT_CHRC_IFACE, "StartNotify")
        await bus.invoke(STATUS_CHAR_PATH, GATT_CHRC_IFACE, "StartNotify")
        await wait_until(lambda: len(value_notifications(bus)) == 1)
        await write(bus, b'{"cmd":"refresh"}')
        await wait_until(lambda: len(value_notifications(bus)) == 2)
        assert len(value_notifications(bus, SCAN_CHAR_PATH)) == 1

    @pytest.mark.asyncio
    async def test_failed_scan_is_notified(self, bus: FakeBus, app: GattApplication, wifi: FakeWifi) -> None:
        wifi.scan_outcome = {"ok": False, "message": "scan busy, retry", "networks": []}
        await bus.invoke(SCAN_CHAR_PATH, GATT_CHRC_IFACE, "StartNotify")
        await wait_until(lambda: len(value_notifications(bus, SCAN_CHAR_PATH)) == 1)
        await write(bus, b'{"cmd":"scan_wifi"}')
        await wait_until(lambda: len(value_notifications(bus, SCAN_CHAR_PATH)) == 2)
        scan = json.loads(value_notifications(bus, SCAN_CHAR_PATH)[1])
        assert scan["ok"] is False
        assert scan["error"] == "scan busy, retry"
        assert scan["networks"] == []

    @pytest.mark.asyncio
    async def test_long_read_with_offsets(self, bus: FakeBus, app: GattApplication) -> None:
        await write(bus, b'{"cmd":"scan_wifi"}')
        await wait_until(lambda: app.scan._handler.scan_result["ts"] is not None)
        full = (await read(bus, path=SCAN_CHAR_PATH)).body[0]
        mtu_payload = 22
        received = full[:mtu_payload]
        while True:
            chunk = (await read(bus, len(received), SCAN_CHAR_PATH)).body[0][:mtu_payload]
            received += chunk
            if len(chunk) < mtu_payload:
                break
        assert received == full
        assert (await read(bus, len(full) + 5, SCAN_CHAR_PATH)).body[0] == b""

    @pytest.mark.asyncio
    async def test_many_networks_fit_in_one_attribute(self, bus: FakeBus, app: GattApplication, wifi: FakeWifi) -> None:
        networks = [{"ssid": f"{'x' * 28}{index:04d}", "signal": -40 - index, "secured": True} for index in range(15)]
        wifi.scan_outcome["networks"] = networks
        await write(bus, b'{"cmd":"scan_wifi"}')
        await wait_until(lambda: app.scan._handler.scan_result["ts"] is not None)
        full = (await read(bus, path=SCAN_CHAR_PATH)).body[0]
        assert len(full) <= MAX_ATTRIBUTE_BYTES
        kept = json.loads(full)["networks"]
        assert 0 < len(kept) < len(networks)
        assert kept == networks[: len(kept)]

    @pytest.mark.asyncio
    async def test_stop_notify(self, bus: FakeBus, app: GattApplication) -> None:
        await bus.invoke(SCAN_CHAR_PATH, GATT_CHRC_IFACE, "StartNotify")
        await wait_until(lambda: len(value_notifications(bus, SCAN_CHAR_PATH)) == 1)
        await bus.invoke(SCAN_CHAR_PATH, GATT_CHRC_IFACE, "StopNotify")
        assert not app.scan.notifying
        await write(bus, b'{"cmd":"scan_wifi"}')
        await wait_until(lambda: app.scan._handler.scan_result["ts"] is not None)
        await read(bus)
        assert len(value_notifications(bus, SCAN_CHAR_PATH)) == 1


class TestCommandCharacteristic:
    @pytest.mark.asyncio
    async def test_single_write_executes_command_and_notifies(
        self, bus: FakeBus, app: GattApplication, wifi: FakeWifi
    ) -> None:
        await bus.invoke(STATUS_CHAR_PATH, GATT_CHRC_IFACE, "StartNotify")
        await wait_until(lambda: len(value_notifications(bus)) == 1)

        reply = await write(bus, CONNECT)
        assert reply.message_type == MessageType.METHOD_RETURN
        assert reply.signature == ""
        await wait_until(lambda: len(value_notifications(bus)) == 2)
        assert ("connect", "BoatNet", WIFI_PASSWORD, False) in wifi.calls
        last_cmd = last_status(bus)["last_cmd"]
        assert last_cmd == {"ok": True, "cmd": "connect_wifi", "ts": last_cmd["ts"]}
        assert isinstance(last_cmd["ts"], int)

    @pytest.mark.asyncio
    async def test_write_without_token_is_accepted(self, bus: FakeBus, app: GattApplication, wifi: FakeWifi) -> None:
        await write(bus, json.dumps({"cmd": "hotspot", "enable": True, "token": "stale"}).encode())
        await wait_until(lambda: ("hotspot", True) in wifi.calls)

    @pytest.mark.asyncio
    async def test_chunked_newline_framed_writes(self, bus: FakeBus, app: GattApplication, wifi: FakeWifi) -> None:
        message = CONNECT + b"\n"
        for start in range(0, len(message), 20):
            reply = await write(bus, message[start : start + 20])
            assert reply.message_type == MessageType.METHOD_RETURN
        await wait_until(lambda: ("connect", "BoatNet", WIFI_PASSWORD, False) in wifi.calls)

    @pytest.mark.asyncio
    async def test_att_long_write_with_offsets(self, bus: FakeBus, app: GattApplication, wifi: FakeWifi) -> None:
        for offset in range(0, len(CONNECT), 18):
            await write(bus, CONNECT[offset : offset + 18], offset)
        await wait_until(lambda: ("connect", "BoatNet", WIFI_PASSWORD, False) in wifi.calls)

    @pytest.mark.asyncio
    async def test_writes_are_buffered_per_device(self, bus: FakeBus, app: GattApplication, wifi: FakeWifi) -> None:
        other = json.dumps({"cmd": "set_hotspot", "enabled": True}).encode()
        await write(bus, CONNECT[:20], device=DEVICE_A)
        await write(bus, other[:15], device=DEVICE_B)
        await write(bus, CONNECT[20:] + b"\n", device=DEVICE_A)
        await wait_until(lambda: ("connect", "BoatNet", WIFI_PASSWORD, False) in wifi.calls)
        await write(bus, other[15:] + b"\n", device=DEVICE_B)
        await wait_until(lambda: ("hotspot", True) in wifi.calls)

    @pytest.mark.asyncio
    async def test_overflow_is_invalid_value_length_and_recorded(
        self, bus: FakeBus, app: GattApplication, handler: CommandHandler
    ) -> None:
        await write(bus, b"{" + b"x" * 4000)
        reply = await write(bus, b"y" * 200)
        assert reply.message_type == MessageType.ERROR
        assert reply.error_name == "org.bluez.Error.InvalidValueLength"
        assert handler.last_cmd is not None
        assert not handler.last_cmd["ok"]
        assert "exceeds 4096 bytes" in handler.last_cmd["error"]

    @pytest.mark.asyncio
    async def test_offset_gap_is_invalid_offset(self, bus: FakeBus, app: GattApplication) -> None:
        await write(bus, b'{"cmd":')
        reply = await write(bus, b'"refresh"}', offset=50)
        assert reply.message_type == MessageType.ERROR
        assert reply.error_name == "org.bluez.Error.InvalidOffset"

    @pytest.mark.asyncio
    async def test_rejected_command_is_reported_in_status(
        self, bus: FakeBus, app: GattApplication, handler: CommandHandler, wifi: FakeWifi
    ) -> None:
        await write(bus, b'{"cmd":"reboot"}')
        await wait_until(lambda: handler.last_cmd is not None)
        last_cmd = json.loads((await read(bus)).body[0])["last_cmd"]
        assert last_cmd["ok"] is False
        assert last_cmd["cmd"] == "reboot"
        assert last_cmd["error"] == "unknown command 'reboot'"
        assert set(wifi.calls) == {("status",)}

    @pytest.mark.asyncio
    async def test_no_secrets_on_the_bus(self, bus: FakeBus, app: GattApplication, wifi: FakeWifi) -> None:
        await bus.invoke(STATUS_CHAR_PATH, GATT_CHRC_IFACE, "StartNotify")
        await bus.invoke(SCAN_CHAR_PATH, GATT_CHRC_IFACE, "StartNotify")
        await write(bus, CONNECT)
        await write(bus, json.dumps({"cmd": "set_hotspot", "enabled": True}).encode())
        await wait_until(lambda: ("hotspot", True) in wifi.calls)
        await write(bus, b'{"cmd":"scan_wifi"}')
        await wait_until(lambda: ("scan",) in wifi.calls)
        await read(bus)
        await read(bus, path=SCAN_CHAR_PATH)
        for message in bus.sent:
            raw = message._marshall(negotiate_unix_fd=False)  # type: ignore[no-untyped-call]
            assert_no_secrets(raw.decode("utf-8", "replace"))
