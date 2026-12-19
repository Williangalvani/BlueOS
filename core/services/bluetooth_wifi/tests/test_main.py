# pylint: disable=redefined-outer-name
import importlib.util
import os
from pathlib import Path
from types import ModuleType
from typing import List
from unittest import mock

import pytest
from bluetooth_wifi.secret import DEFAULT_SECRET_FILE


@pytest.fixture(scope="module")
def main() -> ModuleType:
    # Loaded by path: other services also have a top-level "main" module.
    spec = importlib.util.spec_from_file_location("bluetooth_wifi_main", Path(__file__).parents[1] / "main.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def test_defaults(main: ModuleType) -> None:
    with mock.patch.dict(os.environ, {}, clear=True):
        args = main.parse_args([])
    assert args.name == "BlueOS-WiFi"
    assert args.secret_file == DEFAULT_SECRET_FILE
    assert args.wifi_url is None
    assert args.adapter == "hci0"
    assert not args.allow_unencrypted


def test_environment_overrides(main: ModuleType) -> None:
    env = {"BLUEOS_BT_NAME": "MyBoat", "BLUEOS_BT_SECRET_FILE": "/tmp/bt-secret"}
    with mock.patch.dict(os.environ, env, clear=True):
        args = main.parse_args([])
    assert args.name == "MyBoat"
    assert args.secret_file == Path("/tmp/bt-secret")


def test_cli_overrides_environment(main: ModuleType) -> None:
    env = {"BLUEOS_BT_NAME": "MyBoat", "BLUEOS_BT_SECRET_FILE": "/tmp/bt-secret"}
    argv = [
        "--name",
        "Other",
        "--secret-file",
        "/tmp/other",
        "--wifi-url",
        "http://h:9000/v1.0",
        "--adapter",
        "hci1",
    ]
    with mock.patch.dict(os.environ, env, clear=True):
        args = main.parse_args(argv)
    assert args.name == "Other"
    assert args.secret_file == Path("/tmp/other")
    assert args.wifi_url == "http://h:9000/v1.0"
    assert args.adapter == "hci1"


@pytest.mark.asyncio
async def test_load_secret_retries_instead_of_crashing(main: ModuleType, tmp_path: Path) -> None:
    path = tmp_path / "secret"
    path.mkdir()
    attempts: List[float] = []

    async def no_sleep(seconds: float) -> None:
        attempts.append(seconds)
        if len(attempts) == 2:
            path.rmdir()

    with mock.patch.object(main.asyncio, "sleep", no_sleep), mock.patch.dict(os.environ, {}, clear=True):
        secret = await main.load_secret(path)
    assert len(attempts) == 2
    assert path.read_text(encoding="utf-8").strip() == secret
