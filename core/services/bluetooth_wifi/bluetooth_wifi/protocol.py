import asyncio
import hmac
import json
import time
from typing import Any, Callable, Dict, List, Optional, Protocol

from loguru import logger

SERVICE_UUID = "7b4e0001-3c91-4d8a-9b2f-6a1e5c8d0000"
STATUS_CHAR_UUID = "7b4e0002-3c91-4d8a-9b2f-6a1e5c8d0000"
COMMAND_CHAR_UUID = "7b4e0003-3c91-4d8a-9b2f-6a1e5c8d0000"

MAX_WRITE_BUFFER = 4096
DEFAULT_STALE_TIMEOUT_S = 10.0

MUTATING_COMMANDS = ("connect", "hotspot")
STATUS_PAYLOAD_KEYS = (
    "ok",
    "ssid",
    "wpa_state",
    "state",
    "ip_address",
    "mode",
    "hotspot_supported",
    "hotspot_enabled",
    "error",
)
MAX_SSID_BYTES = 32
MAX_CMD_NAME_CHARS = 32


class WifiBackend(Protocol):
    async def get_status(self) -> Dict[str, Any]:
        ...

    async def connect(self, ssid: str, password: str, hidden: bool = False) -> Dict[str, Any]:
        ...

    async def set_hotspot(self, enable: bool) -> Dict[str, Any]:
        ...


class WriteBufferOverflow(ValueError):
    """A partial command grew past the maximum buffer size."""


class InvalidWriteOffset(ValueError):
    """An ATT offset write did not line up with the buffered data."""


class ChunkedWriteBuffer:
    """Reassembles command writes into complete JSON messages.

    A message is complete when either a newline is received (multi-chunk
    framing) or the buffered bytes form a complete JSON object (single-packet
    writes). ATT long writes deliver chunks with an ``offset`` relative to the
    start of that write; offset 0 starts a new segment appended to whatever is
    already buffered, so newline framing and long writes can be mixed.
    """

    def __init__(
        self,
        max_size: int = MAX_WRITE_BUFFER,
        stale_timeout: Optional[float] = DEFAULT_STALE_TIMEOUT_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.max_size = max_size
        self.stale_timeout = stale_timeout
        self._clock = clock
        self._buf = bytearray()
        self._segment_start = 0
        self._last_write: Optional[float] = None

    def __len__(self) -> int:
        return len(self._buf)

    def reset(self) -> None:
        self._buf.clear()
        self._segment_start = 0

    def feed(self, data: bytes, offset: int = 0) -> List[bytes]:
        """Add a chunk; return any complete messages (without framing)."""
        now = self._clock()
        if (
            self._buf
            and self.stale_timeout
            and self._last_write is not None
            and now - self._last_write > self.stale_timeout
        ):
            logger.debug(f"Discarding stale partial write ({len(self._buf)} bytes)")
            self.reset()
        self._last_write = now

        if offset < 0:
            self.reset()
            raise InvalidWriteOffset(f"negative write offset {offset}")
        if offset == 0:
            self._segment_start = len(self._buf)
            position = self._segment_start
        else:
            position = self._segment_start + offset
            if position > len(self._buf):
                expected = len(self._buf) - self._segment_start
                self.reset()
                raise InvalidWriteOffset(f"write offset {offset} leaves a gap (expected <= {expected})")

        del self._buf[position:]
        self._buf += bytes(data)

        if len(self._buf) > self.max_size:
            size = len(self._buf)
            self.reset()
            raise WriteBufferOverflow(f"command exceeds {self.max_size} bytes ({size} buffered)")

        return self._extract()

    def _extract(self) -> List[bytes]:
        messages: List[bytes] = []
        consumed = 0
        while True:
            newline = self._buf.find(b"\n")
            if newline < 0:
                break
            line = bytes(self._buf[:newline]).strip()
            del self._buf[: newline + 1]
            consumed += newline + 1
            if line:
                messages.append(line)

        remainder = bytes(self._buf).strip()
        if remainder.endswith(b"}") and _is_json_object(remainder):
            messages.append(remainder)
            self._buf.clear()
        elif not remainder:
            self._buf.clear()

        if self._buf:
            self._segment_start = max(0, self._segment_start - consumed)
        else:
            self._segment_start = 0
        return messages


def _is_json_object(data: bytes) -> bool:
    try:
        return isinstance(json.loads(data.decode("utf-8")), dict)
    except (UnicodeDecodeError, ValueError):
        return False


def slice_for_offset(data: bytes, offset: int) -> bytes:
    """Return the part of ``data`` a Read Blob request at ``offset`` expects."""
    if offset < 0 or offset > len(data):
        raise ValueError(f"read offset {offset} out of range (value is {len(data)} bytes)")
    return bytes(data[offset:])


class CommandHandler:
    """Validates, authenticates and executes JSON commands."""

    def __init__(self, wifi: WifiBackend, secret: str) -> None:
        if not secret:
            raise ValueError("a shared secret is required")
        self._wifi = wifi
        self._secret = secret
        self._busy = asyncio.Lock()
        self._last_cmd: Optional[Dict[str, Any]] = None

    @property
    def last_cmd(self) -> Optional[Dict[str, Any]]:
        return dict(self._last_cmd) if self._last_cmd else None

    def record_result(self, cmd: Optional[str], ok: bool, message: str) -> Dict[str, Any]:
        self._last_cmd = {"cmd": cmd, "ok": bool(ok), "message": message}
        return dict(self._last_cmd)

    async def handle_raw(self, data: bytes) -> Dict[str, Any]:
        """Decode one complete message and execute it."""
        try:
            command = json.loads(bytes(data).decode("utf-8"))
        except UnicodeDecodeError:
            return self._reject(None, "command is not valid UTF-8")
        except ValueError:
            return self._reject(None, "command is not valid JSON")
        return await self.handle(command)

    async def handle(self, command: Any) -> Dict[str, Any]:
        if not isinstance(command, dict):
            return self._reject(None, "command must be a JSON object")
        cmd = command.get("cmd")
        if not isinstance(cmd, str) or not cmd:
            return self._reject(None, "missing or invalid 'cmd'")
        cmd = cmd[:MAX_CMD_NAME_CHARS]

        if cmd == "status":
            # Read-only: deliberately keeps last_cmd so the outcome of the
            # previous connect/hotspot command stays visible.
            logger.info("Status refresh requested")
            return {"cmd": "status", "ok": True, "message": "status refreshed"}

        rejection = self._check_mutating_command(cmd, command)
        if rejection:
            return self._reject(cmd, rejection)
        if self._busy.locked():
            return self._reject(cmd, "another command is in progress")
        async with self._busy:
            try:
                if cmd == "connect":
                    ssid = command["ssid"]
                    hidden = command.get("hidden", False)
                    logger.info(f"Executing connect to {ssid!r} (hidden={hidden})")
                    outcome = await self._wifi.connect(ssid, command.get("password", ""), hidden=hidden)
                else:
                    enable = command["enable"]
                    logger.info(f"Executing hotspot enable={enable}")
                    outcome = await self._wifi.set_hotspot(enable)
            except Exception as error:
                logger.error(f"{cmd} command crashed: {error.__class__.__name__}")
                outcome = {
                    "ok": False,
                    "message": f"internal error ({error.__class__.__name__})",
                }

        ok = bool(outcome.get("ok"))
        message = str(outcome.get("message", ""))
        logger.info(f"{cmd} command finished: ok={ok} message={message}")
        return self.record_result(cmd, ok, message)

    def _check_mutating_command(self, cmd: str, command: Dict[str, Any]) -> Optional[str]:
        if cmd not in MUTATING_COMMANDS:
            return f"unknown command {cmd!r}"
        # Authentication comes first so unauthenticated clients learn nothing from validation errors.
        return self._check_token(command) or (
            _validate_connect(command) if cmd == "connect" else _validate_hotspot(command)
        )

    def _check_token(self, command: Dict[str, Any]) -> Optional[str]:
        token = command.get("token")
        if token is None or token == "":
            return "authentication required: missing token"
        if not isinstance(token, str) or not hmac.compare_digest(token.encode("utf-8"), self._secret.encode("utf-8")):
            return "authentication failed: invalid token"
        return None

    def _reject(self, cmd: Optional[str], message: str) -> Dict[str, Any]:
        logger.warning(f"Rejected {cmd or 'unparseable'} command: {message}")
        return self.record_result(cmd, False, message)

    def encode_status_payload(self, status: Dict[str, Any]) -> bytes:
        """Return compact UTF-8 JSON for the status characteristic."""
        payload = {key: status[key] for key in STATUS_PAYLOAD_KEYS if key in status}
        payload["last_cmd"] = self.last_cmd
        return json.dumps(payload, separators=(",", ":"), ensure_ascii=False).encode("utf-8")

    async def build_status_payload(self) -> bytes:
        return self.encode_status_payload(await self._wifi.get_status())


def _validate_connect(command: Dict[str, Any]) -> Optional[str]:
    ssid = command.get("ssid")
    if not isinstance(ssid, str) or not ssid or len(ssid.encode("utf-8")) > MAX_SSID_BYTES:
        return f"'ssid' must be a non-empty string of at most {MAX_SSID_BYTES} bytes"
    password = command.get("password", "")
    if not isinstance(password, str):
        return "'password' must be a string"
    if password:
        is_hex_psk = len(password) == 64 and all(c in "0123456789abcdefABCDEF" for c in password)
        if not (8 <= len(password) <= 63 or is_hex_psk):
            return "'password' must be 8-63 characters (or empty for an open network)"
    if not isinstance(command.get("hidden", False), bool):
        return "'hidden' must be true or false"
    return None


def _validate_hotspot(command: Dict[str, Any]) -> Optional[str]:
    if not isinstance(command.get("enable"), bool):
        return "'enable' must be true or false"
    return None
