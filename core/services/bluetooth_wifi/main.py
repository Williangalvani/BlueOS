#! /usr/bin/env python3
import argparse
import asyncio
import logging
import os
import socket
from typing import List, Optional

from bluetooth_wifi.bluez import DEFAULT_ADAPTER, BluetoothWifiPeripheral
from bluetooth_wifi.protocol import CommandHandler
from bluetooth_wifi.system_status import SystemProbe
from bluetooth_wifi.wifi_client import DEFAULT_BASE_URL, ENV_BASE_URL, WifiClient
from commonwealth.utils.logs import InterceptHandler, init_logger
from commonwealth.utils.sentry_config import init_sentry_async
from loguru import logger

SERVICE_NAME = "bluetooth-wifi"
ENV_NAME = "BLUEOS_BT_NAME"
DEFAULT_NAME = "BlueOS-WiFi"
NAME_PREFIX = "BlueOS-"
MAX_NAME_CHARS = 20


def advertised_name(hostname: str, override: Optional[str] = None) -> str:
    """Return the LocalName: the explicit override, else "BlueOS-<short hostname>" when short enough."""
    if override:
        return override
    name = NAME_PREFIX + hostname.split(".", 1)[0].strip()
    if name == NAME_PREFIX or len(name) > MAX_NAME_CHARS:
        return DEFAULT_NAME
    return name


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="BlueOS Wi-Fi control over Bluetooth Low Energy")
    parser.add_argument(
        "--wifi-url",
        default=None,
        help=f"Wi-Fi Manager base URL (default: ${ENV_BASE_URL} or {DEFAULT_BASE_URL})",
    )
    parser.add_argument(
        "--name",
        default=os.environ.get(ENV_NAME) or None,
        help=f"advertised LocalName (default: ${ENV_NAME}, else {NAME_PREFIX}<hostname> if it fits in "
        f"{MAX_NAME_CHARS} characters, else {DEFAULT_NAME})",
    )
    parser.add_argument(
        "--adapter",
        default=DEFAULT_ADAPTER,
        help=f"HCI adapter (default: {DEFAULT_ADAPTER})",
    )
    return parser.parse_args(argv)


async def main() -> None:
    args = parse_args()
    logging.basicConfig(handlers=[InterceptHandler()], level=0)
    init_logger(SERVICE_NAME)
    logger.info("Starting Bluetooth Wi-Fi service")
    await init_sentry_async(SERVICE_NAME)

    wifi = WifiClient(args.wifi_url)
    system = SystemProbe()
    logger.info(f"Using Wi-Fi Manager at {wifi.base_url}")
    try:
        peripheral = BluetoothWifiPeripheral(
            CommandHandler(wifi, system),
            adapter=args.adapter,
            local_name=advertised_name(socket.gethostname(), args.name),
        )
        await peripheral.run()
    finally:
        await wifi.close()
        await system.close()
        logger.info("Bluetooth Wi-Fi service stopped")


if __name__ == "__main__":
    asyncio.run(main())
