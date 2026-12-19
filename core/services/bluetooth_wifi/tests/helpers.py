import asyncio
import socket
from typing import Any, Callable, Dict, List, Optional, Tuple

from bluetooth_wifi.bluez import PatchedMessageBus
from dbus_next.constants import MessageType
from dbus_next.message import Message

WIFI_PASSWORD = "Sup3rS3cretWifiPass"
HOTSPOT_PASSWORD = "HotspotPassw0rd!"
SECRET = "Tok3nAbCdEfGh123"
ALL_SECRETS = (WIFI_PASSWORD, HOTSPOT_PASSWORD, SECRET)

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
            "ssid": "BoatNet",
            "wpa_state": "COMPLETED",
            "state": "connected",
            "ip_address": "192.168.1.42",
            "mode": "station",
            "hotspot_supported": True,
            "hotspot_enabled": False,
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
