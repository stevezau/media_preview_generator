"""A retry's countdown stands still while everything is paused, and a restart during or after the pause keeps it."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from media_preview_generator.jobs import lifecycle, preview_wait
from media_preview_generator.utils import parse_utc

NOW = datetime(2026, 10, 6, 1, 0, tzinfo=UTC)
DUE = NOW + timedelta(seconds=120)


class _Restart(BaseException):
    """The app stops in the middle of the wait."""


class _World:
    """One waiting job on a clock that only sleeping moves."""

    def __init__(self, due_key: str) -> None:
        self.now = NOW
        self.due_key = due_key
        self.job = SimpleNamespace(
            id="j1", kind="previews", config={"is_retry": True, "retry_attempt": 1, "retry_delay": 120}
        )
        self.job.config[due_key] = DUE.isoformat()
        self.settings = SimpleNamespace(processing_paused=False)
        self.saves = 0
        self.jm = MagicMock()
        self.jm.get_job.side_effect = lambda job_id: self.job if job_id == "j1" else None
        self.jm.merge_job_config.side_effect = self._save
        self.jm.is_cancellation_requested.return_value = False

    def _save(self, job_id: str, updates: dict) -> bool:
        self.saves += 1
        self.job.config = {**self.job.config, **updates}
        return True

    def saved_due(self) -> datetime | None:
        return parse_utc(self.job.config[self.due_key])

    def at(self, seconds: float) -> datetime:
        return NOW + timedelta(seconds=seconds)


@pytest.fixture(params=["previews", "other-jobs"])
def world(request, monkeypatch):
    """The preview retry's own wait, and the one Intro & Credits, loudness and voice activity jobs share."""
    is_preview = request.param == "previews"
    world = _World("scheduled_at" if is_preview else "retry_not_before")
    module = preview_wait if is_preview else lifecycle
    plan: dict[float, bool] = {}
    stop_at: list[datetime] = []

    def sleep(seconds: float) -> None:
        world.now += timedelta(seconds=seconds)
        for when in sorted(plan):
            if world.now >= world.at(when):
                world.settings.processing_paused = plan[when]
        if stop_at and world.now >= stop_at[0]:
            raise _Restart

    clock = type("Clock", (datetime,), {"now": classmethod(lambda cls, tz=None: world.now)})
    monkeypatch.setattr(module, "time", SimpleNamespace(sleep=sleep))
    if is_preview:
        monkeypatch.setattr(preview_wait, "datetime", clock)
        monkeypatch.setattr("media_preview_generator.web.settings_manager.get_settings_manager", lambda: world.settings)
        monkeypatch.setattr("media_preview_generator.web.job_gate.get_job_gate", MagicMock())
    else:
        monkeypatch.setattr(lifecycle, "_utcnow", lambda: world.now)
        monkeypatch.setattr(lifecycle, "get_settings_manager", lambda: world.settings)
        monkeypatch.setattr(lifecycle, "get_job_manager", lambda: world.jm)
        monkeypatch.setattr(lifecycle, "get_job_gate", MagicMock())

    def wait(pauses: dict[float, bool], *, restart_at: float | None = None) -> None:
        plan.clear()
        plan.update(pauses)
        stop_at[:] = [world.at(restart_at)] if restart_at is not None else []
        try:
            if is_preview:
                assert preview_wait.wait_before_retry(world.jm, "j1", world.job, None) is False
            else:
                assert lifecycle.wait_for_retry_time("j1", dict(world.job.config), lambda: False) is True
        except _Restart:
            pass

    world.wait = wait
    return world


def test_a_restart_after_the_pause_keeps_the_time_the_pause_added(world):
    world.wait({30: True, 330: False}, restart_at=350)
    world.wait({})
    assert abs(world.now - world.at(120 + 300)) <= timedelta(seconds=5)


def test_a_restart_during_the_pause_keeps_what_was_left_of_the_countdown(world):
    world.wait({30: True}, restart_at=3630)
    left = world.saved_due() - world.now
    assert timedelta(seconds=25) <= left <= timedelta(seconds=95)  # 90 s were left; a minute of pause may be unsaved


def test_a_long_pause_saves_the_time_once_a_minute_not_at_every_look(world):
    world.wait({30: True}, restart_at=3630)
    assert 55 <= world.saves <= 62


def test_a_wait_without_a_pause_ends_at_its_time(world):
    world.wait({})
    assert abs(world.now - DUE) <= timedelta(seconds=2)


def test_a_file_that_joins_during_the_pause_still_moves_the_start(monkeypatch):
    """Only a webhook's job is joined, so only the shared wait has to notice."""
    world = _World("retry_not_before")
    joined = world.at(600)

    def sleep(seconds: float) -> None:
        world.now += timedelta(seconds=seconds)
        world.settings.processing_paused = 10 <= (world.now - NOW).total_seconds() < 200
        if world.now == world.at(100):
            world.job.config = {**world.job.config, "retry_not_before": joined.isoformat()}

    monkeypatch.setattr(lifecycle, "time", SimpleNamespace(sleep=sleep))
    monkeypatch.setattr(lifecycle, "_utcnow", lambda: world.now)
    monkeypatch.setattr(lifecycle, "get_settings_manager", lambda: world.settings)
    monkeypatch.setattr(lifecycle, "get_job_manager", lambda: world.jm)
    monkeypatch.setattr(lifecycle, "get_job_gate", MagicMock())

    assert lifecycle.wait_for_retry_time("j1", dict(world.job.config), lambda: False) is True

    # The joined time, and the 100 s of pause after the join.
    assert abs(world.now - (joined + timedelta(seconds=100))) <= timedelta(seconds=2)
