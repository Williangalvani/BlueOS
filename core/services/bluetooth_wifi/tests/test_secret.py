import os
import stat
from pathlib import Path
from unittest import mock

import pytest
from bluetooth_wifi.secret import (
    DEFAULT_SECRET_FILE,
    create_secret,
    load_or_create_secret,
)
from tests.helpers import SECRET, LogCapture


def mode(path: Path) -> int:
    return stat.S_IMODE(path.stat().st_mode)


def test_default_path() -> None:
    assert DEFAULT_SECRET_FILE == Path("/root/.config/blueos/bluetooth-wifi/secret")


def test_existing_file_is_used(tmp_path: Path) -> None:
    path = tmp_path / "secret"
    path.write_text(SECRET + "\n", encoding="utf-8")
    assert load_or_create_secret(path, env={}) == SECRET


def test_env_overrides_file_and_creates_nothing(tmp_path: Path) -> None:
    path = tmp_path / "secret"
    assert load_or_create_secret(path, env={"BLUEOS_BT_SECRET": " from-env "}) == "from-env"
    assert not path.exists()


def test_default_env_is_os_environ(tmp_path: Path) -> None:
    with mock.patch.dict(os.environ, {"BLUEOS_BT_SECRET": "os-env"}):
        assert load_or_create_secret(tmp_path / "secret") == "os-env"


def test_missing_file_is_generated_with_private_permissions(tmp_path: Path, logs: LogCapture) -> None:
    path = tmp_path / "config" / "blueos" / "bluetooth-wifi" / "secret"
    generated = load_or_create_secret(path, env={})

    assert path.read_text(encoding="utf-8") == generated + "\n"
    assert mode(path) == 0o600
    for directory in (tmp_path / "config", tmp_path / "config" / "blueos", path.parent):
        assert mode(directory) == 0o700
    assert str(path) in logs.text
    assert generated not in logs.text


def test_generated_secret_is_random_and_strong(tmp_path: Path) -> None:
    first = create_secret(tmp_path / "a")
    second = create_secret(tmp_path / "b")
    assert first != second
    # token_urlsafe(32) encodes 32 random bytes as 43 URL-safe characters.
    assert len(first) == 43
    assert all(c.isalnum() or c in "-_" for c in first)


def test_generated_secret_is_stable_across_restarts(tmp_path: Path) -> None:
    path = tmp_path / "secret"
    assert load_or_create_secret(path, env={}) == load_or_create_secret(path, env={})


def test_existing_directory_permissions_are_kept(tmp_path: Path) -> None:
    tmp_path.chmod(0o755)
    load_or_create_secret(tmp_path / "secret", env={})
    assert mode(tmp_path) == 0o755


def test_empty_file_is_regenerated(tmp_path: Path, logs: LogCapture) -> None:
    path = tmp_path / "secret"
    path.write_text("  \n", encoding="utf-8")
    generated = load_or_create_secret(path, env={})
    assert generated
    assert path.read_text(encoding="utf-8").strip() == generated
    assert "empty" in logs.text
    assert generated not in logs.text


def test_loading_never_logs_the_secret(tmp_path: Path, logs: LogCapture) -> None:
    path = tmp_path / "secret"
    path.write_text(SECRET, encoding="utf-8")
    load_or_create_secret(path, env={})
    load_or_create_secret(path, env={"BLUEOS_BT_SECRET": SECRET})
    assert logs.records
    assert SECRET not in logs.text


def test_unreadable_file_fails_closed(tmp_path: Path) -> None:
    path = tmp_path / "secret"
    path.mkdir()
    with pytest.raises(OSError):
        load_or_create_secret(path, env={})


def test_non_utf8_file_is_not_replaced(tmp_path: Path) -> None:
    path = tmp_path / "secret"
    path.write_bytes(b"\xff\xfe\xfd")
    with pytest.raises(ValueError):
        load_or_create_secret(path, env={})
    assert path.read_bytes() == b"\xff\xfe\xfd"


def test_failed_write_leaves_no_partial_file(tmp_path: Path) -> None:
    path = tmp_path / "secret"
    with mock.patch("bluetooth_wifi.secret.os.replace", side_effect=OSError("disk full")):
        with pytest.raises(OSError):
            create_secret(path)
    assert not list(tmp_path.iterdir())
