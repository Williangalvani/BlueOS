# pylint: disable=redefined-outer-name
import asyncio
import copy
import json
from typing import Any, Callable, Dict, List, Tuple
from unittest import mock

import pytest
from bluetooth_wifi import protocol
from bluetooth_wifi.protocol import (
    COMMAND_CHAR_UUID,
    MAX_ATTRIBUTE_BYTES,
    SCAN_CHAR_UUID,
    SERVICE_UUID,
    STATUS_CHAR_UUID,
    ChunkedWriteBuffer,
    CommandHandler,
    InvalidWriteOffset,
    WriteBufferOverflow,
    encode_json,
    encode_scan,
    encode_status,
    read_offset,
    slice_for_offset,
    status_change_key,
)
from dbus_next.signature import Variant
from tests.helpers import (
    HOTSPOT_PASSWORD,
    SCAN_NETWORKS,
    SYSTEM_STATUS,
    WIFI_PASSWORD,
    FakeSystem,
    FakeWifi,
    LogCapture,
    assert_no_secrets,
)

NOW = 1_766_000_000
SSID_32_BYTES = "\U0001f6a4" * 8
LONG_ERROR = "Falha na conex\u00e3o: " + "\u00e7" * 200


def encode(obj: Any) -> bytes:
    return json.dumps(obj).encode("utf-8")


def worst_case_status() -> Dict[str, Any]:
    return {
        "v": "0.2",
        "ts": NOW,
        "hostname": "blueos-" + "x" * 56,
        "blueos_version": "1.4.0-beta.12",
        "uptime_s": 31_536_000,
        "wifi": {
            "ok": False,
            "state": "disconnected",
            "wpa_state": "4WAY_HANDSHAKE",
            "ssid": SSID_32_BYTES,
            "ip_address": "192.168.100.200",
            "mode": "station",
            "hotspot_enabled": False,
            "hotspot_supported": True,
            "signal": -87,
            "error": LONG_ERROR,
        },
        "ethernet": {
            "present": True,
            "up": True,
            "carrier": True,
            "speed_mbps": 1000,
            "ips": [f"192.168.{index}.{index + 100}" for index in range(8)],
        },
        "zerotier": [f"10.147.{index}.{index + 200}" for index in range(8)],
        "autopilot": {
            "reachable": True,
            "connected": True,
            "board": "Navigator",
            "platform": "navigator64",
            "firmware": "4.5.2-dev",
        },
        "last_cmd": {"ok": False, "cmd": "connect_wifi", "error": LONG_ERROR, "ts": NOW},
    }


def long_networks(count: int = 15) -> List[Dict[str, Any]]:
    return [
        {"ssid": f"{SSID_32_BYTES[:7]}{index:04d}", "signal": -40 - index, "secured": index % 2 == 0}
        for index in range(count)
    ]


def connect_cmd(**overrides: Any) -> Dict[str, Any]:
    cmd: Dict[str, Any] = {
        "cmd": "connect_wifi",
        "ssid": "BoatNet",
        "password": WIFI_PASSWORD,
        "hidden": False,
    }
    cmd.update(overrides)
    return cmd


def ok_result(cmd: str) -> Dict[str, Any]:
    return {"ok": True, "cmd": cmd, "error": None, "ts": NOW}


def error_result(cmd: Any, error: str) -> Dict[str, Any]:
    return {"ok": False, "cmd": cmd, "error": error, "ts": NOW}


@pytest.fixture
def wifi() -> FakeWifi:
    return FakeWifi()


@pytest.fixture
def system() -> FakeSystem:
    return FakeSystem()


@pytest.fixture
def handler(wifi: FakeWifi, system: FakeSystem) -> CommandHandler:
    return CommandHandler(wifi, system, clock=lambda: NOW + 0.7)


def test_uuids() -> None:
    assert SERVICE_UUID == "7b4e0001-3c91-4d8a-9b2f-6a1e5c8d0000"
    assert STATUS_CHAR_UUID == "7b4e0002-3c91-4d8a-9b2f-6a1e5c8d0000"
    assert COMMAND_CHAR_UUID == "7b4e0003-3c91-4d8a-9b2f-6a1e5c8d0000"
    assert SCAN_CHAR_UUID == "7b4e0004-3c91-4d8a-9b2f-6a1e5c8d0000"


class TestCommands:
    @pytest.mark.asyncio
    async def test_connect(self, handler: CommandHandler, wifi: FakeWifi) -> None:
        result = await handler.handle_raw(encode(connect_cmd()))
        assert result == ok_result("connect_wifi")
        assert wifi.calls == [("connect", "BoatNet", WIFI_PASSWORD, False)]
        assert handler.last_cmd == ok_result("connect_wifi")

    @pytest.mark.asyncio
    async def test_legacy_connect_alias(self, handler: CommandHandler, wifi: FakeWifi) -> None:
        assert await handler.handle(connect_cmd(cmd="connect")) == ok_result("connect_wifi")
        assert wifi.calls == [("connect", "BoatNet", WIFI_PASSWORD, False)]

    @pytest.mark.asyncio
    async def test_connect_hidden(self, handler: CommandHandler, wifi: FakeWifi) -> None:
        await handler.handle(connect_cmd(hidden=True))
        assert wifi.calls == [("connect", "BoatNet", WIFI_PASSWORD, True)]

    @pytest.mark.asyncio
    async def test_connect_hidden_defaults_false_and_password_optional(
        self, handler: CommandHandler, wifi: FakeWifi
    ) -> None:
        cmd = connect_cmd()
        del cmd["hidden"], cmd["password"]
        assert (await handler.handle(cmd))["ok"]
        assert wifi.calls == [("connect", "BoatNet", "", False)]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("token", ["Tok3nAbCdEfGh123", "", None, 12345, ["x"], {"t": "x"}])
    async def test_stray_token_is_ignored(self, handler: CommandHandler, wifi: FakeWifi, token: Any) -> None:
        assert (await handler.handle(connect_cmd(token=token)))["ok"]
        assert (await handler.handle({"cmd": "set_hotspot", "enabled": True, "token": token}))["ok"]
        assert wifi.calls == [("connect", "BoatNet", WIFI_PASSWORD, False), ("hotspot", True)]

    @pytest.mark.asyncio
    async def test_unknown_keys_are_ignored(self, handler: CommandHandler, wifi: FakeWifi) -> None:
        assert (await handler.handle(connect_cmd(id=7, extra={"nested": [1, 2]}, v="0.2")))["ok"]
        assert (await handler.handle({"cmd": "scan_wifi", "limit": 3}))["ok"]
        assert wifi.calls == [("connect", "BoatNet", WIFI_PASSWORD, False), ("scan",)]

    @pytest.mark.asyncio
    async def test_set_hotspot(self, handler: CommandHandler, wifi: FakeWifi) -> None:
        assert await handler.handle({"cmd": "set_hotspot", "enabled": True}) == ok_result("set_hotspot")
        assert (await handler.handle({"cmd": "set_hotspot", "enabled": False}))["ok"]
        assert wifi.calls == [("hotspot", True), ("hotspot", False)]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "command",
        [
            {"cmd": "hotspot", "enable": True},
            {"cmd": "hotspot", "enabled": True},
            {"cmd": "set_hotspot", "enable": True},
        ],
    )
    async def test_legacy_hotspot_names(self, handler: CommandHandler, wifi: FakeWifi, command: Dict[str, Any]) -> None:
        assert await handler.handle(command) == ok_result("set_hotspot")
        assert wifi.calls == [("hotspot", True)]

    @pytest.mark.asyncio
    @pytest.mark.parametrize("cmd", ["refresh", "status"])
    async def test_refresh_keeps_last_cmd(self, handler: CommandHandler, wifi: FakeWifi, cmd: str) -> None:
        await handler.handle(connect_cmd())
        before = handler.last_cmd
        assert await handler.handle({"cmd": cmd}) == ok_result("refresh")
        assert handler.last_cmd == before
        assert wifi.calls == [("connect", "BoatNet", WIFI_PASSWORD, False)]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "cmd, expected",
        [
            (connect_cmd(ssid=""), "ssid"),
            (connect_cmd(ssid=None), "ssid"),
            (connect_cmd(ssid="x" * 33), "ssid"),
            (connect_cmd(password=123), "password"),
            (connect_cmd(password="short"), "password"),
            (connect_cmd(password="x" * 64), "password"),
            (connect_cmd(hidden="true"), "hidden"),
            ({"cmd": "set_hotspot"}, "enabled"),
            ({"cmd": "set_hotspot", "enabled": 1}, "enabled"),
            ({"cmd": "hotspot", "enable": "yes"}, "enabled"),
            ({"cmd": "reboot"}, "unknown command 'reboot'"),
            ({"ssid": "x"}, "cmd"),
            ({"cmd": 5}, "cmd"),
            ({"cmd": ""}, "cmd"),
        ],
    )
    async def test_validation_errors(
        self, handler: CommandHandler, wifi: FakeWifi, cmd: Dict[str, Any], expected: str
    ) -> None:
        result = await handler.handle(cmd)
        assert not result["ok"]
        assert expected in result["error"]
        assert "short" not in result["error"]
        assert result == handler.last_cmd
        assert not wifi.calls

    @pytest.mark.asyncio
    async def test_unknown_command_is_an_error_result(self, handler: CommandHandler) -> None:
        cmd = "x" * 40
        result = await handler.handle({"cmd": cmd})
        assert result == error_result("x" * 32, f"unknown command {'x' * 32!r}")

    @pytest.mark.asyncio
    async def test_64_char_hex_psk_is_accepted(self, handler: CommandHandler) -> None:
        assert (await handler.handle(connect_cmd(password="ab" * 32)))["ok"]

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "raw, expected",
        [
            (b"not json", "not valid JSON"),
            (b"\xff\xfe", "not valid UTF-8"),
            (b"[1,2]", "JSON object"),
            (b'"connect"', "JSON object"),
        ],
    )
    async def test_invalid_payloads(self, handler: CommandHandler, raw: bytes, expected: str) -> None:
        result = await handler.handle_raw(raw)
        assert not result["ok"]
        assert expected in result["error"]
        assert result["cmd"] is None

    @pytest.mark.asyncio
    async def test_backend_failure_recorded(self, system: FakeSystem) -> None:
        handler = CommandHandler(FakeWifi(connect_ok=False), system, clock=lambda: NOW)
        assert await handler.handle(connect_cmd()) == error_result("connect_wifi", "failed")
        assert handler.last_cmd == error_result("connect_wifi", "failed")

    @pytest.mark.asyncio
    async def test_backend_exception_recorded(self, handler: CommandHandler, wifi: FakeWifi, logs: LogCapture) -> None:
        with mock.patch.object(wifi, "connect", side_effect=RuntimeError(f"boom {WIFI_PASSWORD}")):
            result = await handler.handle(connect_cmd())
        assert result == error_result("connect_wifi", "internal error (RuntimeError)")
        assert WIFI_PASSWORD not in logs.text

    @pytest.mark.asyncio
    async def test_concurrent_commands_rejected(self, handler: CommandHandler, wifi: FakeWifi) -> None:
        started = asyncio.Event()
        release = asyncio.Event()

        async def slow_connect(*_args: Any, **_kwargs: Any) -> Dict[str, Any]:
            started.set()
            await release.wait()
            return {"ok": True, "message": "accepted"}

        with mock.patch.object(wifi, "connect", slow_connect):
            first = asyncio.ensure_future(handler.handle(connect_cmd()))
            await asyncio.wait_for(started.wait(), 5)
            hotspot = await handler.handle({"cmd": "set_hotspot", "enabled": True})
            scan = await handler.handle({"cmd": "scan_wifi"})
            release.set()
            assert (await asyncio.wait_for(first, 5))["ok"]
        assert hotspot == error_result("set_hotspot", "another command is in progress")
        assert scan == error_result("scan_wifi", "another command is in progress")
        assert handler.last_cmd == ok_result("connect_wifi")


class TestScan:
    def test_initial_scan_payload(self, handler: CommandHandler) -> None:
        assert handler.scan_payload() == b'{"ok":true,"networks":[],"ts":null}'

    @pytest.mark.asyncio
    async def test_scan_caches_networks(self, handler: CommandHandler, wifi: FakeWifi) -> None:
        assert await handler.handle({"cmd": "scan_wifi"}) == ok_result("scan_wifi")
        assert wifi.calls == [("scan",)]
        assert handler.scan_result == {"ok": True, "networks": SCAN_NETWORKS, "ts": NOW}
        raw = handler.scan_payload()
        assert raw == encode_json(json.loads(raw))
        assert json.loads(raw) == {"ok": True, "networks": SCAN_NETWORKS, "ts": NOW}

    @pytest.mark.asyncio
    async def test_scan_failure_replaces_cache(self, handler: CommandHandler, wifi: FakeWifi) -> None:
        await handler.handle({"cmd": "scan_wifi"})
        wifi.scan_outcome = {"ok": False, "message": "scan busy, retry", "networks": []}
        assert await handler.handle({"cmd": "scan_wifi"}) == error_result("scan_wifi", "scan busy, retry")
        assert json.loads(handler.scan_payload()) == {
            "ok": False,
            "error": "scan busy, retry",
            "networks": [],
            "ts": NOW,
        }

    @pytest.mark.asyncio
    async def test_scan_exception_is_reported(self, handler: CommandHandler, wifi: FakeWifi) -> None:
        with mock.patch.object(wifi, "scan", side_effect=RuntimeError("boom")):
            result = await handler.handle({"cmd": "scan_wifi"})
        assert result == error_result("scan_wifi", "internal error (RuntimeError)")
        assert handler.scan_result["error"] == "internal error (RuntimeError)"
        assert handler.scan_result["networks"] == []

    @pytest.mark.asyncio
    async def test_scan_result_appears_in_status(self, handler: CommandHandler) -> None:
        await handler.handle({"cmd": "scan_wifi"})
        assert (await handler.build_status())["last_cmd"] == ok_result("scan_wifi")

    @pytest.mark.asyncio
    async def test_payload_keeps_the_strongest_networks_that_fit(self, handler: CommandHandler, wifi: FakeWifi) -> None:
        networks = long_networks()
        wifi.scan_outcome["networks"] = networks
        await handler.handle({"cmd": "scan_wifi"})
        assert handler.scan_result["networks"] == networks
        raw = handler.scan_payload()
        assert len(encode_json(handler.scan_result)) > MAX_ATTRIBUTE_BYTES
        assert len(raw) <= MAX_ATTRIBUTE_BYTES
        kept = json.loads(raw)["networks"]
        assert 0 < len(kept) < len(networks)
        assert kept == networks[: len(kept)]
        assert len(encode_json({"ok": True, "networks": networks[: len(kept) + 1], "ts": NOW})) > MAX_ATTRIBUTE_BYTES


class TestEncodeScan:
    def test_everything_that_fits_is_unchanged(self) -> None:
        scan = {"ok": True, "networks": SCAN_NETWORKS, "ts": NOW}
        assert encode_scan(scan) == encode_json(scan)

    @pytest.mark.parametrize("limit", [MAX_ATTRIBUTE_BYTES, 300, 120])
    def test_stops_at_the_first_network_that_does_not_fit(self, limit: int) -> None:
        networks = long_networks()
        raw = encode_scan({"ok": True, "networks": networks, "ts": NOW}, limit)
        assert len(raw) <= limit
        kept = json.loads(raw)["networks"]
        assert kept == networks[: len(kept)]
        assert len(encode_json({"ok": True, "networks": networks[: len(kept) + 1], "ts": NOW})) > limit

    def test_keeps_key_order(self) -> None:
        raw = encode_scan({"ok": True, "networks": long_networks(), "ts": NOW})
        assert list(json.loads(raw)) == ["ok", "networks", "ts"]

    def test_long_error_is_truncated_to_fit(self) -> None:
        scan = {"ok": False, "error": LONG_ERROR * 2, "networks": [], "ts": NOW}
        raw = encode_scan(scan)
        assert len(raw) <= MAX_ATTRIBUTE_BYTES
        decoded = json.loads(raw)
        assert decoded["error"] == LONG_ERROR[:57] + "..."
        assert decoded == dict(scan, error=decoded["error"])

    def test_short_error_is_unchanged(self) -> None:
        scan = {"ok": False, "error": "scan busy, retry", "networks": [], "ts": NOW}
        assert encode_scan(scan) == encode_json(scan)

    def test_does_not_modify_its_input(self) -> None:
        scan = {"ok": True, "networks": long_networks(), "ts": NOW}
        original = copy.deepcopy(scan)
        encode_scan(scan)
        assert scan == original


class TestStatus:
    @pytest.mark.asyncio
    async def test_structure(self, handler: CommandHandler) -> None:
        status = await handler.build_status()
        assert status == {
            "v": "0.2",
            "ts": NOW,
            "hostname": "blueos",
            "blueos_version": "1.4.0",
            "uptime_s": 1234,
            "wifi": {
                "ok": True,
                "state": "connected",
                "wpa_state": "COMPLETED",
                "ssid": "BoatNet",
                "ip_address": "192.168.1.42",
                "mode": "station",
                "hotspot_enabled": False,
                "hotspot_supported": True,
                "signal": None,
            },
            "ethernet": SYSTEM_STATUS["ethernet"],
            "zerotier": ["10.147.17.5"],
            "autopilot": SYSTEM_STATUS["autopilot"],
            "last_cmd": None,
        }
        assert list(status) == [
            "v",
            "ts",
            "hostname",
            "blueos_version",
            "uptime_s",
            "wifi",
            "ethernet",
            "zerotier",
            "autopilot",
            "last_cmd",
        ]

    @pytest.mark.asyncio
    async def test_payload_leaves_out_nulls_and_wpa_state(self, handler: CommandHandler) -> None:
        status = json.loads(encode_status(await handler.build_status()))
        assert status == {
            "v": "0.2",
            "ts": NOW,
            "hostname": "blueos",
            "blueos_version": "1.4.0",
            "uptime_s": 1234,
            "wifi": {
                "ok": True,
                "state": "connected",
                "ssid": "BoatNet",
                "ip_address": "192.168.1.42",
                "mode": "station",
                "hotspot_enabled": False,
                "hotspot_supported": True,
            },
            "ethernet": SYSTEM_STATUS["ethernet"],
            "zerotier": ["10.147.17.5"],
            "autopilot": SYSTEM_STATUS["autopilot"],
        }

    @pytest.mark.asyncio
    async def test_payload_is_compact_and_includes_last_cmd(self, handler: CommandHandler) -> None:
        await handler.handle(connect_cmd())
        raw = encode_status(await handler.build_status())
        assert b" " not in raw
        assert raw == json.dumps(json.loads(raw), separators=(",", ":"), ensure_ascii=False).encode()
        assert json.loads(raw)["last_cmd"] == {"ok": True, "cmd": "connect_wifi", "ts": NOW}

    @pytest.mark.asyncio
    async def test_payload_of_failed_command(self, handler: CommandHandler) -> None:
        await handler.handle_raw(b"not json")
        last_cmd = json.loads(encode_status(await handler.build_status()))["last_cmd"]
        assert last_cmd == {"ok": False, "error": "command is not valid JSON", "ts": NOW}

    @pytest.mark.asyncio
    async def test_wifi_error_is_nested(self, handler: CommandHandler, wifi: FakeWifi) -> None:
        wifi.status = {"ok": False, "error": "Wi-Fi manager unreachable (ConnectionRefusedError)"}
        status = await handler.build_status()
        assert status["wifi"]["ok"] is False
        assert status["wifi"]["error"] == "Wi-Fi manager unreachable (ConnectionRefusedError)"
        assert status["wifi"]["ssid"] is None
        assert "error" not in status

    @pytest.mark.asyncio
    async def test_utf8_ssid(self, handler: CommandHandler, wifi: FakeWifi) -> None:
        ssid = "Barco-\u00e7\u00e3o-\U0001f6a4"
        wifi.status["ssid"] = ssid
        assert ssid.encode("utf-8") in encode_status(await handler.build_status())

    @pytest.mark.asyncio
    async def test_backend_crashes_fall_back(self, handler: CommandHandler, wifi: FakeWifi, system: FakeSystem) -> None:
        with mock.patch.object(wifi, "get_status", side_effect=RuntimeError("boom")), mock.patch.object(
            system, "collect", side_effect=OSError("boom")
        ):
            status = await handler.build_status()
        assert status["wifi"]["ok"] is False
        assert status["wifi"]["error"] == "internal error (RuntimeError)"
        assert status["hostname"] is None
        assert status["ethernet"] is None
        assert status["zerotier"] == []
        assert status["autopilot"] is None

    @pytest.mark.asyncio
    async def test_unknown_wifi_keys_are_dropped(self, handler: CommandHandler, wifi: FakeWifi) -> None:
        wifi.status.update(password=WIFI_PASSWORD, hotspot_password=HOTSPOT_PASSWORD, psk="x")
        raw = encode_status(await handler.build_status()).decode("utf-8")
        assert_no_secrets(raw)
        assert "psk" not in raw
        assert "password" not in raw

    def test_change_key_ignores_volatile_fields(self) -> None:
        status: Dict[str, Any] = {"v": "0.2", "ts": 1, "uptime_s": 10, "wifi": {"ssid": "A"}}
        later = dict(status, ts=99, uptime_s=500)
        assert status_change_key(status) == status_change_key(later)
        assert status_change_key(status) != status_change_key(dict(status, wifi={"ssid": "B"}))

    @pytest.mark.asyncio
    async def test_no_secrets_in_payload_or_logs_after_all_commands(
        self, handler: CommandHandler, logs: LogCapture
    ) -> None:
        commands: List[Dict[str, Any]] = [
            connect_cmd(),
            connect_cmd(cmd="connect", token="Tok3n"),
            connect_cmd(password="short1"),
            connect_cmd(hidden=True),
            {"cmd": "set_hotspot", "enabled": True},
            {"cmd": "scan_wifi"},
            {"cmd": "refresh"},
        ]
        for cmd in commands:
            await handler.handle_raw(encode(cmd))
            assert_no_secrets(encode_status(await handler.build_status()).decode("utf-8"), "short1")
            assert_no_secrets(handler.scan_payload().decode("utf-8"), "short1")
        assert logs.records
        assert_no_secrets(logs.text, "short1")


TRUNCATED_ERROR = LONG_ERROR[:57] + "..."
# Each check holds once the matching reduction has been applied, in the order they are applied.
REDUCTION_CHECKS: List[Callable[[Dict[str, Any]], bool]] = [
    lambda status: status["last_cmd"]["error"] == status["wifi"].get("error", TRUNCATED_ERROR) == TRUNCATED_ERROR,
    lambda status: status["ethernet"]["ips"] == ["192.168.0.100", "192.168.1.101"]
    and status["zerotier"] == ["10.147.0.200", "10.147.1.201"],
    lambda status: "firmware" not in status["autopilot"],
    lambda status: "platform" not in status["autopilot"],
    lambda status: "error" not in status["wifi"],
]


class TestEncodeStatus:
    def test_nulls_are_left_out_everywhere(self) -> None:
        status = {
            "v": "0.2",
            "ts": NOW,
            "hostname": None,
            "blueos_version": None,
            "uptime_s": None,
            "wifi": {"ok": False, "state": None, "wpa_state": "SCANNING", "ssid": None, "mode": None, "signal": None},
            "ethernet": None,
            "zerotier": [],
            "autopilot": {"reachable": False, "connected": False, "board": None, "platform": None, "firmware": None},
            "last_cmd": {"ok": False, "cmd": None, "error": "command is not valid JSON", "ts": NOW},
        }
        assert json.loads(encode_status(status)) == {
            "v": "0.2",
            "ts": NOW,
            "wifi": {"ok": False, "wpa_state": "SCANNING"},
            "zerotier": [],
            "autopilot": {"reachable": False, "connected": False},
            "last_cmd": {"ok": False, "error": "command is not valid JSON", "ts": NOW},
        }

    def test_null_last_cmd_is_left_out(self) -> None:
        assert json.loads(encode_status({"v": "0.2", "ts": NOW, "last_cmd": None})) == {"v": "0.2", "ts": NOW}

    def test_wpa_state_is_left_out_when_state_is_known(self) -> None:
        wifi = {"ok": True, "state": "connected", "wpa_state": "COMPLETED"}
        assert json.loads(encode_status({"wifi": wifi})) == {"wifi": {"ok": True, "state": "connected"}}

    def test_status_that_fits_is_not_reduced(self) -> None:
        status = worst_case_status()
        raw = encode_status(status, limit=10_000)
        decoded = json.loads(raw)
        assert not any(check(decoded) for check in REDUCTION_CHECKS)
        del status["wifi"]["wpa_state"]
        assert decoded == status
        assert list(decoded) == list(status)
        assert len(encode_status(status, limit=len(raw))) == len(raw)

    @staticmethod
    def connected_status() -> Dict[str, Any]:
        return {
            "v": "0.2",
            "ts": NOW,
            "hostname": "blueos",
            "blueos_version": "1.5.0-beta.3",
            "uptime_s": 86_400,
            "wifi": {
                "ok": True,
                "state": "connected",
                "wpa_state": "COMPLETED",
                "ssid": "Marina-Guest-5G",
                "ip_address": "192.168.15.37",
                "mode": None,
                "hotspot_enabled": False,
                "hotspot_supported": True,
                "signal": None,
            },
            "ethernet": dict(SYSTEM_STATUS["ethernet"], ips=["192.168.2.2", "10.0.0.12"]),
            "zerotier": ["10.147.17.5"],
            "autopilot": SYSTEM_STATUS["autopilot"],
            "last_cmd": {"ok": True, "cmd": "connect_wifi", "error": None, "ts": NOW},
        }

    @staticmethod
    def without_nulls(status: Dict[str, Any]) -> Dict[str, Any]:
        expected = copy.deepcopy(status)
        for key in ("wpa_state", "mode", "signal"):
            del expected["wifi"][key]
        del expected["last_cmd"]["error"]
        return expected

    def test_oversized_status_with_nulls_only_loses_nulls(self) -> None:
        status = self.connected_status()
        status["autopilot"] = {"reachable": True, "connected": False, "board": None, "platform": None, "firmware": None}
        assert len(encode_json(status)) > 512
        expected = self.without_nulls(status)
        expected["autopilot"] = {"reachable": True, "connected": False}
        assert encode_status(status) == encode_json(expected)

    def test_connected_status_drops_firmware_and_platform(self) -> None:
        status = self.connected_status()
        expected = self.without_nulls(status)
        assert len(encode_json(expected)) > MAX_ATTRIBUTE_BYTES
        expected["autopilot"] = {"reachable": True, "connected": True, "board": "Navigator"}
        assert encode_status(status) == encode_json(expected)

    def test_worst_case_fits_in_one_attribute(self) -> None:
        raw = encode_status(worst_case_status())
        assert len(encode_json(worst_case_status())) > 3 * MAX_ATTRIBUTE_BYTES
        assert len(raw) <= MAX_ATTRIBUTE_BYTES
        decoded = json.loads(raw.decode("utf-8"))
        assert list(decoded) == ["v", "ts", "wifi", "last_cmd"]
        assert decoded["wifi"]["ssid"] == SSID_32_BYTES
        assert decoded["wifi"]["state"] == "disconnected"
        assert "error" not in decoded["wifi"]
        assert decoded["last_cmd"]["error"] == TRUNCATED_ERROR

    def test_long_ssid_and_errors_with_a_short_hostname_keep_the_addresses(self) -> None:
        status = worst_case_status()
        status["hostname"] = "blueos"
        status["wifi"]["error"] = status["last_cmd"]["error"] = "Wi-Fi Manager rejected the request: " + "x" * 100
        raw = encode_status(status)
        assert len(raw) <= MAX_ATTRIBUTE_BYTES
        decoded = json.loads(raw)
        assert list(decoded) == ["v", "ts", "hostname", "wifi", "ethernet", "last_cmd"]
        assert decoded["wifi"]["ssid"] == SSID_32_BYTES
        assert decoded["ethernet"]["ips"] == ["192.168.0.100", "192.168.1.101"]
        assert len(decoded["last_cmd"]["error"]) == 60

    def test_reductions_are_applied_in_order(self) -> None:
        status = worst_case_status()
        payload = encode_status(status, limit=10_000)
        for applied in range(1, len(REDUCTION_CHECKS) + 1):
            payload = encode_status(status, limit=len(payload) - 1)
            decoded = json.loads(payload)
            assert [check(decoded) for check in REDUCTION_CHECKS] == [
                index < applied for index in range(len(REDUCTION_CHECKS))
            ]
        assert list(decoded) == list(worst_case_status())

    def test_whole_sections_are_dropped_last(self) -> None:
        order = ["autopilot", "blueos_version", "uptime_s", "zerotier", "hostname", "ethernet", "last_cmd", "wifi"]
        status = worst_case_status()
        payload = encode_status(status, limit=10_000)
        for _ in REDUCTION_CHECKS:
            payload = encode_status(status, limit=len(payload) - 1)
        for dropped in range(1, len(order) + 1):
            payload = encode_status(status, limit=len(payload) - 1)
            assert list(json.loads(payload)) == [key for key in status if key not in order[:dropped]]
        assert json.loads(payload) == {"v": "0.2", "ts": NOW}

    @pytest.mark.parametrize("error", [LONG_ERROR, "\U0001f6a8" * 100, "x" * 61])
    def test_errors_are_truncated_on_a_character_boundary(self, error: str) -> None:
        status = worst_case_status()
        status["wifi"]["error"] = status["last_cmd"]["error"] = error
        raw = encode_status(status, limit=len(encode_status(status, limit=10_000)) - 1)
        decoded = json.loads(raw.decode("utf-8"))
        assert decoded["wifi"]["error"] == decoded["last_cmd"]["error"] == error[:57] + "..."
        assert len(decoded["last_cmd"]["error"]) == 60

    def test_short_errors_are_not_truncated(self) -> None:
        status = worst_case_status()
        status["wifi"]["error"] = status["last_cmd"]["error"] = "x" * 60
        decoded = json.loads(encode_status(status))
        assert decoded["last_cmd"]["error"] == "x" * 60

    @pytest.mark.parametrize(
        "path, value",
        [
            (("hostname",), "h" * 600),
            (("blueos_version",), "\u00e7" * 400),
            (("wifi", "state"), "s" * 1000),
            (("last_cmd", "cmd"), "\U0001f6a4" * 200),
        ],
    )
    def test_absurd_values_still_fit(self, path: Tuple[str, ...], value: str) -> None:
        status = worst_case_status()
        parent = status if len(path) == 1 else status[path[0]]
        parent[path[-1]] = value
        raw = encode_status(status)
        assert len(raw) <= MAX_ATTRIBUTE_BYTES
        decoded = json.loads(raw)
        assert decoded["v"] == "0.2"
        assert decoded["ts"] == NOW

    def test_does_not_modify_its_input(self) -> None:
        status = worst_case_status()
        encode_status(status)
        assert status == worst_case_status()


class TestChunkedWriteBuffer:
    def test_single_packet_json(self) -> None:
        buf = ChunkedWriteBuffer()
        assert buf.feed(b'{"cmd":"refresh"}') == [b'{"cmd":"refresh"}']
        assert len(buf) == 0

    def test_multi_chunk_newline_terminated(self) -> None:
        msg = encode(connect_cmd())
        buf = ChunkedWriteBuffer()
        chunks = [msg[i : i + 20] for i in range(0, len(msg), 20)]
        for chunk in chunks[:-1]:
            assert not buf.feed(chunk)
        assert buf.feed(chunks[-1] + b"\n") == [msg]
        assert len(buf) == 0

    def test_newline_frames_message_that_is_not_yet_valid_json(self) -> None:
        buf = ChunkedWriteBuffer()
        assert not buf.feed(b'{"cmd":"refresh",')
        assert not buf.feed(b'"x":1')
        assert buf.feed(b"\n") == [b'{"cmd":"refresh","x":1']

    def test_newline_in_last_chunk_and_crlf(self) -> None:
        buf = ChunkedWriteBuffer()
        assert not buf.feed(b'{"cmd":')
        assert buf.feed(b'"refresh"}\r\n') == [b'{"cmd":"refresh"}']

    def test_multiple_messages_in_one_write(self) -> None:
        buf = ChunkedWriteBuffer()
        out = buf.feed(b'{"cmd":"refresh"}\n\n{"cmd":"set_hotspot","enabled":true}\n{"cmd":')
        assert out == [b'{"cmd":"refresh"}', b'{"cmd":"set_hotspot","enabled":true}']
        assert buf.feed(b'"refresh"}\n') == [b'{"cmd":"refresh"}']

    def test_trailing_newline_after_single_packet_json_is_ignored(self) -> None:
        buf = ChunkedWriteBuffer()
        assert buf.feed(b'{"cmd":"refresh"}') == [b'{"cmd":"refresh"}']
        assert not buf.feed(b"\n")

    def test_utf8_split_across_chunks(self) -> None:
        msg = '{"cmd":"connect_wifi","ssid":"\u00e7\u00e3o"}'.encode("utf-8")
        split = msg.index("\u00e7".encode("utf-8")) + 1
        buf = ChunkedWriteBuffer()
        assert not buf.feed(msg[:split])
        assert buf.feed(msg[split:]) == [msg]

    def test_invalid_json_with_newline_is_still_delivered(self) -> None:
        assert ChunkedWriteBuffer().feed(b"garbage\n") == [b"garbage"]

    def test_overflow_resets(self) -> None:
        buf = ChunkedWriteBuffer(max_size=4096)
        buf.feed(b"{" + b"x" * 4000)
        with pytest.raises(WriteBufferOverflow):
            buf.feed(b"y" * 200)
        assert len(buf) == 0
        assert buf.feed(b'{"cmd":"refresh"}') == [b'{"cmd":"refresh"}']

    def test_exactly_max_size_is_allowed(self) -> None:
        body = b'{"cmd":"refresh","pad":"'
        msg = body + b"x" * (4096 - len(body) - 2) + b'"}'
        assert len(msg) == 4096
        assert ChunkedWriteBuffer().feed(msg) == [msg]

    def test_default_max_is_4096(self) -> None:
        assert ChunkedWriteBuffer().max_size == 4096
        with pytest.raises(WriteBufferOverflow):
            ChunkedWriteBuffer().feed(b"x" * 4097)

    def test_att_offset_long_write(self) -> None:
        msg = encode(connect_cmd())
        buf = ChunkedWriteBuffer()
        out: List[bytes] = []
        for offset in range(0, len(msg), 18):
            out += buf.feed(msg[offset : offset + 18], offset)
        assert out == [msg]

    def test_att_offset_rewrite_overwrites(self) -> None:
        buf = ChunkedWriteBuffer()
        buf.feed(b'{"cmd":"xx', 0)
        buf.feed(b'"yy', 7)
        assert buf.feed(b'"refresh"}', 7) == [b'{"cmd":"refresh"}']

    def test_att_offset_relative_to_segment_start(self) -> None:
        buf = ChunkedWriteBuffer()
        buf.feed(b'{"cmd":')
        assert not buf.feed(b'"ref', 0)
        assert buf.feed(b'resh"}\n', 4) == [b'{"cmd":"refresh"}']

    def test_att_offset_gap_rejected(self) -> None:
        buf = ChunkedWriteBuffer()
        buf.feed(b'{"cmd":', 0)
        with pytest.raises(InvalidWriteOffset):
            buf.feed(b'"refresh"}', 20)
        assert len(buf) == 0
        with pytest.raises(InvalidWriteOffset):
            buf.feed(b"x", -1)

    def test_stale_partial_write_discarded(self) -> None:
        now = [100.0]
        buf = ChunkedWriteBuffer(stale_timeout=10, clock=lambda: now[0])
        buf.feed(b'{"cmd":"connect_wifi","ssid":')
        now[0] += 11
        assert buf.feed(b'{"cmd":"refresh"}') == [b'{"cmd":"refresh"}']


class TestReadOffset:
    @pytest.mark.parametrize(
        "options, expected",
        [
            ({"offset": Variant("q", 0)}, 0),
            ({"offset": Variant("q", 22)}, 22),
            ({"offset": Variant("u", 512), "mtu": Variant("q", 185)}, 512),
            ({"offset": 7}, 7),
            ({"offset": "9"}, 9),
            ({}, 0),
            ({"mtu": Variant("q", 185)}, 0),
            ({"offset": Variant("i", -5)}, 0),
            ({"offset": -1}, 0),
            ({"offset": Variant("s", "abc")}, 0),
            ({"offset": None}, 0),
            ({"offset": [1]}, 0),
            ({"offset": float("inf")}, 0),
            ({"offset": float("nan")}, 0),
        ],
    )
    def test_read_offset(self, options: Dict[str, Any], expected: int) -> None:
        assert read_offset(options) == expected


class TestSliceForOffset:
    def test_offsets(self) -> None:
        data = b'{"ok":true,"ssid":"BoatNet"}'
        assert slice_for_offset(data, 0) == data
        assert slice_for_offset(data, 5) == data[5:]
        assert slice_for_offset(data, len(data)) == b""

    def test_past_the_end_is_empty(self) -> None:
        assert slice_for_offset(b"abc", 4) == b""
        assert slice_for_offset(b"abc", 10_000) == b""

    def test_negative_is_treated_as_zero(self) -> None:
        assert slice_for_offset(b"abc", -1) == b"abc"

    @pytest.mark.asyncio
    async def test_long_read_reassembles_payload(self, handler: CommandHandler, wifi: FakeWifi) -> None:
        wifi.status["ssid"] = "A-Rather-Long-Network-Name-32b!!"
        await handler.handle({"cmd": "set_hotspot", "enabled": True})
        payload = encode_status(await handler.build_status())
        mtu_payload = 22
        received = b""
        while True:
            chunk = slice_for_offset(payload, read_offset({"offset": Variant("q", len(received))}))[:mtu_payload]
            received += chunk
            if len(chunk) < mtu_payload:
                break
        assert received == payload
        assert len(payload) > mtu_payload
        json.loads(received)


def test_protocol_does_not_depend_on_dbus() -> None:
    assert protocol.__file__ is not None
    with open(protocol.__file__, encoding="utf-8") as source:
        assert "dbus" not in source.read()
