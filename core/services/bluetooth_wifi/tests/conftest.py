from typing import Iterator

import pytest
from loguru import logger
from tests.helpers import LogCapture


@pytest.fixture
def logs() -> Iterator[LogCapture]:
    capture = LogCapture()
    handler_id = logger.add(capture.records.append, level="DEBUG", format="{message}")
    yield capture
    logger.remove(handler_id)
