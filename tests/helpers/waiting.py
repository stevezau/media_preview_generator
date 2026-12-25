"""The one poll loop tests use to wait on another thread or process."""

from __future__ import annotations

import time
from collections.abc import Callable


def became_true(predicate: Callable[[], object], *, timeout: float, interval: float) -> bool:
    """Poll ``predicate`` every ``interval`` seconds until it is truthy or ``timeout`` passes.

    It is checked once more at the deadline, so a sleep that overshoots it on a busy host can't fail a test.

    Returns:
        Whether it became truthy.
    """
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if predicate():
            return True
        time.sleep(interval)
    return bool(predicate())


def wait_for(predicate: Callable[[], object], *, timeout: float = 10.0, what: str | Callable[[], str] = "") -> None:
    """Poll until ``predicate`` is truthy. Raises ``AssertionError`` naming ``what`` when it never is."""
    if not became_true(predicate, timeout=timeout, interval=0.02):
        raise AssertionError(f"Timed out after {timeout}s waiting for {what() if callable(what) else what}")
