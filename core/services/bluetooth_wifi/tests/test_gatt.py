# pylint: disable=redefined-outer-name
# pylint: disable=unused-argument
import json
from typing import AsyncIterator, Dict, List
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
    SERVICE_PATH,
    STATUS_CHAR_PATH,
    Advertisement,
    GattApplication,
)
from bluetooth_wifi.protocol import (
    COMMAND_CHAR_UUID,
    SERVICE_UUID,
    STATUS_CHAR_UUID,
    CommandHandler,
)
from dbus_next.constants import MessageType
from dbus_next.message import Message
from dbus_next.service import ServiceInterface
from dbus_next.signature import Variant
from tests.helpers import (
    SECRET,
    WIFI_PASSWORD,
    FakeBus,
    FakeWifi,
    assert_no_secrets,
    wait_until,
)

DBUS_OM_IFACE = "org.freedesktop.DBus.ObjectManager"
DEVICE_A = "/org/bluez/hci0/dev_AA_AA_AA_AA_AA_AA"
DEVICE_B = "/org/bluez/hci0/dev_BB_BB_BB_BB_BB_BB"
CONNECT = json.dumps(
    {
        "cmd": "connect",
        "ssid": "BoatNet",
        "password": WIFI_PASSWORD,
        "hidden": False,
        "token": SECRET,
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
def handler(wifi: FakeWifi) -> CommandHandler:
    return CommandHandler(wifi, SECRET)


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


async def read(bus: FakeBus, offset: int = 0) -> Message:
    return await bus.invoke(
        STATUS_CHAR_PATH,
        GATT_CHRC_IFACE,
        "ReadValue",
        "a{sv}",
        [{"offset": Variant("q", offset)}],
    )


async def write(bus: FakeBus, value: bytes, offset: int = 0, device: str = DEVICE_A) -> Message:
    return await bus.invoke(
        COMMAND_CHAR_PATH,
        GATT_CHRC_IFACE,
        "WriteValue",
        "aya{sv}",
        [value, write_options(offset, device)],
    )


def value_notifications(bus: FakeBus) -> List[bytes]:
    values = []
    for signal in bus.signals("PropertiesChanged"):
        assert signal.path == STATUS_CHAR_PATH
        assert signal.interface == DBUS_PROP_IFACE
        assert signal.signature == "sa{sv}as"
        interface, changed, invalidated = signal.body
        assert interface == GATT_CHRC_IFACE
        assert invalidated == []
        assert changed["Value"].signature == "ay"
        values.append(changed["Value"].value)
    return values


class TestDBusSignatures:
    @staticmethod
    def signatures(interface: ServiceInterface) -> Dict[str, tuple[str, str]]:
        methods = ServiceInterface._get_methods(interface)  # type: ignore[no-untyped-call]
        return {m.name: (m.in_signature, m.out_signature) for m in methods}

    def test_characteristic_methods_match_bluez_api(self, app: GattApplication) -> None:
        assert self.signatures(app.status) == {
            "ReadValue": ("a{sv}", "ay"),
            "StartNotify": ("", ""),
            "StopNotify": ("", ""),
        }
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
        assert props(app.status) == {"UUID": "s", "Service": "o", "Flags": "as"}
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
        assert set(objects) == {SERVICE_PATH, STATUS_CHAR_PATH, COMMAND_CHAR_PATH}

        service = objects[SERVICE_PATH][GATT_SERVICE_IFACE]
        assert service["UUID"] == Variant("s", SERVICE_UUID)
        assert service["Primary"] == Variant("b", True)
        assert service["Characteristics"] == Variant("ao", [STATUS_CHAR_PATH, COMMAND_CHAR_PATH])

        status = objects[STATUS_CHAR_PATH][GATT_CHRC_IFACE]
        assert status["UUID"] == Variant("s", STATUS_CHAR_UUID)
        assert status["Service"] == Variant("o", SERVICE_PATH)
        assert status["Flags"] == Variant("as", ["read", "notify"])

        command = objects[COMMAND_CHAR_PATH][GATT_CHRC_IFACE]
        assert command["UUID"] == Variant("s", COMMAND_CHAR_UUID)
        assert command["Service"] == Variant("o", SERVICE_PATH)
        assert command["Flags"] == Variant("as", ["encrypt-authenticated-write"])

    @pytest.mark.asyncio
    async def test_allow_unencrypted_uses_plain_write(self, bus: FakeBus, handler: CommandHandler) -> None:
        application = GattApplication(bus, handler, allow_unencrypted=True)
        application.export()
        (objects,) = (await bus.invoke(APP_PATH, DBUS_OM_IFACE, "GetManagedObjects")).body
        assert objects[COMMAND_CHAR_PATH][GATT_CHRC_IFACE]["Flags"] == Variant("as", ["write"])
        application.close()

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
        assert status["ssid"] == "BoatNet"
        assert status["last_cmd"] is None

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
        assert json.loads(received)["ssid"] == "BoatNet"
        assert wifi.calls == [("status",)]

    @pytest.mark.asyncio
    async def test_read_blob_without_snapshot_fetches_fresh_status(
        self, bus: FakeBus, app: GattApplication, wifi: FakeWifi
    ) -> None:
        reply = await read(bus, 3)
        assert reply.message_type == MessageType.METHOD_RETURN
        assert wifi.calls == [("status",)]

    @pytest.mark.asyncio
    async def test_read_past_end_is_invalid_offset(self, bus: FakeBus, app: GattApplication) -> None:
        reply = await read(bus, 10_000)
        assert reply.message_type == MessageType.ERROR
        assert reply.error_name == "org.bluez.Error.InvalidOffset"

    @pytest.mark.asyncio
    async def test_read_failure_is_bluez_failed(self, bus: FakeBus, app: GattApplication, wifi: FakeWifi) -> None:
        with mock.patch.object(wifi, "get_status", side_effect=RuntimeError("boom")):
            reply = await read(bus)
        assert reply.message_type == MessageType.ERROR
        assert reply.error_name == "org.bluez.Error.Failed"

    @pytest.mark.asyncio
    async def test_start_notify_sends_properties_changed(self, bus: FakeBus, app: GattApplication) -> None:
        reply = await bus.invoke(STATUS_CHAR_PATH, GATT_CHRC_IFACE, "StartNotify")
        assert reply.message_type == MessageType.METHOD_RETURN
        await wait_until(lambda: len(value_notifications(bus)) == 1)
        assert json.loads(value_notifications(bus)[0])["ssid"] == "BoatNet"
        assert app.status.notifying

    @pytest.mark.asyncio
    async def test_poll_notifies_only_on_change(self, bus: FakeBus, app: GattApplication, wifi: FakeWifi) -> None:
        with mock.patch.object(gatt, "NOTIFY_POLL_INTERVAL_S", 0.01):
            await bus.invoke(STATUS_CHAR_PATH, GATT_CHRC_IFACE, "StartNotify")
            await wait_until(lambda: len(value_notifications(bus)) == 1)
            await wait_until(lambda: len(wifi.calls) >= 4)
            assert len(value_notifications(bus)) == 1
            wifi.status["ssid"] = "OtherNet"
            await wait_until(lambda: len(value_notifications(bus)) == 2)
            assert json.loads(value_notifications(bus)[1])["ssid"] == "OtherNet"

    @pytest.mark.asyncio
    async def test_stop_notify_stops_notifications(self, bus: FakeBus, app: GattApplication, wifi: FakeWifi) -> None:
        with mock.patch.object(gatt, "NOTIFY_POLL_INTERVAL_S", 0.01):
            await bus.invoke(STATUS_CHAR_PATH, GATT_CHRC_IFACE, "StartNotify")
            await wait_until(lambda: len(value_notifications(bus)) == 1)
            await bus.invoke(STATUS_CHAR_PATH, GATT_CHRC_IFACE, "StopNotify")
            assert not app.status.notifying
            wifi.status["ssid"] = "OtherNet"
            calls_before = len(wifi.calls)
            await write(bus, b'{"cmd":"status"}')
            await wait_until(lambda: len(wifi.calls) > calls_before)
        assert len(value_notifications(bus)) == 1

    @pytest.mark.asyncio
    async def test_start_notify_twice_is_harmless(self, bus: FakeBus, app: GattApplication) -> None:
        await bus.invoke(STATUS_CHAR_PATH, GATT_CHRC_IFACE, "StartNotify")
        await bus.invoke(STATUS_CHAR_PATH, GATT_CHRC_IFACE, "StartNotify")
        await wait_until(lambda: len(value_notifications(bus)) >= 1)
        assert len(value_notifications(bus)) == 1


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
        last_cmd = json.loads(value_notifications(bus)[1])["last_cmd"]
        assert last_cmd == {"cmd": "connect", "ok": True, "message": "accepted"}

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
        other = json.dumps({"cmd": "hotspot", "enable": True, "token": SECRET}).encode()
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
        assert "exceeds 4096 bytes" in handler.last_cmd["message"]

    @pytest.mark.asyncio
    async def test_offset_gap_is_invalid_offset(self, bus: FakeBus, app: GattApplication) -> None:
        await write(bus, b'{"cmd":')
        reply = await write(bus, b'"status"}', offset=50)
        assert reply.message_type == MessageType.ERROR
        assert reply.error_name == "org.bluez.Error.InvalidOffset"

    @pytest.mark.asyncio
    async def test_rejected_token_is_reported_in_status(
        self, bus: FakeBus, app: GattApplication, wifi: FakeWifi
    ) -> None:
        await write(bus, CONNECT.replace(SECRET.encode(), b"wrong-token"))
        await wait_until(lambda: app.command._handler.last_cmd is not None)
        status = json.loads((await read(bus)).body[0])
        assert status["last_cmd"] == {
            "cmd": "connect",
            "ok": False,
            "message": "authentication failed: invalid token",
        }
        assert not [call for call in wifi.calls if call[0] == "connect"]

    @pytest.mark.asyncio
    async def test_no_secrets_on_the_bus(self, bus: FakeBus, app: GattApplication, wifi: FakeWifi) -> None:
        await bus.invoke(STATUS_CHAR_PATH, GATT_CHRC_IFACE, "StartNotify")
        await write(bus, CONNECT)
        await write(
            bus,
            json.dumps({"cmd": "hotspot", "enable": True, "token": SECRET}).encode(),
        )
        await wait_until(lambda: ("hotspot", True) in wifi.calls)
        await read(bus)
        for message in bus.sent:
            raw = message._marshall(negotiate_unix_fd=False)  # type: ignore[no-untyped-call]
            assert_no_secrets(raw.decode("utf-8", "replace"))
