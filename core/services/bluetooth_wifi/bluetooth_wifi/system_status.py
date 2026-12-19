import asyncio
import contextlib
import json
import socket
import time
from pathlib import Path
from typing import Any, Awaitable, Callable, Dict, List, Optional, Tuple, TypeVar

import aiohttp
from loguru import logger

BLUEOS_VERSION_URL = "http://127.0.0.1:8081/v1.0/version/current"
AUTOPILOT_URL = "http://127.0.0.1:8000/v1.0"
NET_ROOT = Path("/sys/class/net")
UPTIME_PATH = Path("/proc/uptime")
ETHERNET_INTERFACE = "eth0"
ZEROTIER_PREFIX = "zt"

VERSION_TIMEOUT_S = 1.5
AUTOPILOT_TIMEOUT_S = 1.0
IP_TIMEOUT_S = 2.0
FILE_TIMEOUT_S = 0.5
# Lets the inner timeouts fire first, so they can clean up (e.g. kill `ip`) before the probe is abandoned.
PROBE_GRACE_S = 0.5
# /firmware_info asks the autopilot over MAVLink, so it is not queried on every refresh.
FIRMWARE_CACHE_S = 60.0

T = TypeVar("T")


class IpCommandError(Exception):
    """`ip` failed or printed something that is not JSON."""


def no_ethernet() -> Dict[str, Any]:
    return {"present": False, "up": False, "carrier": False, "speed_mbps": None, "ips": []}


def unreachable_autopilot() -> Dict[str, Any]:
    return {"reachable": False, "connected": False, "board": None, "platform": None, "firmware": None}


def _str_or_none(value: Any) -> Optional[str]:
    return value if isinstance(value, str) else None


def _read_text(path: Path) -> Optional[str]:
    try:
        return path.read_text(encoding="utf-8").strip()
    except (OSError, UnicodeDecodeError):
        return None


def read_uptime(path: Path = UPTIME_PATH) -> Optional[int]:
    text = _read_text(path)
    try:
        return int(float(text.split()[0])) if text else None
    except ValueError:
        return None


def read_link(root: Path, interface: str) -> Dict[str, Any]:
    """Return the sysfs link state of ``interface``, without its addresses."""
    path = root / interface
    if not path.exists():
        return no_ethernet()
    try:
        speed: Optional[int] = int(_read_text(path / "speed") or "")
    except ValueError:
        speed = None
    return {
        "present": True,
        "up": _read_text(path / "operstate") == "up",
        # Reading carrier fails with EINVAL while the interface is down.
        "carrier": _read_text(path / "carrier") == "1",
        # The kernel reports -1 when the speed is unknown.
        "speed_mbps": speed if speed is not None and speed > 0 else None,
        "ips": [],
    }


def ipv4_addresses(entries: Any, interface_filter: Callable[[str], bool]) -> List[str]:
    """Extract IPv4 addresses from `ip -j -4 addr` output for the interfaces accepted by ``interface_filter``."""
    addresses: List[str] = []
    for entry in entries if isinstance(entries, list) else []:
        if not isinstance(entry, dict) or not interface_filter(str(entry.get("ifname", ""))):
            continue
        for info in entry.get("addr_info") or []:
            if isinstance(info, dict) and info.get("family", "inet") == "inet" and isinstance(info.get("local"), str):
                addresses.append(info["local"])
    return addresses


async def run_ip_json(*args: str, binary: str = "ip", timeout: float = IP_TIMEOUT_S) -> Any:
    process = await asyncio.create_subprocess_exec(
        binary,
        "-j",
        *args,
        stdout=asyncio.subprocess.PIPE,
        stderr=asyncio.subprocess.DEVNULL,
    )
    try:
        stdout, _ = await asyncio.wait_for(process.communicate(), timeout)
    finally:
        if process.returncode is None:
            with contextlib.suppress(ProcessLookupError):
                process.kill()
            await process.wait()
    if process.returncode != 0:
        raise IpCommandError(f"{binary} {' '.join(args)} exited with {process.returncode}")
    try:
        return json.loads(stdout) if stdout.strip() else []
    except ValueError:
        raise IpCommandError(f"{binary} {' '.join(args)} did not print JSON") from None


async def bounded(awaitable: Awaitable[T], timeout: float, fallback: T, name: str) -> T:
    try:
        return await asyncio.wait_for(awaitable, timeout)
    except Exception as error:
        logger.debug(f"{name} probe failed: {error.__class__.__name__}: {error}")
        return fallback


class SystemProbe:  # pylint: disable=too-many-instance-attributes
    """Collects the read-only system summary for the status characteristic; every probe fails soft."""

    def __init__(  # pylint: disable=too-many-arguments
        self,
        version_url: str = BLUEOS_VERSION_URL,
        autopilot_url: str = AUTOPILOT_URL,
        net_root: Path = NET_ROOT,
        uptime_path: Path = UPTIME_PATH,
        ip_binary: str = "ip",
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self.version_url = version_url
        self.autopilot_url = autopilot_url.rstrip("/")
        self.net_root = net_root
        self.uptime_path = uptime_path
        self.ip_binary = ip_binary
        self._clock = clock
        self._session: Optional[aiohttp.ClientSession] = None
        self._firmware: Optional[Tuple[str, Optional[str], float]] = None

    async def close(self) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None

    def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            # Every endpoint is local; never route them through an env proxy.
            self._session = aiohttp.ClientSession(trust_env=False)
        return self._session

    async def collect(self) -> Dict[str, Any]:
        version, uptime, ethernet, zerotier, autopilot = await asyncio.gather(
            bounded(self.blueos_version(), VERSION_TIMEOUT_S + PROBE_GRACE_S, None, "BlueOS version"),
            bounded(self.uptime(), FILE_TIMEOUT_S, None, "uptime"),
            bounded(self.ethernet(), FILE_TIMEOUT_S + IP_TIMEOUT_S + PROBE_GRACE_S, no_ethernet(), "ethernet"),
            bounded(self.zerotier(), IP_TIMEOUT_S + PROBE_GRACE_S, [], "ZeroTier"),
            bounded(self.autopilot(), 2 * AUTOPILOT_TIMEOUT_S + PROBE_GRACE_S, unreachable_autopilot(), "autopilot"),
        )
        return {
            "hostname": socket.gethostname(),
            "blueos_version": version,
            "uptime_s": uptime,
            "ethernet": ethernet,
            "zerotier": zerotier,
            "autopilot": autopilot,
        }

    async def _get_json(self, url: str, timeout: float) -> Tuple[int, Any]:
        async with self._get_session().get(  # pylint: disable=not-async-context-manager
            url,
            headers={"Accept": "application/json"},
            timeout=aiohttp.ClientTimeout(total=timeout),
        ) as response:
            raw = await response.read()
            status = response.status
        try:
            return status, json.loads(raw) if raw.strip() else None
        except ValueError:
            return status, None

    async def blueos_version(self) -> Optional[str]:
        status, body = await self._get_json(self.version_url, VERSION_TIMEOUT_S)
        return _str_or_none(body.get("tag")) if status == 200 and isinstance(body, dict) else None

    async def uptime(self) -> Optional[int]:
        return await asyncio.to_thread(read_uptime, self.uptime_path)

    async def ethernet(self) -> Dict[str, Any]:
        link = await asyncio.to_thread(read_link, self.net_root, ETHERNET_INTERFACE)
        if link["present"]:
            try:
                entries = await run_ip_json("-4", "addr", "show", "dev", ETHERNET_INTERFACE, binary=self.ip_binary)
            except (OSError, IpCommandError, asyncio.TimeoutError) as error:
                logger.debug(f"Ethernet addresses unavailable: {error.__class__.__name__}: {error}")
                entries = []
            link["ips"] = ipv4_addresses(entries, lambda name: name == ETHERNET_INTERFACE)
        return link

    async def zerotier(self) -> List[str]:
        entries = await run_ip_json("-4", "addr", binary=self.ip_binary)
        return ipv4_addresses(entries, lambda name: name.startswith(ZEROTIER_PREFIX))

    async def autopilot(self) -> Dict[str, Any]:
        try:
            status, board = await self._get_json(f"{self.autopilot_url}/board", AUTOPILOT_TIMEOUT_S)
        except Exception as error:
            logger.debug(f"ArduPilot Manager unreachable: {error.__class__.__name__}")
            return unreachable_autopilot()
        # The manager answers null while no board is running.
        if status != 200 or not isinstance(board, dict):
            return {"reachable": True, "connected": False, "board": None, "platform": None, "firmware": None}
        name = _str_or_none(board.get("name"))
        return {
            "reachable": True,
            "connected": True,
            "board": name,
            "platform": _str_or_none(board.get("platform")),
            "firmware": await self._firmware_version(name or ""),
        }

    async def _firmware_version(self, board: str) -> Optional[str]:
        now = self._clock()
        if self._firmware is not None:
            cached_board, version, fetched_at = self._firmware
            if cached_board == board and now - fetched_at < FIRMWARE_CACHE_S:
                return version
        version = None
        try:
            status, info = await self._get_json(f"{self.autopilot_url}/firmware_info", AUTOPILOT_TIMEOUT_S)
            if status == 200 and isinstance(info, dict):
                version = _str_or_none(info.get("version"))
        except Exception as error:
            logger.debug(f"Firmware info unavailable: {error.__class__.__name__}")
        self._firmware = (board, version, now)
        return version
