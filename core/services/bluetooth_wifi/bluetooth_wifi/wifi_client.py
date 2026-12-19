import asyncio
import json
import os
from typing import Any, Dict, Iterable, List, Optional

import aiohttp
from loguru import logger

DEFAULT_BASE_URL = "http://127.0.0.1:9000/v1.0"
ENV_BASE_URL = "BLUEOS_WIFI_URL"

STATUS_TIMEOUT_S = 5.0
ACTION_TIMEOUT_S = 15.0
SCAN_TIMEOUT_S = 20.0

HTTP_TOO_EARLY = 425
MAX_ERROR_DETAIL_CHARS = 160
MAX_SCAN_NETWORKS = 15
SECURED_FLAG_MARKERS = ("WPA", "WEP", "PSK", "SAE", "EAP")

STATUS_KEYS = (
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

_WPA_STATE_TO_STATE = {
    "COMPLETED": "connected",
    "DISCONNECTED": "disconnected",
    "INACTIVE": "disconnected",
    "INTERFACE_DISABLED": "disabled",
    "SCANNING": "scanning",
    "AUTHENTICATING": "connecting",
    "ASSOCIATING": "connecting",
    "ASSOCIATED": "connecting",
    "4WAY_HANDSHAKE": "connecting",
    "GROUP_HANDSHAKE": "connecting",
}


class WifiClientError(Exception):
    """Raised internally when a Wi-Fi Manager request fails."""

    def __init__(self, message: str, status: Optional[int] = None) -> None:
        super().__init__(message)
        self.status = status


def _redact(message: str, secrets: Iterable[Optional[str]]) -> str:
    for secret in secrets:
        if secret:
            message = message.replace(secret, "***")
    return message


def _str_or_none(value: Any) -> Optional[str]:
    if value is None:
        return None
    if isinstance(value, str):
        return value
    if isinstance(value, (int, float)) and not isinstance(value, bool):
        return str(value)
    return None


def _bool_or_none(value: Any) -> Optional[bool]:
    return value if isinstance(value, bool) else None


def _int_or_none(value: Any) -> Optional[int]:
    if isinstance(value, bool):
        return None
    if isinstance(value, int):
        return value
    if isinstance(value, str):
        try:
            return int(value.strip())
        except ValueError:
            return None
    return None


def summarize_scan(entries: Any) -> List[Dict[str, Any]]:
    """Turn Wi-Fi Manager scan results into the strongest ``MAX_SCAN_NETWORKS`` networks, one per SSID."""
    strongest: Dict[str, Dict[str, Any]] = {}
    for entry in entries if isinstance(entries, list) else []:
        if not isinstance(entry, dict):
            continue
        ssid = entry.get("ssid")
        signal = _int_or_none(entry.get("signallevel"))
        if not isinstance(ssid, str) or not ssid or signal is None:
            continue
        if ssid in strongest and strongest[ssid]["signal"] >= signal:
            continue
        flags = entry.get("flags")
        if not isinstance(flags, str):
            flags = ""
        strongest[ssid] = {
            "ssid": ssid,
            "signal": signal,
            "secured": any(marker in flags for marker in SECURED_FLAG_MARKERS),
        }
    networks = sorted(strongest.values(), key=lambda network: int(network["signal"]), reverse=True)
    return networks[:MAX_SCAN_NETWORKS]


def _error_detail(raw: bytes) -> str:
    # Only plain-string details are surfaced: structured validation errors
    # (e.g. FastAPI 422) echo the request body, which contains the password.
    try:
        body = json.loads(raw)
    except ValueError:
        return ""
    detail: Optional[str] = None
    if isinstance(body, dict):
        for key in ("detail", "message", "error"):
            if isinstance(body.get(key), str):
                detail = body[key]
                break
    elif isinstance(body, str):
        detail = body
    if not detail:
        return ""
    detail = " ".join(detail.split())
    if len(detail) > MAX_ERROR_DETAIL_CHARS:
        detail = detail[: MAX_ERROR_DETAIL_CHARS - 3] + "..."
    return detail


class WifiClient:
    """Thin wrapper around the BlueOS Wi-Fi Manager endpoints we need."""

    def __init__(
        self,
        base_url: Optional[str] = None,
        status_timeout: float = STATUS_TIMEOUT_S,
        action_timeout: float = ACTION_TIMEOUT_S,
        scan_timeout: float = SCAN_TIMEOUT_S,
    ) -> None:
        url = base_url or os.environ.get(ENV_BASE_URL) or DEFAULT_BASE_URL
        self.base_url = url.rstrip("/")
        self.status_timeout = status_timeout
        self.action_timeout = action_timeout
        self.scan_timeout = scan_timeout
        self._session: Optional[aiohttp.ClientSession] = None

    async def close(self) -> None:
        if self._session is not None:
            await self._session.close()
            self._session = None

    def _get_session(self) -> aiohttp.ClientSession:
        if self._session is None or self._session.closed:
            # The Wi-Fi Manager is local; never route it through an env proxy.
            self._session = aiohttp.ClientSession(trust_env=False)
        return self._session

    async def _request(  # pylint: disable=too-many-arguments
        self,
        method: str,
        path: str,
        timeout: float,
        query: Optional[Dict[str, str]] = None,
        body: Optional[Dict[str, Any]] = None,
    ) -> Any:
        try:
            async with self._get_session().request(  # pylint: disable=not-async-context-manager
                method,
                self.base_url + path,
                params=query,
                json=body,
                headers={"Accept": "application/json"},
                timeout=aiohttp.ClientTimeout(total=timeout),
            ) as response:
                raw = await response.read()
                status = response.status
        except asyncio.TimeoutError:
            raise WifiClientError(f"timed out after {timeout:g}s waiting for {path}") from None
        except aiohttp.ClientConnectorError as error:
            raise WifiClientError(f"Wi-Fi manager unreachable ({error.os_error.__class__.__name__})") from None
        except (aiohttp.ClientError, OSError) as error:
            raise WifiClientError(f"request to {path} failed ({error.__class__.__name__})") from None

        if status >= 400:
            detail = _error_detail(raw)
            suffix = f": {detail}" if detail else ""
            raise WifiClientError(f"HTTP {status} from {path}{suffix}", status)
        if not raw.strip():
            return None
        try:
            return json.loads(raw)
        except ValueError:
            return raw.decode("utf-8", "replace")

    async def get_status(self) -> Dict[str, Any]:
        """Return a compact, password-free summary of Wi-Fi and hotspot state."""
        result: Dict[str, Any] = {key: None for key in STATUS_KEYS}
        result["ok"] = False

        try:
            status = await self._request("GET", "/status", self.status_timeout)
        except WifiClientError as error:
            logger.warning(f"Wi-Fi status unavailable: {error}")
            result["error"] = str(error)
            return result
        if not isinstance(status, dict):
            status = {}

        wpa_state = _str_or_none(status.get("wpa_state"))
        state = _str_or_none(status.get("state"))
        if state is None and wpa_state is not None:
            state = _WPA_STATE_TO_STATE.get(wpa_state.upper(), "unknown")

        result.update(
            ok=True,
            ssid=_str_or_none(status.get("ssid")),
            wpa_state=wpa_state,
            state=state,
            ip_address=_str_or_none(status.get("ip_address")),
            mode=_str_or_none(status.get("mode")),
            signal=_int_or_none(status.get("signal", status.get("signallevel"))),
        )

        try:
            hotspot = await self._request("GET", "/hotspot_extended_status", self.status_timeout)
        except WifiClientError as error:
            logger.warning(f"Hotspot status unavailable: {error}")
            hotspot = None
        if isinstance(hotspot, dict):
            result["hotspot_supported"] = _bool_or_none(hotspot.get("supported"))
            result["hotspot_enabled"] = _bool_or_none(hotspot.get("enabled"))

        return result

    async def connect(self, ssid: str, password: str, hidden: bool = False) -> Dict[str, Any]:
        """Ask the Wi-Fi Manager to join a network. Returns {"ok", "message"}."""
        try:
            await self._request(
                "POST",
                "/connect",
                self.action_timeout,
                query={"hidden": "true" if hidden else "false"},
                body={"ssid": ssid, "password": password},
            )
        except WifiClientError as error:
            message = _redact(str(error), [password])
            if "timed out" in message:
                message += " (the connection may still complete; check status)"
            logger.warning(f"Wi-Fi connect to {ssid!r} failed: {message}")
            return {"ok": False, "message": message}
        logger.info(f"Wi-Fi connect request accepted for {ssid!r} (hidden={hidden})")
        return {"ok": True, "message": f"connect request accepted for {ssid!r}"}

    async def set_hotspot(self, enable: bool) -> Dict[str, Any]:
        """Enable or disable the BlueOS hotspot. Returns {"ok", "message"}."""
        action = "enable" if enable else "disable"
        try:
            await self._request(
                "POST",
                "/hotspot",
                self.action_timeout,
                query={"enable": "true" if enable else "false"},
            )
        except WifiClientError as error:
            logger.warning(f"Hotspot {action} failed: {error}")
            return {"ok": False, "message": f"hotspot {action} failed: {error}"}
        logger.info(f"Hotspot {action} request accepted")
        return {"ok": True, "message": f"hotspot {action} request accepted"}

    async def scan(self) -> Dict[str, Any]:
        """Scan for Wi-Fi networks. Returns {"ok", "message", "networks"}."""
        try:
            entries = await self._request("GET", "/scan", self.scan_timeout)
        except WifiClientError as error:
            message = "scan busy, retry" if error.status == HTTP_TOO_EARLY else f"scan failed: {error}"
            logger.warning(f"Wi-Fi scan failed: {error}")
            return {"ok": False, "message": message, "networks": []}
        if not isinstance(entries, list):
            logger.warning("Wi-Fi scan returned an unexpected response")
            return {"ok": False, "message": "scan failed: unexpected response", "networks": []}
        networks = summarize_scan(entries)
        logger.info(f"Wi-Fi scan found {len(networks)} networks ({len(entries)} results)")
        return {"ok": True, "message": f"found {len(networks)} networks", "networks": networks}
