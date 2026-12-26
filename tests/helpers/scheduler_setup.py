"""A logged-error catcher and schedule setups shared by the scheduler tests."""

from collections.abc import Iterator
from contextlib import contextmanager

from loguru import logger

# Imported before any test patches ``web.jobs.get_job_manager``: both bind it at import time, and a first import under
# that patch would keep the fake for every later test in the worker.


@contextmanager
def _logged_errors() -> Iterator[list[str]]:
    """The ERROR lines logged inside the block."""
    errors: list[str] = []
    sink = logger.add(lambda message: errors.append(message.record["message"]), level="ERROR", format="{message}")
    try:
        yield errors
    finally:
        logger.remove(sink)
