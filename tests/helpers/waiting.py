"""Waiting for another thread or process to get somewhere."""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import TypeVar

T = TypeVar("T")


def wait_for(predicate: Callable[[], T], *, timeout: float = 10.0, what: str | Callable[[], str] = "") -> T:
    """Poll ``predicate`` until it is truthy and return that value.

    It is checked once more after the deadline, so a sleep that overshoots it on a busy host can't fail a test.

    Args:
        predicate: The condition.
        timeout: Seconds to wait; a test that passes never waits them out.
        what: What is being waited for, named in the failure. A callable is read at the timeout.

    Raises:
        AssertionError: ``predicate`` never became truthy.
    """
    deadline = time.monotonic() + timeout
    while True:
        expired = time.monotonic() >= deadline
        value = predicate()
        if value:
            return value
        if expired:
            raise AssertionError(f"Timed out after {timeout}s waiting for {what() if callable(what) else what}")
        time.sleep(0.01)
