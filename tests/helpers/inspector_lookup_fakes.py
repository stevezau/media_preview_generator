"""A fake pool and clock for the Inspector's server lookups, so a test of their shared wait needs no real time."""

from __future__ import annotations

from collections.abc import Callable
from types import SimpleNamespace
from typing import Any

import pytest

from media_preview_generator.inspector import lookups


class _Lookup:
    """A lookup whose server answers after ``delay`` seconds of the fake clock; None never answers."""

    def __init__(self, answer: Callable[[], Any], delay: float | None) -> None:
        self.result = answer
        self.delay = delay

    def cancel(self) -> bool:
        return False

    def done(self) -> bool:
        return False


def fake_lookups(monkeypatch: pytest.MonkeyPatch, answers_after: list[float | None]) -> list[float]:
    """Make the lookups, in the order they are submitted, answer after ``answers_after`` seconds.

    Returns:
        The timeout each lookup was waited for, filled in as they are waited for.
    """
    now = [100.0]
    waited: list[float] = []
    delays = iter(answers_after)

    def submit(ask: Callable[..., Any], *args: Any) -> _Lookup:
        return _Lookup(lambda: ask(*args), next(delays))

    def wait(futures: list[_Lookup], timeout: float) -> SimpleNamespace:
        [lookup] = futures
        waited.append(timeout)
        answered = lookup.delay is not None and lookup.delay <= timeout
        now[0] += lookup.delay if answered else timeout
        return SimpleNamespace(done={lookup} if answered else set())

    # The module's own names only: patching time.monotonic itself would move every thread's clock.
    monkeypatch.setattr(lookups, "_POOL", SimpleNamespace(submit=submit))
    monkeypatch.setattr(lookups, "wait", wait)
    monkeypatch.setattr(lookups, "time", SimpleNamespace(monotonic=lambda: now[0]))
    return waited
