import contextlib
import os
import secrets
import tempfile
from pathlib import Path
from typing import Mapping, Optional

from loguru import logger

DEFAULT_SECRET_FILE = Path("/root/.config/blueos/bluetooth-wifi/secret")
ENV_SECRET = "BLUEOS_BT_SECRET"
ENV_SECRET_FILE = "BLUEOS_BT_SECRET_FILE"
SECRET_BYTES = 32


def load_or_create_secret(path: Path, env: Optional[Mapping[str, str]] = None) -> str:
    """Return the shared secret from ``BLUEOS_BT_SECRET`` or ``path``, generating ``path`` if needed.

    A missing or empty file gets a new random secret. A file that exists but cannot be read raises,
    so a misconfiguration never silently replaces a secret that phones already know.
    """
    env = os.environ if env is None else env
    value = env.get(ENV_SECRET, "").strip()
    if value:
        logger.info(f"Using shared secret from ${ENV_SECRET}")
        return value

    try:
        value = path.read_text(encoding="utf-8").strip()
    except FileNotFoundError:
        return create_secret(path)
    except UnicodeDecodeError:
        raise ValueError(f"secret file {path} is not valid UTF-8") from None
    if not value:
        logger.warning(f"Secret file {path} is empty, generating a new one")
        return create_secret(path)
    logger.info(f"Loaded shared secret from {path}")
    return value


def create_secret(path: Path) -> str:
    secret = secrets.token_urlsafe(SECRET_BYTES)
    for directory in reversed([path.parent, *path.parent.parents]):
        if not directory.exists():
            directory.mkdir(mode=0o700, exist_ok=True)

    # mkstemp creates the file with 0o600, and the rename makes the secret appear complete or not at all.
    fd, temporary = tempfile.mkstemp(dir=path.parent, prefix=f".{path.name}.")
    try:
        with os.fdopen(fd, "w", encoding="utf-8") as file:
            file.write(secret + "\n")
            file.flush()
            os.fsync(file.fileno())
        os.chmod(temporary, 0o600)
        os.replace(temporary, path)
    except BaseException:
        with contextlib.suppress(FileNotFoundError):
            os.unlink(temporary)
        raise
    logger.info(f"Generated a new shared secret at {path}")
    return secret
