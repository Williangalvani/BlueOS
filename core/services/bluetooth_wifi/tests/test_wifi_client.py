# pylint: disable=redefined-outer-name
# pylint: disable=unused-argument
import asyncio
import json
import os
import socket
from typing import Any, AsyncIterator, Dict, List, Tuple
from unittest import mock

import pytest
from aiohttp import web
from bluetooth_wifi import wifi_client
from bluetooth_wifi.protocol import ChunkedWriteBuffer, CommandHandler
from bluetooth_wifi.wifi_client import DEFAULT_BASE_URL, WifiClient
from tests.helpers import (
    HOTSPOT_PASSWORD,
    SECRET,
    WIFI_PASSWORD,
    LogCapture,
    assert_no_secrets,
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


class MockWifiManager:
    """Minimal stand-in for the BlueOS Wi-Fi Manager on 127.0.0.1:<random>."""

    def __init__(self) -> None:
        self.requests: List[Dict[str, Any]] = []
        self.routes: Dict[Tuple[str, str], Tuple[int, Any, float]] = {}
        self._runner: web.AppRunner

    async def _handle(self, request: web.Request) -> web.Response:
        self.requests.append(
            {
                "method": request.method,
                "path": request.path,
                "query": {key: request.query.getall(key) for key in request.query},
                "body": await request.read(),
                "content_type": request.headers.get("Content-Type"),
            }
        )
        status, body, delay = self.routes.get((request.method, request.path), (404, {"detail": "Not Found"}, 0))
        if delay:
            await asyncio.sleep(delay)
        payload = body if isinstance(body, bytes) else json.dumps(body).encode()
        return web.Response(status=status, body=payload, content_type="application/json")

    async def start(self) -> None:
        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", self._handle)
        self._runner = web.AppRunner(app, shutdown_timeout=0.1)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        self.port = self._runner.addresses[0][1]

    async def stop(self) -> None:
        await self._runner.cleanup()

    @property
    def base_url(self) -> str:
        return f"http://127.0.0.1:{self.port}/v1.0"

    def set_route(  # pylint: disable=too-many-arguments
        self,
        method: str,
        path: str,
        status: int = 200,
        body: Any = None,
        delay: float = 0,
    ) -> None:
        self.routes[(method, "/v1.0" + path)] = (
            status,
            {} if body is None else body,
            delay,
        )

    def requests_for(self, method: str, path: str) -> List[Dict[str, Any]]:
        return [r for r in self.requests if r["method"] == method and r["path"] == "/v1.0" + path]


def unused_port() -> int:
    with socket.socket(socket.AF_INET, socket.SOCK_STREAM) as sock:
        sock.bind(("127.0.0.1", 0))
        port: int = sock.getsockname()[1]
        return port


@pytest.fixture
async def server() -> AsyncIterator[MockWifiManager]:
    manager = MockWifiManager()
    await manager.start()
    manager.set_route("GET", "/status", body=STATUS_RESPONSE)
    manager.set_route("GET", "/hotspot_extended_status", body=HOTSPOT_RESPONSE)
    manager.set_route("POST", "/connect")
    manager.set_route("POST", "/hotspot")
    yield manager
    await manager.stop()


@pytest.fixture
async def client(server: MockWifiManager) -> AsyncIterator[WifiClient]:
    wifi = WifiClient(server.base_url, status_timeout=2, action_timeout=2)
    yield wifi
    await wifi.close()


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


class TestStatus:
    @pytest.mark.asyncio
    async def test_status_aggregates_both_endpoints(self, server: MockWifiManager, client: WifiClient) -> None:
        assert await client.get_status() == {
            "ok": True,
            "ssid": "BoatNet",
            "wpa_state": "COMPLETED",
            "state": "connected",
            "ip_address": "192.168.1.42",
            "mode": "station",
            "hotspot_supported": True,
            "hotspot_enabled": False,
        }
        assert len(server.requests_for("GET", "/status")) == 1
        assert len(server.requests_for("GET", "/hotspot_extended_status")) == 1

    @pytest.mark.asyncio
    async def test_status_never_contains_passwords(self, client: WifiClient) -> None:
        status = await client.get_status()
        assert_no_secrets(json.dumps(status))
        assert "password" not in status
        assert "psk" not in status

    @pytest.mark.asyncio
    async def test_backend_state_field_is_preferred(self, server: MockWifiManager, client: WifiClient) -> None:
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
        self, server: MockWifiManager, client: WifiClient, wpa_state: str, expected: str
    ) -> None:
        server.set_route("GET", "/status", body={"wpa_state": wpa_state})
        assert (await client.get_status())["state"] == expected

    @pytest.mark.asyncio
    async def test_disconnected_status_has_null_fields(self, server: MockWifiManager, client: WifiClient) -> None:
        server.set_route("GET", "/status", body={"wpa_state": "DISCONNECTED"})
        status = await client.get_status()
        assert status["ok"]
        assert status["ssid"] is None
        assert status["ip_address"] is None

    @pytest.mark.asyncio
    async def test_hotspot_endpoint_failure_keeps_wifi_status(
        self, server: MockWifiManager, client: WifiClient
    ) -> None:
        server.set_route("GET", "/hotspot_extended_status", status=500, body={"detail": "boom"})
        status = await client.get_status()
        assert status["ok"]
        assert status["ssid"] == "BoatNet"
        assert status["hotspot_supported"] is None
        assert status["hotspot_enabled"] is None

    @pytest.mark.asyncio
    async def test_status_http_error(self, server: MockWifiManager, client: WifiClient) -> None:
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
    async def test_status_timeout(self, server: MockWifiManager) -> None:
        server.set_route("GET", "/status", body=STATUS_RESPONSE, delay=1.0)
        client = WifiClient(server.base_url, status_timeout=0.2)
        status = await client.get_status()
        await client.close()
        assert not status["ok"]
        assert "timed out" in status["error"]

    @pytest.mark.asyncio
    async def test_non_json_status_body(self, server: MockWifiManager, client: WifiClient) -> None:
        server.set_route("GET", "/status", body=b"not json")
        status = await client.get_status()
        assert status["ok"]
        assert status["ssid"] is None


class TestActions:
    @pytest.mark.asyncio
    async def test_connect(self, server: MockWifiManager, client: WifiClient) -> None:
        result = await client.connect("BoatNet", WIFI_PASSWORD)
        assert result["ok"]
        (req,) = server.requests_for("POST", "/connect")
        assert req["query"] == {"hidden": ["false"]}
        assert json.loads(req["body"]) == {"ssid": "BoatNet", "password": WIFI_PASSWORD}
        assert req["content_type"] == "application/json"
        assert_no_secrets(json.dumps(result))

    @pytest.mark.asyncio
    async def test_connect_hidden(self, server: MockWifiManager, client: WifiClient) -> None:
        assert (await client.connect("HiddenNet", WIFI_PASSWORD, hidden=True))["ok"]
        (req,) = server.requests_for("POST", "/connect")
        assert req["query"] == {"hidden": ["true"]}
        assert json.loads(req["body"]) == {
            "ssid": "HiddenNet",
            "password": WIFI_PASSWORD,
        }

    @pytest.mark.asyncio
    async def test_connect_open_network(self, server: MockWifiManager, client: WifiClient) -> None:
        assert (await client.connect("OpenNet", ""))["ok"]
        (req,) = server.requests_for("POST", "/connect")
        assert json.loads(req["body"]) == {"ssid": "OpenNet", "password": ""}

    @pytest.mark.asyncio
    async def test_connect_http_error_redacts_echoed_password(
        self, server: MockWifiManager, client: WifiClient, logs: LogCapture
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
        self, server: MockWifiManager, client: WifiClient, logs: LogCapture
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
    async def test_connect_timeout(self, server: MockWifiManager) -> None:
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
    async def test_hotspot_enable(self, server: MockWifiManager, client: WifiClient) -> None:
        assert (await client.set_hotspot(True))["ok"]
        (req,) = server.requests_for("POST", "/hotspot")
        assert req["query"] == {"enable": ["true"]}
        assert req["body"] == b""

    @pytest.mark.asyncio
    async def test_hotspot_disable(self, server: MockWifiManager, client: WifiClient) -> None:
        assert (await client.set_hotspot(False))["ok"]
        (req,) = server.requests_for("POST", "/hotspot")
        assert req["query"] == {"enable": ["false"]}

    @pytest.mark.asyncio
    async def test_hotspot_error(self, server: MockWifiManager, client: WifiClient) -> None:
        server.set_route("POST", "/hotspot", status=500, body={"detail": "hotspot not supported"})
        result = await client.set_hotspot(True)
        assert not result["ok"]
        assert "hotspot not supported" in result["message"]

    @pytest.mark.asyncio
    async def test_long_error_detail_is_truncated(self, server: MockWifiManager, client: WifiClient) -> None:
        server.set_route("POST", "/hotspot", status=500, body={"detail": "x" * 1000})
        assert len((await client.set_hotspot(True))["message"]) < 250

    @pytest.mark.asyncio
    async def test_session_is_reused(self, server: MockWifiManager, client: WifiClient) -> None:
        await client.get_status()
        session = client._session
        await client.set_hotspot(True)
        assert client._session is session


@pytest.mark.asyncio
async def test_end_to_end_chunks_to_mock_server(server: MockWifiManager, client: WifiClient) -> None:
    handler = CommandHandler(client, SECRET)
    msg = json.dumps(
        {
            "cmd": "connect",
            "ssid": "BoatNet",
            "password": WIFI_PASSWORD,
            "hidden": True,
            "token": SECRET,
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
