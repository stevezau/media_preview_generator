"""A clock a test moves by hand, for ``file_waits.another_job_wait``'s delay before it gives a file up."""

from __future__ import annotations

import functools
from types import ModuleType

import pytest

from media_preview_generator.processing.file_waits import another_job_wait


class FakeClock:
    def __init__(self) -> None:
        self.now = 1_000.0
        # How often the time was asked for: a wait only asks on a look that finds the holder paused and its job not.
        self.looks = 0

    def __call__(self) -> float:
        self.looks += 1
        return self.now

    def advance(self, seconds: float) -> None:
        self.now += seconds


def patch_wait_clock(monkeypatch: pytest.MonkeyPatch, module: ModuleType) -> FakeClock:
    """Give the waits ``module`` makes a :class:`FakeClock`."""
    clock = FakeClock()
    monkeypatch.setattr(module, "another_job_wait", functools.partial(another_job_wait, clock=clock))
    return clock
