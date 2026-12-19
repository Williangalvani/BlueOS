import asyncio
import contextlib
import copy
import json
import socket
from typing import Any, Callable, Dict, List, Optional, Tuple

from aiohttp import web
from bluetooth_wifi.bluez import PatchedMessageBus
from dbus_next.constants import MessageType
from dbus_next.message import Message

WIFI_PASSWORD = "Sup3rS3cretWifiPass"
HOTSPOT_PASSWORD = "HotspotPassw0rd!"
ALL_SECRETS = (WIFI_PASSWORD, HOTSPOT_PASSWORD)

SCAN_NETWORKS = [
    {"ssid": "BoatNet", "signal": -42, "secured": True},
    {"ssid": "MarinaGuest", "signal": -71, "secured": False},
]
SYSTEM_STATUS: Dict[str, Any] = {
    "hostname": "blueos",
    "blueos_version": "1.4.0",
    "uptime_s": 1234,
    "ethernet": {"present": True, "up": True, "carrier": True, "speed_mbps": 1000, "ips": ["192.168.2.2"]},
    "zerotier": ["10.147.17.5"],
    "autopilot": {
        "reachable": True,
        "connected": True,
        "board": "Navigator",
        "platform": "navigator",
        "firmware": "4.5.2",
    },
}

BLUEZ_SENDER = ":1.7"
SERVICE_UNIQUE_NAME = ":1.42"


class LogCapture:
    def __init__(self) -> None:
        self.records: List[str] = []

    @property
    def text(self) -> str:
        return "\n".join(self.records)


def assert_no_secrets(text: str, *extra: str) -> None:
    for secret in ALL_SECRETS + extra:
        assert secret not in text


class FakeWifi:
    def __init__(self, connect_ok: bool = True, hotspot_ok: bool = True) -> None:
        self.calls: List[Tuple[Any, ...]] = []
        self.connect_ok = connect_ok
        self.hotspot_ok = hotspot_ok
        self.status: Dict[str, Any] = {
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
        self.scan_outcome: Dict[str, Any] = {
            "ok": True,
            "message": f"found {len(SCAN_NETWORKS)} networks",
            "networks": [dict(network) for network in SCAN_NETWORKS],
        }

    async def get_status(self) -> Dict[str, Any]:
        self.calls.append(("status",))
        return dict(self.status)

    async def connect(self, ssid: str, password: str, hidden: bool = False) -> Dict[str, Any]:
        self.calls.append(("connect", ssid, password, hidden))
        return {
            "ok": self.connect_ok,
            "message": "accepted" if self.connect_ok else "failed",
        }

    async def set_hotspot(self, enable: bool) -> Dict[str, Any]:
        self.calls.append(("hotspot", enable))
        return {
            "ok": self.hotspot_ok,
            "message": "accepted" if self.hotspot_ok else "failed",
        }

    async def scan(self) -> Dict[str, Any]:
        self.calls.append(("scan",))
        return copy.deepcopy(self.scan_outcome)


class FakeSystem:
    def __init__(self) -> None:
        self.calls = 0
        self.status: Dict[str, Any] = copy.deepcopy(SYSTEM_STATUS)

    async def collect(self) -> Dict[str, Any]:
        self.calls += 1
        return copy.deepcopy(self.status)


class MockHttpServer:
    """Minimal stand-in for local BlueOS HTTP services on 127.0.0.1:<random>, below /v1.0."""

    def __init__(self) -> None:
        self.requests: List[Dict[str, Any]] = []
        self.routes: Dict[Tuple[str, str], Tuple[int, Any, float]] = {}
        self._runner: web.AppRunner
        self._stopping: asyncio.Event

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
            # Woken by stop(), so no handler is still sleeping when the test's event loop closes.
            with contextlib.suppress(asyncio.TimeoutError):
                await asyncio.wait_for(self._stopping.wait(), delay)
        payload = body if isinstance(body, bytes) else json.dumps(body).encode()
        return web.Response(status=status, body=payload, content_type="application/json")

    async def start(self) -> None:
        self._stopping = asyncio.Event()
        app = web.Application()
        app.router.add_route("*", "/{tail:.*}", self._handle)
        self._runner = web.AppRunner(app, shutdown_timeout=0.1)
        await self._runner.setup()
        site = web.TCPSite(self._runner, "127.0.0.1", 0)
        await site.start()
        self.port = self._runner.addresses[0][1]

    async def stop(self) -> None:
        self._stopping.set()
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


class FakeBus(PatchedMessageBus):
    """A dbus-next bus with no daemon behind it.

    Incoming method calls go through dbus-next's real dispatch (signature matching, async handlers,
    error replies, built-in ObjectManager/Properties), and every outgoing message is marshalled,
    which fails if its body does not match its D-Bus signature.
    """

    def __init__(self) -> None:
        super().__init__(bus_address="unix:path=/nonexistent/bluetooth_wifi_test")
        self.unique_name = SERVICE_UNIQUE_NAME  # type: ignore[assignment]
        self.sent: List[Message] = []

    def _setup_socket(self) -> None:
        self._sock, self._peer = socket.socketpair()
        self._stream = self._sock.makefile("rwb")
        self._fd = self._sock.fileno()

    def close(self) -> None:
        self._stream.close()
        self._sock.close()
        self._peer.close()

    def disconnect(self) -> None:
        self._user_disconnect = True
        self._finalize(None)  # type: ignore[no-untyped-call]

    def send(self, msg: Message) -> None:
        if not msg.serial:
            msg.serial = self.next_serial()
        msg._marshall(negotiate_unix_fd=False)  # type: ignore[no-untyped-call]
        self.sent.append(msg)

    def signals(self, member: str) -> List[Message]:
        return [msg for msg in self.sent if msg.message_type == MessageType.SIGNAL and msg.member == member]

    async def invoke(  # pylint: disable=too-many-arguments
        self,
        path: str,
        interface: str,
        member: str,
        signature: str = "",
        body: Optional[List[Any]] = None,
    ) -> Message:
        """Deliver a method call as if BlueZ sent it and wait for the reply."""
        msg = Message(
            destination=SERVICE_UNIQUE_NAME,
            sender=BLUEZ_SENDER,
            path=path,
            interface=interface,
            member=member,
            signature=signature,
            body=body or [],
            serial=self.next_serial(),
        )
        self._process_message(msg)  # type: ignore[no-untyped-call]
        for _ in range(500):
            for reply in self.sent:
                if reply.reply_serial == msg.serial:
                    return reply
            await asyncio.sleep(0.01)
        raise AssertionError(f"no reply to {interface}.{member}")


async def wait_until(condition: Callable[[], bool], timeout: float = 5.0) -> None:
    for _ in range(int(timeout / 0.01)):
        if condition():
            return
        await asyncio.sleep(0.01)
    raise AssertionError("condition not met in time")
