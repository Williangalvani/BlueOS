import asyncio
import json
import time
from typing import Any, Callable, Dict, List, Mapping, Optional, Protocol

from loguru import logger

PROTOCOL_VERSION = "0.2"

SERVICE_UUID = "7b4e0001-3c91-4d8a-9b2f-6a1e5c8d0000"
STATUS_CHAR_UUID = "7b4e0002-3c91-4d8a-9b2f-6a1e5c8d0000"
COMMAND_CHAR_UUID = "7b4e0003-3c91-4d8a-9b2f-6a1e5c8d0000"
SCAN_CHAR_UUID = "7b4e0004-3c91-4d8a-9b2f-6a1e5c8d0000"

MAX_WRITE_BUFFER = 4096
DEFAULT_STALE_TIMEOUT_S = 10.0

COMMAND_ALIASES = {
    "connect": "connect_wifi",
    "hotspot": "set_hotspot",
    "status": "refresh",
}
WIFI_STATUS_KEYS = (
    "ok",
    "state",
    "wpa_state",
    "ssid",
    "ip_address",
    "mode",
    "hotspot_enabled",
    "hotspot_supported",
    "signal",
)
# These change on every refresh, so on their own they must not trigger a notification.
VOLATILE_STATUS_KEYS = ("ts", "uptime_s")
MAX_SSID_BYTES = 32
MAX_CMD_NAME_CHARS = 32
# A GATT attribute value (and an Android long read) cannot exceed 512 bytes.
MAX_ATTRIBUTE_BYTES = 500
MAX_ERROR_CHARS = 60
MAX_LISTED_IPS = 2


class WifiBackend(Protocol):
    async def get_status(self) -> Dict[str, Any]:
        ...

    async def connect(self, ssid: str, password: str, hidden: bool = False) -> Dict[str, Any]:
        ...

    async def set_hotspot(self, enable: bool) -> Dict[str, Any]:
        ...

    async def scan(self) -> Dict[str, Any]:
        ...


class SystemBackend(Protocol):
    async def collect(self) -> Dict[str, Any]:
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


def read_offset(options: Mapping[str, Any]) -> int:
    """Return the offset of a ReadValue call; missing, invalid or negative offsets mean 0.

    Option values usually arrive wrapped in a variant, whose payload is its ``value`` attribute.
    """
    raw = options.get("offset", 0)
    raw = getattr(raw, "value", raw)
    try:
        offset = int(raw)
    except (TypeError, ValueError, OverflowError):
        return 0
    return max(offset, 0)


def slice_for_offset(data: bytes, offset: int) -> bytes:
    """Return the part of ``data`` a Read Blob request at ``offset`` expects (empty past the end)."""
    return bytes(data[max(offset, 0) :])


def encode_json(value: Any) -> bytes:
    return json.dumps(value, separators=(",", ":"), ensure_ascii=False).encode("utf-8")


def shorten(text: str, max_chars: int) -> str:
    return text if len(text) <= max_chars else text[: max_chars - 3] + "..."


def _without_nulls(value: Any) -> Any:
    if isinstance(value, dict):
        return {key: _without_nulls(item) for key, item in value.items() if item is not None}
    if isinstance(value, list):
        return [_without_nulls(item) for item in value]
    return value


def _section(status: Dict[str, Any], name: str) -> Dict[str, Any]:
    section = status.get(name)
    return section if isinstance(section, dict) else {}


def _truncate_errors(status: Dict[str, Any]) -> None:
    for name in ("wifi", "last_cmd"):
        section = _section(status, name)
        if isinstance(section.get("error"), str):
            section["error"] = shorten(section["error"], MAX_ERROR_CHARS)


def _limit_ips(status: Dict[str, Any]) -> None:
    ethernet = _section(status, "ethernet")
    if isinstance(ethernet.get("ips"), list):
        ethernet["ips"] = ethernet["ips"][:MAX_LISTED_IPS]
    if isinstance(status.get("zerotier"), list):
        status["zerotier"] = status["zerotier"][:MAX_LISTED_IPS]


def _drop(*path: str) -> Callable[[Dict[str, Any]], None]:
    def drop(status: Dict[str, Any]) -> None:
        parent = _section(status, path[0]) if len(path) > 1 else status
        parent.pop(path[-1], None)

    return drop


STATUS_REDUCTIONS: List[Callable[[Dict[str, Any]], None]] = [
    _truncate_errors,
    _limit_ips,
    _drop("autopilot", "firmware"),
    _drop("autopilot", "platform"),
    _drop("wifi", "error"),
    # Last resort for long hostnames, SSIDs and errors combined: whole sections, least useful for provisioning first.
    *(
        _drop(key)
        for key in ("autopilot", "blueos_version", "uptime_s", "zerotier", "hostname", "ethernet", "last_cmd", "wifi")
    ),
]


def encode_status(status: Dict[str, Any], limit: int = MAX_ATTRIBUTE_BYTES) -> bytes:
    """Encode ``status`` as JSON of at most ``limit`` bytes.

    Null values are left out (consumers treat a missing key as null), and so is ``wifi.wpa_state`` when
    ``wifi.state`` is known. If it is still too long, ``STATUS_REDUCTIONS`` are applied in order until it fits.
    """
    compact: Dict[str, Any] = _without_nulls(status)
    wifi = _section(compact, "wifi")
    if "state" in wifi:
        wifi.pop("wpa_state", None)
    payload = encode_json(compact)
    for reduce in STATUS_REDUCTIONS:
        if len(payload) <= limit:
            break
        reduce(compact)
        payload = encode_json(compact)
    return payload


def encode_scan(scan: Dict[str, Any], limit: int = MAX_ATTRIBUTE_BYTES) -> bytes:
    """Encode ``scan`` as JSON of at most ``limit`` bytes, keeping as many of its leading networks as fit.

    Networks are expected strongest first, so the weakest ones are left out.
    """
    networks = scan.get("networks")
    kept: List[Any] = []
    fitted = dict(scan, networks=kept)
    payload = encode_json(fitted)
    if len(payload) > limit and isinstance(fitted.get("error"), str):
        fitted["error"] = shorten(fitted["error"], MAX_ERROR_CHARS)
        payload = encode_json(fitted)
    for network in networks if isinstance(networks, list) else []:
        kept.append(network)
        candidate = encode_json(fitted)
        if len(candidate) > limit:
            kept.pop()
            break
        payload = candidate
    return payload


def status_change_key(status: Dict[str, Any]) -> bytes:
    """Encode ``status`` without the fields that change on every refresh."""
    return encode_json({key: value for key, value in status.items() if key not in VOLATILE_STATUS_KEYS})


def summarize_wifi(status: Dict[str, Any]) -> Dict[str, Any]:
    """Keep only the known, password-free Wi-Fi fields."""
    wifi = {key: status.get(key) for key in WIFI_STATUS_KEYS}
    wifi["ok"] = bool(status.get("ok"))
    if status.get("error"):
        wifi["error"] = str(status["error"])
    return wifi


class CommandHandler:
    """Validates and executes JSON commands and builds the status and scan payloads."""

    def __init__(self, wifi: WifiBackend, system: SystemBackend, clock: Callable[[], float] = time.time) -> None:
        self._wifi = wifi
        self._system = system
        self._clock = clock
        self._busy = asyncio.Lock()
        self._last_cmd: Optional[Dict[str, Any]] = None
        self._scan: Dict[str, Any] = {"ok": True, "networks": [], "ts": None}

    def _now(self) -> int:
        return int(self._clock())

    @property
    def last_cmd(self) -> Optional[Dict[str, Any]]:
        return dict(self._last_cmd) if self._last_cmd else None

    @property
    def scan_result(self) -> Dict[str, Any]:
        return dict(self._scan)

    def record_result(self, cmd: Optional[str], ok: bool, error: Optional[str]) -> Dict[str, Any]:
        self._last_cmd = {"ok": bool(ok), "cmd": cmd, "error": error, "ts": self._now()}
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
        cmd = COMMAND_ALIASES.get(cmd, cmd)

        if cmd == "refresh":
            # Read-only: deliberately keeps last_cmd so the outcome of the
            # previous command stays visible.
            logger.info("Status refresh requested")
            return {"ok": True, "cmd": cmd, "error": None, "ts": self._now()}

        validate = VALIDATORS.get(cmd)
        rejection = f"unknown command {cmd!r}" if validate is None else validate(command)
        if not rejection and self._busy.locked():
            rejection = "another command is in progress"
        if rejection:
            return self._reject(cmd, rejection)
        async with self._busy:
            try:
                outcome = await self._execute(cmd, command)
            except Exception as error:
                logger.error(f"{cmd} command crashed: {error.__class__.__name__}")
                outcome = {
                    "ok": False,
                    "message": f"internal error ({error.__class__.__name__})",
                }

        ok = bool(outcome.get("ok"))
        message = str(outcome.get("message", ""))
        if cmd == "scan_wifi":
            self._store_scan(outcome, message)
        logger.info(f"{cmd} command finished: ok={ok} message={message}")
        return self.record_result(cmd, ok, None if ok else message or "failed")

    async def _execute(self, cmd: str, command: Dict[str, Any]) -> Dict[str, Any]:
        if cmd == "connect_wifi":
            ssid = command["ssid"]
            hidden = command.get("hidden", False)
            logger.info(f"Executing connect to {ssid!r} (hidden={hidden})")
            return await self._wifi.connect(ssid, command.get("password", ""), hidden=hidden)
        if cmd == "set_hotspot":
            enabled = _hotspot_enabled(command)
            logger.info(f"Executing hotspot enabled={enabled}")
            return await self._wifi.set_hotspot(enabled)
        logger.info("Executing Wi-Fi scan")
        return await self._wifi.scan()

    def _store_scan(self, outcome: Dict[str, Any], message: str) -> None:
        if outcome.get("ok"):
            networks = outcome.get("networks")
            self._scan = {
                "ok": True,
                "networks": list(networks) if isinstance(networks, list) else [],
                "ts": self._now(),
            }
        else:
            self._scan = {"ok": False, "error": message or "scan failed", "networks": [], "ts": self._now()}

    def _reject(self, cmd: Optional[str], message: str) -> Dict[str, Any]:
        logger.warning(f"Rejected {cmd or 'unparseable'} command: {message}")
        return self.record_result(cmd, False, message)

    async def build_status(self) -> Dict[str, Any]:
        wifi, system = await asyncio.gather(self._wifi.get_status(), self._system.collect(), return_exceptions=True)
        if isinstance(wifi, BaseException):
            logger.error(f"Wi-Fi status crashed: {wifi.__class__.__name__}")
            wifi = {"ok": False, "error": f"internal error ({wifi.__class__.__name__})"}
        if isinstance(system, BaseException):
            logger.error(f"System status crashed: {system.__class__.__name__}")
            system = {}
        return {
            "v": PROTOCOL_VERSION,
            "ts": self._now(),
            "hostname": system.get("hostname"),
            "blueos_version": system.get("blueos_version"),
            "uptime_s": system.get("uptime_s"),
            "wifi": summarize_wifi(wifi),
            "ethernet": system.get("ethernet"),
            "zerotier": system.get("zerotier", []),
            "autopilot": system.get("autopilot"),
            "last_cmd": self.last_cmd,
        }

    def scan_payload(self) -> bytes:
        return encode_scan(self._scan)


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


def _hotspot_enabled(command: Dict[str, Any]) -> Any:
    # "enable" is the v0.1 field name.
    return command.get("enabled", command.get("enable"))


def _validate_hotspot(command: Dict[str, Any]) -> Optional[str]:
    if not isinstance(_hotspot_enabled(command), bool):
        return "'enabled' must be true or false"
    return None


def _validate_scan(_command: Dict[str, Any]) -> Optional[str]:
    return None


VALIDATORS: Dict[str, Callable[[Dict[str, Any]], Optional[str]]] = {
    "connect_wifi": _validate_connect,
    "set_hotspot": _validate_hotspot,
    "scan_wifi": _validate_scan,
}
