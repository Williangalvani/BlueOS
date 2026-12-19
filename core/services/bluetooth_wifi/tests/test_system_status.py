# pylint: disable=redefined-outer-name
import asyncio
import json
import socket
import time
from pathlib import Path
from typing import Any, AsyncIterator, Dict, List, Optional
from unittest import mock

import pytest
from bluetooth_wifi import system_status
from bluetooth_wifi.system_status import (
    IpCommandError,
    SystemProbe,
    bounded,
    ipv4_addresses,
    no_ethernet,
    read_link,
    read_uptime,
    run_ip_json,
    unreachable_autopilot,
)
from tests.helpers import MockHttpServer, unused_port

IP_ADDR_ALL = [
    {"ifindex": 1, "ifname": "lo", "addr_info": [{"family": "inet", "local": "127.0.0.1", "prefixlen": 8}]},
    {"ifindex": 2, "ifname": "eth0", "addr_info": [{"family": "inet", "local": "192.168.2.2", "prefixlen": 24}]},
    {"ifindex": 3, "ifname": "wlan0", "addr_info": [{"family": "inet", "local": "192.168.1.42", "prefixlen": 24}]},
    {
        "ifindex": 4,
        "ifname": "ztc25jtr2v",
        "addr_info": [
            {"family": "inet", "local": "10.147.17.5", "prefixlen": 24},
            {"family": "inet", "local": "10.147.18.5", "prefixlen": 24},
        ],
    },
    {"ifindex": 5, "ifname": "zteb4apo7y", "addr_info": [{"family": "inet", "local": "172.25.176.96"}]},
    {},
]
IP_ADDR_ETH0 = [
    {
        "ifindex": 2,
        "ifname": "eth0",
        "addr_info": [
            {"family": "inet", "local": "192.168.2.2", "prefixlen": 24},
            {"family": "inet", "local": "169.254.10.20", "prefixlen": 16},
        ],
    }
]
BOARD: Dict[str, Any] = {
    "name": "Navigator",
    "manufacturer": "Blue Robotics",
    "platform": "navigator",
    "path": None,
    "flags": [],
}


def fake_ip(tmp_path: Path, all_output: str, eth0_output: str, exit_code: int = 0, delay: float = 0) -> str:
    """An `ip` stand-in that prints canned JSON and records its arguments."""
    (tmp_path / "all.json").write_text(all_output, encoding="utf-8")
    (tmp_path / "eth0.json").write_text(eth0_output, encoding="utf-8")
    script = tmp_path / "ip"
    script.write_text(
        "#!/bin/sh\n" f'echo "$@" >> "{tmp_path}/calls"\n'
        # exec, so killing the "ip" process does not leave a child holding stdout open.
        + (f"exec sleep {delay}\n" if delay else "")
        + f'if [ "$5" = "dev" ]; then cat "{tmp_path}/eth0.json"; else cat "{tmp_path}/all.json"; fi\n'
        f"exit {exit_code}\n",
        encoding="utf-8",
    )
    script.chmod(0o755)
    return str(script)


def ip_calls(tmp_path: Path) -> List[str]:
    calls = tmp_path / "calls"
    return calls.read_text(encoding="utf-8").splitlines() if calls.exists() else []


def make_link(root: Path, name: str = "eth0", **files: str) -> Path:
    path = root / name
    path.mkdir(parents=True)
    for key, value in files.items():
        (path / key).write_text(value + "\n", encoding="utf-8")
    return path


@pytest.fixture
async def server() -> AsyncIterator[MockHttpServer]:
    http = MockHttpServer()
    await http.start()
    http.set_route("GET", "/version/current", body={"repository": "bluerobotics/blueos-core", "tag": "1.4.0"})
    http.set_route("GET", "/board", body=BOARD)
    http.set_route("GET", "/firmware_info", body={"version": "4.5.2", "type": "OFFICIAL"})
    yield http
    await http.stop()


@pytest.fixture
def net_root(tmp_path: Path) -> Path:
    root = tmp_path / "net"
    make_link(root, operstate="up", carrier="1", speed="1000")
    return root


@pytest.fixture
def uptime_path(tmp_path: Path) -> Path:
    path = tmp_path / "uptime"
    path.write_text("12345.67 54321.00\n", encoding="utf-8")
    return path


@pytest.fixture
async def probe(
    server: MockHttpServer, tmp_path: Path, net_root: Path, uptime_path: Path
) -> AsyncIterator[SystemProbe]:
    system = SystemProbe(
        version_url=f"{server.base_url}/version/current",
        autopilot_url=server.base_url,
        net_root=net_root,
        uptime_path=uptime_path,
        ip_binary=fake_ip(tmp_path, json.dumps(IP_ADDR_ALL), json.dumps(IP_ADDR_ETH0)),
    )
    yield system
    await system.close()


class TestUptime:
    def test_reads_first_field(self, uptime_path: Path) -> None:
        assert read_uptime(uptime_path) == 12345

    def test_missing_or_invalid(self, tmp_path: Path) -> None:
        assert read_uptime(tmp_path / "missing") is None
        (tmp_path / "bad").write_text("soon", encoding="utf-8")
        assert read_uptime(tmp_path / "bad") is None
        (tmp_path / "empty").write_text("", encoding="utf-8")
        assert read_uptime(tmp_path / "empty") is None


class TestReadLink:
    def test_up_with_carrier(self, net_root: Path) -> None:
        assert read_link(net_root, "eth0") == {
            "present": True,
            "up": True,
            "carrier": True,
            "speed_mbps": 1000,
            "ips": [],
        }

    def test_missing_interface(self, tmp_path: Path) -> None:
        assert read_link(tmp_path, "eth0") == no_ethernet()
        assert read_link(tmp_path / "nonexistent", "eth0") == no_ethernet()

    def test_down_without_readable_carrier_or_speed(self, tmp_path: Path) -> None:
        # carrier and speed fail with EINVAL while down; missing files behave the same way.
        make_link(tmp_path, operstate="down")
        assert read_link(tmp_path, "eth0") == {
            "present": True,
            "up": False,
            "carrier": False,
            "speed_mbps": None,
            "ips": [],
        }

    @pytest.mark.parametrize("speed", ["-1", "0", "fast", ""])
    def test_unknown_speed(self, tmp_path: Path, speed: str) -> None:
        make_link(tmp_path, operstate="up", carrier="0", speed=speed)
        link = read_link(tmp_path, "eth0")
        assert link["speed_mbps"] is None
        assert link["carrier"] is False

    def test_operstate_unknown_is_not_up(self, tmp_path: Path) -> None:
        make_link(tmp_path, operstate="unknown", carrier="1", speed="100")
        link = read_link(tmp_path, "eth0")
        assert link["up"] is False
        assert link["carrier"] is True
        assert link["speed_mbps"] == 100


class TestIpv4Addresses:
    def test_filters_by_interface(self) -> None:
        assert ipv4_addresses(IP_ADDR_ALL, lambda name: name == "eth0") == ["192.168.2.2"]
        assert ipv4_addresses(IP_ADDR_ALL, lambda name: name.startswith("zt")) == [
            "10.147.17.5",
            "10.147.18.5",
            "172.25.176.96",
        ]
        assert not ipv4_addresses(IP_ADDR_ALL, lambda name: name == "usb0")

    @pytest.mark.parametrize("entries", [None, {}, "x", [None, 5, {"ifname": "eth0", "addr_info": None}]])
    def test_malformed_output(self, entries: Any) -> None:
        assert not ipv4_addresses(entries, lambda _name: True)

    def test_skips_non_ipv4_and_malformed_addresses(self) -> None:
        entries = [
            {
                "ifname": "eth0",
                "addr_info": [
                    {"family": "inet6", "local": "fe80::1"},
                    {"family": "inet", "local": 5},
                    "x",
                    {"local": "10.0.0.2"},
                ],
            }
        ]
        assert ipv4_addresses(entries, lambda _name: True) == ["10.0.0.2"]


class TestRunIpJson:
    @pytest.mark.asyncio
    async def test_runs_ip_with_json_flag(self, tmp_path: Path) -> None:
        binary = fake_ip(tmp_path, json.dumps(IP_ADDR_ALL), json.dumps(IP_ADDR_ETH0))
        assert await run_ip_json("-4", "addr", "show", "dev", "eth0", binary=binary) == IP_ADDR_ETH0
        assert await run_ip_json("-4", "addr", binary=binary) == IP_ADDR_ALL
        assert ip_calls(tmp_path) == ["-j -4 addr show dev eth0", "-j -4 addr"]

    @pytest.mark.asyncio
    async def test_empty_output_is_empty_list(self, tmp_path: Path) -> None:
        assert await run_ip_json("-4", "addr", binary=fake_ip(tmp_path, "", "")) == []

    @pytest.mark.asyncio
    async def test_failure_raises(self, tmp_path: Path) -> None:
        with pytest.raises(IpCommandError, match="exited with 1"):
            await run_ip_json("-4", "addr", binary=fake_ip(tmp_path, "[]", "[]", exit_code=1))

    @pytest.mark.asyncio
    async def test_non_json_raises(self, tmp_path: Path) -> None:
        with pytest.raises(IpCommandError, match="did not print JSON"):
            await run_ip_json("-4", "addr", binary=fake_ip(tmp_path, "garbage", "garbage"))

    @pytest.mark.asyncio
    async def test_missing_binary_raises(self, tmp_path: Path) -> None:
        with pytest.raises(FileNotFoundError):
            await run_ip_json("-4", "addr", binary=str(tmp_path / "no-ip"))

    @pytest.mark.asyncio
    async def test_timeout_kills_the_process(self, tmp_path: Path) -> None:
        binary = fake_ip(tmp_path, "[]", "[]", delay=5)
        started = time.monotonic()
        with pytest.raises(asyncio.TimeoutError):
            await run_ip_json("-4", "addr", binary=binary, timeout=0.2)
        assert time.monotonic() - started < 2


class TestBounded:
    @pytest.mark.asyncio
    async def test_returns_value(self) -> None:
        async def value() -> Optional[str]:
            return "x"

        assert await bounded(value(), 1, None, "test") == "x"

    @pytest.mark.asyncio
    async def test_timeout_returns_fallback(self) -> None:
        started = time.monotonic()
        assert await bounded(asyncio.sleep(5, result=1), 0.05, -1, "test") == -1
        assert time.monotonic() - started < 1

    @pytest.mark.asyncio
    async def test_exception_returns_fallback(self) -> None:
        async def boom() -> int:
            raise OSError("boom")

        assert await bounded(boom(), 1, 0, "test") == 0


class TestBlueosVersion:
    @pytest.mark.asyncio
    async def test_reports_tag(self, probe: SystemProbe) -> None:
        assert await probe.blueos_version() == "1.4.0"

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status, body", [(500, {"detail": "boom"}), (200, None), (200, {"tag": 5}), (200, [])])
    async def test_bad_answers_are_null(
        self, server: MockHttpServer, probe: SystemProbe, status: int, body: Any
    ) -> None:
        server.set_route("GET", "/version/current", status=status, body=b"null" if body is None else body)
        assert await probe.blueos_version() is None


class TestAutopilot:
    @pytest.mark.asyncio
    async def test_connected_board(self, probe: SystemProbe) -> None:
        assert await probe.autopilot() == {
            "reachable": True,
            "connected": True,
            "board": "Navigator",
            "platform": "navigator",
            "firmware": "4.5.2",
        }

    @pytest.mark.asyncio
    async def test_no_board_running(self, server: MockHttpServer, probe: SystemProbe) -> None:
        server.set_route("GET", "/board", body=b"null")
        assert await probe.autopilot() == {
            "reachable": True,
            "connected": False,
            "board": None,
            "platform": None,
            "firmware": None,
        }
        assert not server.requests_for("GET", "/firmware_info")

    @pytest.mark.asyncio
    @pytest.mark.parametrize("status", [404, 500, 503])
    async def test_error_status_is_reachable_but_not_connected(
        self, server: MockHttpServer, probe: SystemProbe, status: int
    ) -> None:
        server.set_route("GET", "/board", status=status, body={"detail": "x"})
        result = await probe.autopilot()
        assert result["reachable"] is True
        assert result["connected"] is False

    @pytest.mark.asyncio
    async def test_unreachable(self) -> None:
        probe = SystemProbe(autopilot_url=f"http://127.0.0.1:{unused_port()}/v1.0")
        assert await probe.autopilot() == unreachable_autopilot()
        await probe.close()

    @pytest.mark.asyncio
    async def test_slow_manager_times_out(self, server: MockHttpServer, probe: SystemProbe) -> None:
        server.set_route("GET", "/board", body=BOARD, delay=1.0)
        with mock.patch.object(system_status, "AUTOPILOT_TIMEOUT_S", 0.1):
            assert await probe.autopilot() == unreachable_autopilot()

    @pytest.mark.asyncio
    async def test_firmware_failure_is_null(self, server: MockHttpServer, probe: SystemProbe) -> None:
        server.set_route("GET", "/firmware_info", status=500, body=b'"Timed out requesting Firmware Info message"')
        result = await probe.autopilot()
        assert result["connected"] is True
        assert result["firmware"] is None

    @pytest.mark.asyncio
    async def test_firmware_is_cached_per_board(self, server: MockHttpServer) -> None:
        now = [100.0]
        probe = SystemProbe(autopilot_url=server.base_url, clock=lambda: now[0])
        for _ in range(3):
            assert (await probe.autopilot())["firmware"] == "4.5.2"
        assert len(server.requests_for("GET", "/firmware_info")) == 1

        server.set_route("GET", "/firmware_info", body={"version": "4.6.0", "type": "OFFICIAL"})
        now[0] += system_status.FIRMWARE_CACHE_S + 1
        assert (await probe.autopilot())["firmware"] == "4.6.0"
        assert len(server.requests_for("GET", "/firmware_info")) == 2

        server.set_route("GET", "/board", body={**BOARD, "name": "Pixhawk1", "platform": "Pixhawk1"})
        server.set_route("GET", "/firmware_info", body={"version": "4.4.0", "type": "OFFICIAL"})
        assert (await probe.autopilot())["firmware"] == "4.4.0"
        assert len(server.requests_for("GET", "/firmware_info")) == 3
        await probe.close()


class TestNetwork:
    @pytest.mark.asyncio
    async def test_ethernet(self, probe: SystemProbe, tmp_path: Path) -> None:
        assert await probe.ethernet() == {
            "present": True,
            "up": True,
            "carrier": True,
            "speed_mbps": 1000,
            "ips": ["192.168.2.2", "169.254.10.20"],
        }
        assert ip_calls(tmp_path) == ["-j -4 addr show dev eth0"]

    @pytest.mark.asyncio
    async def test_missing_ethernet_skips_ip(self, tmp_path: Path) -> None:
        probe = SystemProbe(net_root=tmp_path / "empty", ip_binary=fake_ip(tmp_path, "[]", "[]"))
        assert await probe.ethernet() == no_ethernet()
        assert not ip_calls(tmp_path)

    @pytest.mark.asyncio
    async def test_zerotier(self, probe: SystemProbe, tmp_path: Path) -> None:
        assert await probe.zerotier() == ["10.147.17.5", "10.147.18.5", "172.25.176.96"]
        assert ip_calls(tmp_path) == ["-j -4 addr"]

    @pytest.mark.asyncio
    async def test_uptime(self, probe: SystemProbe) -> None:
        assert await probe.uptime() == 12345


class TestCollect:
    @pytest.mark.asyncio
    async def test_everything_available(self, probe: SystemProbe) -> None:
        assert await probe.collect() == {
            "hostname": socket.gethostname(),
            "blueos_version": "1.4.0",
            "uptime_s": 12345,
            "ethernet": {
                "present": True,
                "up": True,
                "carrier": True,
                "speed_mbps": 1000,
                "ips": ["192.168.2.2", "169.254.10.20"],
            },
            "zerotier": ["10.147.17.5", "10.147.18.5", "172.25.176.96"],
            "autopilot": {
                "reachable": True,
                "connected": True,
                "board": "Navigator",
                "platform": "navigator",
                "firmware": "4.5.2",
            },
        }

    @pytest.mark.asyncio
    async def test_everything_unavailable(self, tmp_path: Path) -> None:
        port = unused_port()
        probe = SystemProbe(
            version_url=f"http://127.0.0.1:{port}/v1.0/version/current",
            autopilot_url=f"http://127.0.0.1:{port}/v1.0",
            net_root=tmp_path / "net",
            uptime_path=tmp_path / "uptime",
            ip_binary=str(tmp_path / "no-ip"),
        )
        assert await probe.collect() == {
            "hostname": socket.gethostname(),
            "blueos_version": None,
            "uptime_s": None,
            "ethernet": no_ethernet(),
            "zerotier": [],
            "autopilot": unreachable_autopilot(),
        }
        await probe.close()

    @pytest.mark.asyncio
    async def test_ip_failure_keeps_link_state(self, tmp_path: Path, net_root: Path) -> None:
        probe = SystemProbe(net_root=net_root, ip_binary=fake_ip(tmp_path, "[]", "[]", exit_code=1))
        status = await probe.collect()
        await probe.close()
        assert status["ethernet"] == {"present": True, "up": True, "carrier": True, "speed_mbps": 1000, "ips": []}
        assert status["zerotier"] == []

    @pytest.mark.asyncio
    async def test_slow_probes_do_not_block_the_others(self, server: MockHttpServer, probe: SystemProbe) -> None:
        server.set_route("GET", "/version/current", body={"tag": "1.4.0"}, delay=0.5)
        server.set_route("GET", "/board", body=BOARD, delay=0.5)
        with mock.patch.multiple(system_status, VERSION_TIMEOUT_S=0.1, AUTOPILOT_TIMEOUT_S=0.1, PROBE_GRACE_S=0.05):
            started = time.monotonic()
            status = await probe.collect()
            elapsed = time.monotonic() - started
        assert elapsed < 1.5
        assert status["blueos_version"] is None
        assert status["autopilot"] == unreachable_autopilot()
        assert status["uptime_s"] == 12345
        assert status["ethernet"]["ips"] == ["192.168.2.2", "169.254.10.20"]

    @pytest.mark.asyncio
    async def test_no_proxy_from_environment(self, probe: SystemProbe) -> None:
        env: Dict[str, str] = {"HTTP_PROXY": "http://127.0.0.1:1", "http_proxy": "http://127.0.0.1:1"}
        with mock.patch.dict("os.environ", env):
            assert await probe.blueos_version() == "1.4.0"
