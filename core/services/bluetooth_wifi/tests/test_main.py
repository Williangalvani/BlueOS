# pylint: disable=redefined-outer-name
import importlib.util
import os
from pathlib import Path
from types import ModuleType
from typing import Optional
from unittest import mock

import pytest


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
    assert args.name is None
    assert args.wifi_url is None
    assert args.adapter == "hci0"
    assert vars(args).keys() == {"name", "wifi_url", "adapter"}


@pytest.mark.parametrize("removed", ["--secret-file", "--allow-unencrypted"])
def test_removed_options_are_rejected(main: ModuleType, removed: str) -> None:
    with pytest.raises(SystemExit):
        main.parse_args([removed])


def test_environment_overrides(main: ModuleType) -> None:
    with mock.patch.dict(os.environ, {"BLUEOS_BT_NAME": "MyBoat"}, clear=True):
        args = main.parse_args([])
    assert args.name == "MyBoat"


def test_cli_overrides_environment(main: ModuleType) -> None:
    argv = ["--name", "Other", "--wifi-url", "http://h:9000/v1.0", "--adapter", "hci1"]
    with mock.patch.dict(os.environ, {"BLUEOS_BT_NAME": "MyBoat"}, clear=True):
        args = main.parse_args(argv)
    assert args.name == "Other"
    assert args.wifi_url == "http://h:9000/v1.0"
    assert args.adapter == "hci1"


def test_default_name_constant(main: ModuleType) -> None:
    assert main.DEFAULT_NAME == "BlueOS-WiFi"


@pytest.mark.parametrize(
    "hostname, override, expected",
    [
        ("blueos", None, "BlueOS-blueos"),
        ("blueos.local", None, "BlueOS-blueos"),
        ("rov-07.lab.example.com", None, "BlueOS-rov-07"),
        ("abcdefghijklm", None, "BlueOS-abcdefghijklm"),
        ("abcdefghijklmn", None, "BlueOS-WiFi"),
        ("abcdefghijklmn.local", None, "BlueOS-WiFi"),
        ("", None, "BlueOS-WiFi"),
        (".local", None, "BlueOS-WiFi"),
        ("blueos", "MyBoat", "MyBoat"),
        ("abcdefghijklmnopqrstuvwxyz", "A-Very-Long-Explicit-Name", "A-Very-Long-Explicit-Name"),
        ("blueos", "", "BlueOS-blueos"),
    ],
)
def test_advertised_name(main: ModuleType, hostname: str, override: Optional[str], expected: str) -> None:
    name = main.advertised_name(hostname, override)
    assert name == expected
    assert override or len(name) <= 20


def test_advertised_name_from_environment(main: ModuleType) -> None:
    with mock.patch.dict(os.environ, {"BLUEOS_BT_NAME": "MyBoat"}, clear=True):
        args = main.parse_args([])
    assert main.advertised_name("blueos", args.name) == "MyBoat"
