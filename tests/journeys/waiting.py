"""Waiting on the job threads: poll for a condition, and shorten only the job runner's own sleeps."""

from __future__ import annotations

import sys
import time
from collections.abc import Callable

_JOB_RUNNER = "media_preview_generator.web.routes.job_runner"


def wait_for(predicate: Callable[[], object], *, timeout: float = 10.0, what: str | Callable[[], str] = "") -> None:
    """Poll until ``predicate`` is truthy. Raises ``AssertionError`` naming ``what`` when it never is."""
    deadline = time.monotonic() + timeout
    while not predicate():
        if time.monotonic() >= deadline:
            raise AssertionError(f"Timed out after {timeout}s waiting for {what() if callable(what) else what}")
        time.sleep(0.02)


def patch_job_runner_sleep(monkeypatch, replacement: Callable[[float, Callable[[float], None]], None]) -> None:
    """Send ``time.sleep`` calls made from job_runner to ``replacement(seconds, real_sleep)``.

    ``time.sleep`` is one function for the whole process, so timers and polling elsewhere must keep real time.
    """
    real_sleep = time.sleep

    def sleep(seconds: float) -> None:
        if sys._getframe(1).f_globals.get("__name__") == _JOB_RUNNER:
            replacement(seconds, real_sleep)
        else:
            real_sleep(seconds)

    monkeypatch.setattr(time, "sleep", sleep)
