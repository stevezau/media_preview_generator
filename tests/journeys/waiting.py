"""Shortening only the job runner's own sleeps; to wait for a condition use ``tests.helpers.waiting``."""

from __future__ import annotations

import sys
import time
from collections.abc import Callable

from tests.helpers.waiting import wait_for

__all__ = ["patch_job_runner_sleep", "wait_for"]

_JOB_RUNNER = "media_preview_generator.web.routes.job_runner"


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
