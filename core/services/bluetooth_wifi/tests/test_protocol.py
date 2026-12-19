# pylint: disable=redefined-outer-name
import asyncio
import hmac
import json
from typing import Any, Dict, List
from unittest import mock

import pytest
from bluetooth_wifi import protocol
from bluetooth_wifi.protocol import (
    COMMAND_CHAR_UUID,
    SERVICE_UUID,
    STATUS_CHAR_UUID,
    ChunkedWriteBuffer,
    CommandHandler,
    InvalidWriteOffset,
    WriteBufferOverflow,
    slice_for_offset,
)
from tests.helpers import SECRET, WIFI_PASSWORD, FakeWifi, LogCapture, assert_no_secrets


def encode(obj: Any) -> bytes:
    return json.dumps(obj).encode("utf-8")


def connect_cmd(**overrides: Any) -> Dict[str, Any]:
    cmd: Dict[str, Any] = {
        "cmd": "connect",
        "ssid": "BoatNet",
        "password": WIFI_PASSWORD,
        "hidden": False,
        "token": SECRET,
    }
    cmd.update(overrides)
    return cmd


@pytest.fixture
def wifi() -> FakeWifi:
    return FakeWifi()


@pytest.fixture
def handler(wifi: FakeWifi) -> CommandHandler:
    return CommandHandler(wifi, SECRET)


def test_uuids() -> None:
    assert SERVICE_UUID == "7b4e0001-3c91-4d8a-9b2f-6a1e5c8d0000"
    assert STATUS_CHAR_UUID == "7b4e0002-3c91-4d8a-9b2f-6a1e5c8d0000"
    assert COMMAND_CHAR_UUID == "7b4e0003-3c91-4d8a-9b2f-6a1e5c8d0000"


def test_secret_is_required(wifi: FakeWifi) -> None:
    with pytest.raises(ValueError):
        CommandHandler(wifi, "")


@pytest.mark.asyncio
async def test_connect_with_valid_token(handler: CommandHandler, wifi: FakeWifi) -> None:
    result = await handler.handle_raw(encode(connect_cmd()))
    assert result["ok"]
    assert wifi.calls == [("connect", "BoatNet", WIFI_PASSWORD, False)]
    assert handler.last_cmd == {"cmd": "connect", "ok": True, "message": "accepted"}


@pytest.mark.asyncio
async def test_connect_hidden(handler: CommandHandler, wifi: FakeWifi) -> None:
    await handler.handle(connect_cmd(hidden=True))
    assert wifi.calls == [("connect", "BoatNet", WIFI_PASSWORD, True)]


@pytest.mark.asyncio
async def test_connect_hidden_defaults_false_and_password_optional(handler: CommandHandler, wifi: FakeWifi) -> None:
    cmd = connect_cmd()
    del cmd["hidden"], cmd["password"]
    assert (await handler.handle(cmd))["ok"]
    assert wifi.calls == [("connect", "BoatNet", "", False)]


@pytest.mark.asyncio
async def test_connect_with_invalid_token(handler: CommandHandler, wifi: FakeWifi) -> None:
    result = await handler.handle(connect_cmd(token="wrong-token"))
    assert not result["ok"]
    assert "invalid token" in result["message"]
    assert not wifi.calls


@pytest.mark.asyncio
async def test_connect_with_missing_token(handler: CommandHandler, wifi: FakeWifi) -> None:
    cmd = connect_cmd()
    del cmd["token"]
    result = await handler.handle(cmd)
    assert not result["ok"]
    assert "missing token" in result["message"]
    assert not wifi.calls


@pytest.mark.asyncio
@pytest.mark.parametrize("token", ["", 12345, None, ["x"], {"t": SECRET}])
async def test_empty_and_non_string_tokens_rejected(handler: CommandHandler, wifi: FakeWifi, token: Any) -> None:
    assert not (await handler.handle(connect_cmd(token=token)))["ok"]
    assert not wifi.calls


@pytest.mark.asyncio
async def test_token_uses_compare_digest(handler: CommandHandler) -> None:
    with mock.patch("bluetooth_wifi.protocol.hmac.compare_digest", wraps=hmac.compare_digest) as spy:
        await handler.handle(connect_cmd())
    spy.assert_called_once_with(SECRET.encode(), SECRET.encode())


@pytest.mark.asyncio
async def test_hotspot_with_token(handler: CommandHandler, wifi: FakeWifi) -> None:
    assert (await handler.handle({"cmd": "hotspot", "enable": True, "token": SECRET}))["ok"]
    assert (await handler.handle({"cmd": "hotspot", "enable": False, "token": SECRET}))["ok"]
    assert wifi.calls == [("hotspot", True), ("hotspot", False)]
    assert handler.last_cmd is not None and handler.last_cmd["cmd"] == "hotspot"


@pytest.mark.asyncio
async def test_hotspot_requires_token(handler: CommandHandler, wifi: FakeWifi) -> None:
    result = await handler.handle({"cmd": "hotspot", "enable": True})
    assert not result["ok"]
    assert "missing token" in result["message"]
    result = await handler.handle({"cmd": "hotspot", "enable": True, "token": "nope"})
    assert "invalid token" in result["message"]
    assert not wifi.calls


@pytest.mark.asyncio
async def test_auth_checked_before_validation(handler: CommandHandler) -> None:
    result = await handler.handle({"cmd": "hotspot", "enable": "yes"})
    assert "missing token" in result["message"]


@pytest.mark.asyncio
async def test_status_requires_no_token_and_keeps_last_cmd(
    handler: CommandHandler,
) -> None:
    await handler.handle(connect_cmd())
    before = handler.last_cmd
    result = await handler.handle({"cmd": "status"})
    assert result["ok"]
    assert handler.last_cmd == before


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
        ({"cmd": "hotspot", "token": SECRET}, "enable"),
        ({"cmd": "hotspot", "enable": 1, "token": SECRET}, "enable"),
        ({"cmd": "reboot", "token": SECRET}, "unknown command"),
        ({"ssid": "x"}, "cmd"),
        ({"cmd": 5}, "cmd"),
    ],
)
async def test_validation_errors(handler: CommandHandler, wifi: FakeWifi, cmd: Dict[str, Any], expected: str) -> None:
    result = await handler.handle(cmd)
    assert not result["ok"]
    assert expected in result["message"]
    assert "short" not in result["message"]
    assert not wifi.calls


@pytest.mark.asyncio
async def test_64_char_hex_psk_is_accepted(handler: CommandHandler) -> None:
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
async def test_invalid_payloads(handler: CommandHandler, raw: bytes, expected: str) -> None:
    result = await handler.handle_raw(raw)
    assert not result["ok"]
    assert expected in result["message"]
    assert result["cmd"] is None


@pytest.mark.asyncio
async def test_backend_failure_recorded() -> None:
    handler = CommandHandler(FakeWifi(connect_ok=False), SECRET)
    result = await handler.handle(connect_cmd())
    assert not result["ok"]
    assert handler.last_cmd == {"cmd": "connect", "ok": False, "message": "failed"}


@pytest.mark.asyncio
async def test_backend_exception_recorded(handler: CommandHandler, wifi: FakeWifi, logs: LogCapture) -> None:
    with mock.patch.object(wifi, "connect", side_effect=RuntimeError(f"boom {WIFI_PASSWORD}")):
        result = await handler.handle(connect_cmd())
    assert not result["ok"]
    assert "RuntimeError" in result["message"]
    assert WIFI_PASSWORD not in result["message"]
    assert WIFI_PASSWORD not in logs.text


@pytest.mark.asyncio
async def test_concurrent_mutating_commands_rejected(handler: CommandHandler, wifi: FakeWifi) -> None:
    started = asyncio.Event()
    release = asyncio.Event()

    async def slow_connect(*_args: Any, **_kwargs: Any) -> Dict[str, Any]:
        started.set()
        await release.wait()
        return {"ok": True, "message": "accepted"}

    with mock.patch.object(wifi, "connect", slow_connect):
        first = asyncio.ensure_future(handler.handle(connect_cmd()))
        await asyncio.wait_for(started.wait(), 5)
        result = await handler.handle({"cmd": "hotspot", "enable": True, "token": SECRET})
        release.set()
        assert (await asyncio.wait_for(first, 5))["ok"]
    assert not result["ok"]
    assert "in progress" in result["message"]
    assert handler.last_cmd is not None and handler.last_cmd["cmd"] == "connect"


@pytest.mark.asyncio
async def test_status_payload_is_compact_and_includes_last_cmd(
    handler: CommandHandler,
) -> None:
    assert json.loads(await handler.build_status_payload())["last_cmd"] is None
    await handler.handle(connect_cmd())
    raw = await handler.build_status_payload()
    assert isinstance(raw, bytes)
    assert b" " not in raw
    assert raw == json.dumps(json.loads(raw), separators=(",", ":")).encode()
    data = json.loads(raw.decode("utf-8"))
    assert data == {
        "ok": True,
        "ssid": "BoatNet",
        "wpa_state": "COMPLETED",
        "state": "connected",
        "ip_address": "192.168.1.42",
        "mode": "station",
        "hotspot_supported": True,
        "hotspot_enabled": False,
        "last_cmd": {"cmd": "connect", "ok": True, "message": "accepted"},
    }
    assert list(data) == [*protocol.STATUS_PAYLOAD_KEYS[:-1], "last_cmd"]


@pytest.mark.asyncio
async def test_status_payload_utf8_ssid(handler: CommandHandler, wifi: FakeWifi) -> None:
    ssid = "Barco-\u00e7\u00e3o-\U0001f6a4"
    wifi.status["ssid"] = ssid
    assert ssid.encode("utf-8") in await handler.build_status_payload()


def test_status_payload_filters_unknown_keys(handler: CommandHandler, wifi: FakeWifi) -> None:
    status = dict(
        wifi.status,
        password=WIFI_PASSWORD,
        hotspot_password="HotspotPassw0rd!",
        token=SECRET,
        psk="x",
    )
    raw = handler.encode_status_payload(status).decode("utf-8")
    assert_no_secrets(raw)
    assert "psk" not in raw


def test_status_payload_includes_backend_error(handler: CommandHandler) -> None:
    payload = json.loads(handler.encode_status_payload({"ok": False, "error": "unreachable"}))
    assert payload == {"ok": False, "error": "unreachable", "last_cmd": None}


@pytest.mark.asyncio
async def test_no_secrets_in_payload_or_logs_after_all_commands(handler: CommandHandler, logs: LogCapture) -> None:
    commands: List[Dict[str, Any]] = [
        connect_cmd(),
        connect_cmd(token="bad-" + SECRET),
        connect_cmd(token=None),
        connect_cmd(password="short1"),
        connect_cmd(hidden=True),
        {"cmd": "hotspot", "enable": True, "token": SECRET},
        {"cmd": "hotspot", "enable": True, "token": SECRET[::-1]},
        {"cmd": "status", "token": SECRET},
    ]
    for cmd in commands:
        await handler.handle_raw(encode(cmd))
        assert_no_secrets(
            (await handler.build_status_payload()).decode("utf-8"),
            SECRET[::-1],
            "short1",
        )
    assert logs.records
    assert_no_secrets(logs.text, SECRET[::-1], "short1")


class TestChunkedWriteBuffer:
    def test_single_packet_json(self) -> None:
        buf = ChunkedWriteBuffer()
        assert buf.feed(b'{"cmd":"status"}') == [b'{"cmd":"status"}']
        assert len(buf) == 0

    def test_multi_chunk_newline_terminated(self) -> None:
        msg = encode(
            {
                "cmd": "connect",
                "ssid": "BoatNet",
                "password": WIFI_PASSWORD,
                "token": SECRET,
            }
        )
        buf = ChunkedWriteBuffer()
        chunks = [msg[i : i + 20] for i in range(0, len(msg), 20)]
        for chunk in chunks[:-1]:
            assert not buf.feed(chunk)
        assert buf.feed(chunks[-1] + b"\n") == [msg]
        assert len(buf) == 0

    def test_newline_frames_message_that_is_not_yet_valid_json(self) -> None:
        buf = ChunkedWriteBuffer()
        assert not buf.feed(b'{"cmd":"status",')
        assert not buf.feed(b'"x":1')
        assert buf.feed(b"\n") == [b'{"cmd":"status","x":1']

    def test_newline_in_last_chunk_and_crlf(self) -> None:
        buf = ChunkedWriteBuffer()
        assert not buf.feed(b'{"cmd":')
        assert buf.feed(b'"status"}\r\n') == [b'{"cmd":"status"}']

    def test_multiple_messages_in_one_write(self) -> None:
        buf = ChunkedWriteBuffer()
        out = buf.feed(b'{"cmd":"status"}\n\n{"cmd":"hotspot","enable":true}\n{"cmd":')
        assert out == [b'{"cmd":"status"}', b'{"cmd":"hotspot","enable":true}']
        assert buf.feed(b'"status"}\n') == [b'{"cmd":"status"}']

    def test_trailing_newline_after_single_packet_json_is_ignored(self) -> None:
        buf = ChunkedWriteBuffer()
        assert buf.feed(b'{"cmd":"status"}') == [b'{"cmd":"status"}']
        assert not buf.feed(b"\n")

    def test_utf8_split_across_chunks(self) -> None:
        msg = '{"cmd":"connect","ssid":"\u00e7\u00e3o"}'.encode("utf-8")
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
        assert buf.feed(b'{"cmd":"status"}') == [b'{"cmd":"status"}']

    def test_exactly_max_size_is_allowed(self) -> None:
        body = b'{"cmd":"status","pad":"'
        msg = body + b"x" * (4096 - len(body) - 2) + b'"}'
        assert len(msg) == 4096
        assert ChunkedWriteBuffer().feed(msg) == [msg]

    def test_default_max_is_4096(self) -> None:
        assert ChunkedWriteBuffer().max_size == 4096
        with pytest.raises(WriteBufferOverflow):
            ChunkedWriteBuffer().feed(b"x" * 4097)

    def test_att_offset_long_write(self) -> None:
        msg = encode(
            {
                "cmd": "connect",
                "ssid": "BoatNet",
                "password": WIFI_PASSWORD,
                "token": SECRET,
            }
        )
        buf = ChunkedWriteBuffer()
        out: List[bytes] = []
        for offset in range(0, len(msg), 18):
            out += buf.feed(msg[offset : offset + 18], offset)
        assert out == [msg]

    def test_att_offset_rewrite_overwrites(self) -> None:
        buf = ChunkedWriteBuffer()
        buf.feed(b'{"cmd":"xx', 0)
        buf.feed(b'"yy', 7)
        assert buf.feed(b'"status"}', 7) == [b'{"cmd":"status"}']

    def test_att_offset_relative_to_segment_start(self) -> None:
        buf = ChunkedWriteBuffer()
        buf.feed(b'{"cmd":')
        assert not buf.feed(b'"sta', 0)
        assert buf.feed(b'tus"}\n', 4) == [b'{"cmd":"status"}']

    def test_att_offset_gap_rejected(self) -> None:
        buf = ChunkedWriteBuffer()
        buf.feed(b'{"cmd":', 0)
        with pytest.raises(InvalidWriteOffset):
            buf.feed(b'"status"}', 20)
        assert len(buf) == 0
        with pytest.raises(InvalidWriteOffset):
            buf.feed(b"x", -1)

    def test_stale_partial_write_discarded(self) -> None:
        now = [100.0]
        buf = ChunkedWriteBuffer(stale_timeout=10, clock=lambda: now[0])
        buf.feed(b'{"cmd":"connect","ssid":')
        now[0] += 11
        assert buf.feed(b'{"cmd":"status"}') == [b'{"cmd":"status"}']


class TestSliceForOffset:
    def test_offsets(self) -> None:
        data = b'{"ok":true,"ssid":"BoatNet"}'
        assert slice_for_offset(data, 0) == data
        assert slice_for_offset(data, 5) == data[5:]
        assert slice_for_offset(data, len(data)) == b""

    @pytest.mark.parametrize("offset", [4, -1])
    def test_out_of_range(self, offset: int) -> None:
        with pytest.raises(ValueError):
            slice_for_offset(b"abc", offset)

    @pytest.mark.asyncio
    async def test_long_read_reassembles_payload(self) -> None:
        wifi = FakeWifi()
        wifi.status["ssid"] = "A-Rather-Long-Network-Name-32b!!"
        handler = CommandHandler(wifi, SECRET)
        await handler.handle({"cmd": "hotspot", "enable": True, "token": SECRET})
        payload = await handler.build_status_payload()
        mtu_payload = 22
        received = b""
        while True:
            chunk = slice_for_offset(payload, len(received))[:mtu_payload]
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
