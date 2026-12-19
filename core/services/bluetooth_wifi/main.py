#! /usr/bin/env python3
import argparse
import asyncio
import logging
import os
from pathlib import Path
from typing import List, Optional

from bluetooth_wifi.bluez import (
    DEFAULT_ADAPTER,
    RETRY_INTERVAL_S,
    BluetoothWifiPeripheral,
)
from bluetooth_wifi.protocol import CommandHandler
from bluetooth_wifi.secret import (
    DEFAULT_SECRET_FILE,
    ENV_SECRET,
    ENV_SECRET_FILE,
    load_or_create_secret,
)
from bluetooth_wifi.wifi_client import DEFAULT_BASE_URL, ENV_BASE_URL, WifiClient
from commonwealth.utils.logs import InterceptHandler, init_logger
from commonwealth.utils.sentry_config import init_sentry_async
from loguru import logger

SERVICE_NAME = "bluetooth-wifi"
ENV_NAME = "BLUEOS_BT_NAME"
DEFAULT_NAME = "BlueOS-WiFi"


def parse_args(argv: Optional[List[str]] = None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="BlueOS Wi-Fi control over Bluetooth Low Energy")
    parser.add_argument(
        "--wifi-url",
        default=None,
        help=f"Wi-Fi Manager base URL (default: ${ENV_BASE_URL} or {DEFAULT_BASE_URL})",
    )
    parser.add_argument(
        "--secret-file",
        type=Path,
        default=Path(os.environ.get(ENV_SECRET_FILE) or DEFAULT_SECRET_FILE),
        help=f"shared secret file, created if missing (default: ${ENV_SECRET_FILE} or {DEFAULT_SECRET_FILE}); "
        f"${ENV_SECRET} overrides it",
    )
    parser.add_argument(
        "--name",
        default=os.environ.get(ENV_NAME) or DEFAULT_NAME,
        help=f"advertised LocalName (default: ${ENV_NAME} or {DEFAULT_NAME})",
    )
    parser.add_argument(
        "--adapter",
        default=DEFAULT_ADAPTER,
        help=f"HCI adapter (default: {DEFAULT_ADAPTER})",
    )
    parser.add_argument(
        "--allow-unencrypted",
        action="store_true",
        help="DEBUG ONLY: accept command writes over unencrypted (unpaired) links",
    )
    return parser.parse_args(argv)


async def load_secret(path: Path) -> str:
    while True:
        try:
            return load_or_create_secret(path)
        except (OSError, ValueError) as error:
            logger.error(f"Cannot load the shared secret: {error}. Retrying in {RETRY_INTERVAL_S:g}s")
            await asyncio.sleep(RETRY_INTERVAL_S)


async def main() -> None:
    args = parse_args()
    logging.basicConfig(handlers=[InterceptHandler()], level=0)
    init_logger(SERVICE_NAME)
    logger.info("Starting Bluetooth Wi-Fi service")
    await init_sentry_async(SERVICE_NAME)

    if args.allow_unencrypted:
        logger.warning("--allow-unencrypted set: Wi-Fi passwords may be sent over an unencrypted link")

    wifi = WifiClient(args.wifi_url)
    logger.info(f"Using Wi-Fi Manager at {wifi.base_url}")
    try:
        handler = CommandHandler(wifi, await load_secret(args.secret_file))
        peripheral = BluetoothWifiPeripheral(
            handler,
            adapter=args.adapter,
            local_name=args.name,
            allow_unencrypted=args.allow_unencrypted,
        )
        await peripheral.run()
    finally:
        await wifi.close()
        logger.info("Bluetooth Wi-Fi service stopped")


if __name__ == "__main__":
    asyncio.run(main())
