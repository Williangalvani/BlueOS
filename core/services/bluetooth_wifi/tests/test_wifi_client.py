# pylint: disable=redefined-outer-name
# pylint: disable=unused-argument
import json
import os
from typing import Any, AsyncIterator, Dict, List
from unittest import mock

import pytest
from bluetooth_wifi import wifi_client
from bluetooth_wifi.protocol import ChunkedWriteBuffer, CommandHandler
from bluetooth_wifi.wifi_client import DEFAULT_BASE_URL, WifiClient, summarize_scan
from tests.helpers import (
    HOTSPOT_PASSWORD,
    WIFI_PASSWORD,
    FakeSystem,
    LogCapture,
    MockHttpServer,
    assert_no_secrets,
    unused_port,
)

STATUS_RESPONSE = {
    "bssid": "aa:bb:cc:dd:ee:ff",
    "freq": "2437",
    "ssid": "BoatNet",
    "id": "0",
    "mode": "station",
    "key_mgmt": "WPA2-PSK",
    "wpa_state": "COMPLETED",
    "ip_address": "192.168.1.42",
    "address": "dc:a6:32:00:00:01",
    # Fields a future/buggy backend might leak; they must never be forwarded.
    "psk": WIFI_PASSWORD,
    "password": WIFI_PASSWORD,
}
HOTSPOT_RESPONSE = {"supported": True, "enabled": False, "password": HOTSPOT_PASSWORD}
SCAN_RESPONSE = [
    {"ssid": "MarinaGuest", "bssid": "aa:00:00:00:00:01", "flags": "[ESS]", "frequency": 2412, "signallevel": -71},
    {
        "ssid": "BoatNet",
        "bssid": "aa:00:00:00:00:02",
        "flags": "[WPA2-PSK-CCMP][ESS]",
        "frequency": 5180,
        "signallevel": -60,
    },
    {
        "ssid": "BoatNet",
        "bssid": "aa:00:00:00:00:03",
        "flags": "[WPA2-PSK-CCMP][ESS]",
        "frequency": 2437,
        "signallevel": -42,
    },
    {
        "ssid": None,
        "bssid": "aa:00:00:00:00:04",
        "flags": "[WPA2-PSK-CCMP][ESS]",
        "frequency": 2437,
        "signallevel": -30,
    },
]


@pytest.fixture
async def server() -> AsyncIterator[MockHttpServer]:
    manager = MockHttpServer()
    await manager.start()
    manager.set_route("GET", "/status", body=STATUS_RESPONSE)
    manager.set_route("GET", "/hotspot_extended_status", body=HOTSPOT_RESPONSE)
    manager.set_route("POST", "/connect")
    manager.set_route("POST", "/hotspot")
    manager.set_route("GET", "/scan", body=SCAN_RESPONSE)
    yield manager
    await manager.stop()


@pytest.fixture
async def client(server: MockHttpServer) -> AsyncIterator[WifiClient]:
    wifi = WifiClient(server.base_url, status_timeout=2, action_timeout=2, scan_timeout=2)
    yield wifi
    await wifi.close()


def scanned(ssid: Any, signallevel: Any, flags: str = "[WPA2-PSK-CCMP][ESS]", bssid: str = "aa:bb:cc:dd:ee:01") -> Any:
    return {"ssid": ssid, "bssid": bssid, "flags": flags, "frequency": 2437, "signallevel": signallevel}


class TestConfig:
    def test_default_base_url(self) -> None:
        with mock.patch.dict(os.environ, {}, clear=True):
            assert WifiClient().base_url == DEFAULT_BASE_URL
        assert DEFAULT_BASE_URL == "http://127.0.0.1:9000/v1.0"

    def test_env_base_url(self) -> None:
        with mock.patch.dict(os.environ, {"BLUEOS_WIFI_URL": "http://10.0.0.5:9000/v1.0/"}):
            assert WifiClient().base_url == "http://10.0.0.5:9000/v1.0"

    def test_explicit_base_url_wins(self) -> None:
        with mock.patch.dict(os.environ, {"BLUEOS_WIFI_URL": "http://10.0.0.5:9000/v1.0"}):
            assert WifiClient("http://h/x").base_url == "http://h/x"

    def test_default_timeouts(self) -> None:
        client = WifiClient("http://h/x")
        assert client.status_timeout == 5.0
        assert client.action_timeout == 15.0
        assert client.scan_timeout == 20.0


class TestStatus:
    @pytest.mark.asyncio
    async def test_status_aggregates_both_endpoints(self, server: MockHttpServer, client: WifiClient) -> None:
        assert await client.get_status() == {
            "ok": True,
            "state": "connected",
            "wpa_state": "COMPLETED",
            "ssid": "BoatNet",
            "ip_address": "192.168.1.42",
            "mode": "station",
            "hotspot_enabled": False,
            "hotspot_supported": True,
            "signal": None,
        }
        assert len(server.requests_for("GET", "/status")) == 1
        assert len(server.requests_for("GET", "/hotspot_extended_status")) == 1

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "extra, expected",
        [
            ({"signal": -55}, -55),
            ({"signallevel": "-61"}, -61),
            ({"signal": "-48", "signallevel": -70}, -48),
            ({"signal": "strong"}, None),
            ({"signal": True}, None),
            ({"signal": 1.5}, None),
        ],
    )
    async def test_signal_is_reported_when_available(
        self, server: MockHttpServer, client: WifiClient, extra: Dict[str, Any], expected: Any
    ) -> None:
        server.set_route("GET", "/status", body={**STATUS_RESPONSE, **extra})
        assert (await client.get_status())["signal"] == expected

    @pytest.mark.asyncio
    async def test_status_never_contains_passwords(self, client: WifiClient) -> None:
        status = await client.get_status()
        assert_no_secrets(json.dumps(status))
        assert "password" not in status
        assert "psk" not in status

    @pytest.mark.asyncio
    async def test_backend_state_field_is_preferred(self, server: MockHttpServer, client: WifiClient) -> None:
        server.set_route(
            "GET",
            "/status",
            body={"ssid": "X", "state": "connected", "wpa_state": "SCANNING"},
        )
        assert (await client.get_status())["state"] == "connected"

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "wpa_state, expected",
        [
            ("DISCONNECTED", "disconnected"),
            ("SCANNING", "scanning"),
            ("4WAY_HANDSHAKE", "connecting"),
            ("SOMETHING_NEW", "unknown"),
        ],
    )
    async def test_wpa_state_mapping(
        self, server: MockHttpServer, client: WifiClient, wpa_state: str, expected: str
    ) -> None:
        server.set_route("GET", "/status", body={"wpa_state": wpa_state})
        assert (await client.get_status())["state"] == expected

    @pytest.mark.asyncio
    async def test_disconnected_status_has_null_fields(self, server: MockHttpServer, client: WifiClient) -> None:
        server.set_route("GET", "/status", body={"wpa_state": "DISCONNECTED"})
        status = await client.get_status()
        assert status["ok"]
        assert status["ssid"] is None
        assert status["ip_address"] is None

    @pytest.mark.asyncio
    async def test_hotspot_endpoint_failure_keeps_wifi_status(self, server: MockHttpServer, client: WifiClient) -> None:
        server.set_route("GET", "/hotspot_extended_status", status=500, body={"detail": "boom"})
        status = await client.get_status()
        assert status["ok"]
        assert status["ssid"] == "BoatNet"
        assert status["hotspot_supported"] is None
        assert status["hotspot_enabled"] is None

    @pytest.mark.asyncio
    async def test_status_http_error(self, server: MockHttpServer, client: WifiClient) -> None:
        server.set_route("GET", "/status", status=500, body={"detail": "wpa_supplicant not running"})
        status = await client.get_status()
        assert not status["ok"]
        assert "HTTP 500" in status["error"]
        assert "wpa_supplicant not running" in status["error"]
        assert set(status) - {"error"} == set(wifi_client.STATUS_KEYS)

    @pytest.mark.asyncio
    async def test_status_unreachable(self) -> None:
        client = WifiClient(f"http://127.0.0.1:{unused_port()}/v1.0", status_timeout=2)
        status = await client.get_status()
        await client.close()
        assert not status["ok"]
        assert "unreachable" in status["error"]
        assert status["ssid"] is None

    @pytest.mark.asyncio
    async def test_status_timeout(self, server: MockHttpServer) -> None:
        server.set_route("GET", "/status", body=STATUS_RESPONSE, delay=1.0)
        client = WifiClient(server.base_url, status_timeout=0.2)
        status = await client.get_status()
        await client.close()
        assert not status["ok"]
        assert "timed out" in status["error"]

    @pytest.mark.asyncio
    async def test_non_json_status_body(self, server: MockHttpServer, client: WifiClient) -> None:
        server.set_route("GET", "/status", body=b"not json")
        status = await client.get_status()
        assert status["ok"]
        assert status["ssid"] is None


class TestActions:
    @pytest.mark.asyncio
    async def test_connect(self, server: MockHttpServer, client: WifiClient) -> None:
        result = await client.connect("BoatNet", WIFI_PASSWORD)
        assert result["ok"]
        (req,) = server.requests_for("POST", "/connect")
        assert req["query"] == {"hidden": ["false"]}
        assert json.loads(req["body"]) == {"ssid": "BoatNet", "password": WIFI_PASSWORD}
        assert req["content_type"] == "application/json"
        assert_no_secrets(json.dumps(result))

    @pytest.mark.asyncio
    async def test_connect_hidden(self, server: MockHttpServer, client: WifiClient) -> None:
        assert (await client.connect("HiddenNet", WIFI_PASSWORD, hidden=True))["ok"]
        (req,) = server.requests_for("POST", "/connect")
        assert req["query"] == {"hidden": ["true"]}
        assert json.loads(req["body"]) == {
            "ssid": "HiddenNet",
            "password": WIFI_PASSWORD,
        }

    @pytest.mark.asyncio
    async def test_connect_open_network(self, server: MockHttpServer, client: WifiClient) -> None:
        assert (await client.connect("OpenNet", ""))["ok"]
        (req,) = server.requests_for("POST", "/connect")
        assert json.loads(req["body"]) == {"ssid": "OpenNet", "password": ""}

    @pytest.mark.asyncio
    async def test_connect_http_error_redacts_echoed_password(
        self, server: MockHttpServer, client: WifiClient, logs: LogCapture
    ) -> None:
        server.set_route(
            "POST",
            "/connect",
            status=500,
            body={"detail": f"Could not connect with key {WIFI_PASSWORD}"},
        )
        result = await client.connect("BoatNet", WIFI_PASSWORD)
        assert not result["ok"]
        assert "HTTP 500" in result["message"]
        assert_no_secrets(result["message"])
        assert_no_secrets(logs.text)

    @pytest.mark.asyncio
    async def test_connect_validation_error_body_not_echoed(
        self, server: MockHttpServer, client: WifiClient, logs: LogCapture
    ) -> None:
        # FastAPI 422 responses echo the request body (including the password).
        body = {
            "detail": [
                {
                    "loc": ["body", "password"],
                    "input": {"ssid": "BoatNet", "password": WIFI_PASSWORD},
                }
            ]
        }
        server.set_route("POST", "/connect", status=422, body=body)
        result = await client.connect("BoatNet", WIFI_PASSWORD)
        assert not result["ok"]
        assert "HTTP 422" in result["message"]
        assert_no_secrets(result["message"])
        assert_no_secrets(logs.text)

    @pytest.mark.asyncio
    async def test_connect_timeout(self, server: MockHttpServer) -> None:
        server.set_route("POST", "/connect", delay=1.0)
        client = WifiClient(server.base_url, action_timeout=0.2)
        result = await client.connect("BoatNet", WIFI_PASSWORD)
        await client.close()
        assert not result["ok"]
        assert "timed out" in result["message"]
        assert "check status" in result["message"]

    @pytest.mark.asyncio
    async def test_connect_unreachable(self) -> None:
        client = WifiClient(f"http://127.0.0.1:{unused_port()}/v1.0")
        result = await client.connect("BoatNet", WIFI_PASSWORD)
        await client.close()
        assert not result["ok"]
        assert "unreachable" in result["message"]
        assert_no_secrets(result["message"])

    @pytest.mark.asyncio
    async def test_hotspot_enable(self, server: MockHttpServer, client: WifiClient) -> None:
        assert (await client.set_hotspot(True))["ok"]
        (req,) = server.requests_for("POST", "/hotspot")
        assert req["query"] == {"enable": ["true"]}
        assert req["body"] == b""

    @pytest.mark.asyncio
    async def test_hotspot_disable(self, server: MockHttpServer, client: WifiClient) -> None:
        assert (await client.set_hotspot(False))["ok"]
        (req,) = server.requests_for("POST", "/hotspot")
        assert req["query"] == {"enable": ["false"]}

    @pytest.mark.asyncio
    async def test_hotspot_error(self, server: MockHttpServer, client: WifiClient) -> None:
        server.set_route("POST", "/hotspot", status=500, body={"detail": "hotspot not supported"})
        result = await client.set_hotspot(True)
        assert not result["ok"]
        assert "hotspot not supported" in result["message"]

    @pytest.mark.asyncio
    async def test_long_error_detail_is_truncated(self, server: MockHttpServer, client: WifiClient) -> None:
        server.set_route("POST", "/hotspot", status=500, body={"detail": "x" * 1000})
        assert len((await client.set_hotspot(True))["message"]) < 250

    @pytest.mark.asyncio
    async def test_session_is_reused(self, server: MockHttpServer, client: WifiClient) -> None:
        await client.get_status()
        session = client._session
        await client.set_hotspot(True)
        assert client._session is session


class TestScan:
    @pytest.mark.asyncio
    async def test_scan(self, server: MockHttpServer, client: WifiClient) -> None:
        assert await client.scan() == {
            "ok": True,
            "message": "found 2 networks",
            "networks": [
                {"ssid": "BoatNet", "signal": -42, "secured": True},
                {"ssid": "MarinaGuest", "signal": -71, "secured": False},
            ],
        }
        (req,) = server.requests_for("GET", "/scan")
        assert req["body"] == b""

    @pytest.mark.asyncio
    async def test_scan_busy(self, server: MockHttpServer, client: WifiClient) -> None:
        server.set_route("GET", "/scan", status=425, body={"detail": "Busy"})
        assert await client.scan() == {"ok": False, "message": "scan busy, retry", "networks": []}

    @pytest.mark.asyncio
    async def test_scan_http_error(self, server: MockHttpServer, client: WifiClient) -> None:
        server.set_route("GET", "/scan", status=500, body={"detail": "wpa_supplicant not running"})
        result = await client.scan()
        assert not result["ok"]
        assert result["message"] == "scan failed: HTTP 500 from /scan: wpa_supplicant not running"

    @pytest.mark.asyncio
    async def test_scan_unexpected_body(self, server: MockHttpServer, client: WifiClient) -> None:
        server.set_route("GET", "/scan", body={"networks": []})
        assert await client.scan() == {"ok": False, "message": "scan failed: unexpected response", "networks": []}

    @pytest.mark.asyncio
    async def test_scan_uses_its_own_longer_timeout(self, server: MockHttpServer) -> None:
        server.set_route("GET", "/scan", body=SCAN_RESPONSE, delay=0.5)
        client = WifiClient(server.base_url, status_timeout=0.1, action_timeout=0.1, scan_timeout=2)
        assert (await client.scan())["ok"]
        await client.close()

    @pytest.mark.asyncio
    async def test_scan_timeout(self, server: MockHttpServer) -> None:
        server.set_route("GET", "/scan", body=SCAN_RESPONSE, delay=1.0)
        client = WifiClient(server.base_url, scan_timeout=0.2)
        result = await client.scan()
        await client.close()
        assert not result["ok"]
        assert "timed out" in result["message"]

    @pytest.mark.asyncio
    async def test_scan_unreachable(self) -> None:
        client = WifiClient(f"http://127.0.0.1:{unused_port()}/v1.0")
        result = await client.scan()
        await client.close()
        assert not result["ok"]
        assert "unreachable" in result["message"]


class TestSummarizeScan:
    def test_skips_hidden_and_invalid_entries(self) -> None:
        entries = [
            scanned(None, -30),
            scanned("", -31),
            scanned(5, -32),
            scanned("NoSignal", None),
            scanned("BadSignal", "loud"),
            scanned("BoolSignal", True),
            "not a dict",
            scanned("Good", -50),
        ]
        assert summarize_scan(entries) == [{"ssid": "Good", "signal": -50, "secured": True}]

    @pytest.mark.parametrize("entries", [None, {}, "x", 5])
    def test_non_list_is_empty(self, entries: Any) -> None:
        assert summarize_scan(entries) == []

    def test_deduplicates_keeping_the_strongest(self) -> None:
        entries = [
            scanned("Boat", -80, flags="[ESS]", bssid="01"),
            scanned("Boat", -45, bssid="02"),
            scanned("Boat", -60, flags="[ESS]", bssid="03"),
        ]
        assert summarize_scan(entries) == [{"ssid": "Boat", "signal": -45, "secured": True}]

    def test_sorted_strongest_first_and_capped(self) -> None:
        entries = [scanned(f"net{level}", -level) for level in range(90, 30, -2)]
        networks = summarize_scan(entries)
        assert len(networks) == wifi_client.MAX_SCAN_NETWORKS == 15
        assert [network["signal"] for network in networks] == list(range(-32, -62, -2))
        assert networks[0]["ssid"] == "net32"

    @pytest.mark.parametrize(
        "flags, secured",
        [
            ("[WPA2-PSK-CCMP][ESS]", True),
            ("[WPA-PSK-TKIP][WPA2-PSK-CCMP][WPS][ESS]", True),
            ("[WEP][ESS]", True),
            ("[RSN-SAE-CCMP][ESS]", True),
            ("[WPA2-EAP-CCMP][ESS]", True),
            ("[ESS]", False),
            ("[IBSS]", False),
            ("[WPS][ESS]", False),
            ("", False),
        ],
    )
    def test_secured_flag(self, flags: str, secured: bool) -> None:
        assert summarize_scan([scanned("Net", -50, flags=flags)])[0]["secured"] is secured

    def test_missing_flags_is_open(self) -> None:
        entry = {"ssid": "Net", "bssid": "01", "frequency": 2412, "signallevel": -50}
        assert summarize_scan([entry]) == [{"ssid": "Net", "signal": -50, "secured": False}]

    def test_payload_is_bounded(self) -> None:
        entries = [scanned(f"{'x' * 28}{index:04d}", -40 - index) for index in range(60)]
        networks = summarize_scan(entries)
        payload = json.dumps({"ok": True, "networks": networks, "ts": 1766000000}, separators=(",", ":"))
        assert len(networks) == 15
        assert len(payload) < 1200


@pytest.mark.asyncio
async def test_end_to_end_chunks_to_mock_server(server: MockHttpServer, client: WifiClient) -> None:
    handler = CommandHandler(client, FakeSystem())
    msg = json.dumps(
        {
            "cmd": "connect",
            "ssid": "BoatNet",
            "password": WIFI_PASSWORD,
            "hidden": True,
            "token": "ignored",
        }
    ).encode()
    buf = ChunkedWriteBuffer()
    messages: List[bytes] = []
    for chunk in [msg[i : i + 20] for i in range(0, len(msg), 20)] + [b"\n"]:
        messages += buf.feed(chunk)
    assert len(messages) == 1
    assert (await handler.handle_raw(messages[0]))["ok"]
    (req,) = server.requests_for("POST", "/connect")
    assert req["query"] == {"hidden": ["true"]}
    body = json.loads(req["body"])
    assert body == {"ssid": "BoatNet", "password": WIFI_PASSWORD}
    assert "token" not in body


@pytest.mark.asyncio
async def test_end_to_end_scan_to_mock_server(server: MockHttpServer, client: WifiClient) -> None:
    handler = CommandHandler(client, FakeSystem(), clock=lambda: 1766000000)
    assert (await handler.handle_raw(b'{"cmd":"scan_wifi"}'))["ok"]
    assert json.loads(handler.scan_payload()) == {
        "ok": True,
        "networks": [
            {"ssid": "BoatNet", "signal": -42, "secured": True},
            {"ssid": "MarinaGuest", "signal": -71, "secured": False},
        ],
        "ts": 1766000000,
    }
    status = await handler.build_status()
    assert status["wifi"]["ssid"] == "BoatNet"
    assert_no_secrets(json.dumps(status))
