"""A waiting job's countdown stands still while everything is paused, whatever restarts happen meanwhile.

On the real job store: a restart is a new ``JobManager`` on the same folder, revived as start-up does it.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from media_preview_generator.job_kinds import JOB_KIND_INTRO_CREDITS, JOB_KIND_PREVIEWS
from media_preview_generator.jobs import admission, lifecycle, preview_wait
from media_preview_generator.web.job_models import RETRY_HELD_UNTIL, RETRY_WAIT_LEFT
from media_preview_generator.web.jobs import JobManager

NOW = datetime(2026, 10, 6, 1, 0, tzinfo=UTC)
WAIT_S = 120
HOUR = 3600


class _AppStops(BaseException):
    """The app is stopped in the middle of the wait."""


class _World:
    """One waiting retry on a clock that only sleeping moves."""

    def __init__(self, monkeypatch, config_dir, *, preview: bool) -> None:
        self.now = NOW
        self.preview = preview
        self.config_dir = str(config_dir)
        self.jm = JobManager(config_dir=self.config_dir)
        self.pauses: list[tuple[float, float]] = []
        self.stops_at: float | None = None
        self.joins: dict[float, dict] = {}
        self.writes: list[dict] = []
        settings = MagicMock()
        type(settings).processing_paused = property(lambda _s: self.paused)
        config = {"file_paths": ["/m/a.mkv"], "is_retry": True, "retry_attempt": 1, "retry_delay": WAIT_S}
        config["scheduled_at" if preview else "retry_not_before"] = self.at(WAIT_S).isoformat()
        kind = JOB_KIND_PREVIEWS if preview else JOB_KIND_INTRO_CREDITS
        self.job_id = self.jm.create_job(library_name="x", kind=kind, config=config).id

        clock = type("Clock", (datetime,), {"now": classmethod(lambda _cls, _tz=None: self.now)})
        monkeypatch.setattr(lifecycle, "time", SimpleNamespace(sleep=self._sleep))
        monkeypatch.setattr(preview_wait, "time", SimpleNamespace(sleep=self._sleep))
        monkeypatch.setattr(preview_wait, "datetime", clock)
        monkeypatch.setattr(lifecycle, "_utcnow", lambda: self.now)
        monkeypatch.setattr(lifecycle, "get_settings_manager", lambda: settings)
        monkeypatch.setattr(lifecycle, "get_job_manager", lambda: self.jm)
        monkeypatch.setattr(lifecycle, "get_job_gate", MagicMock())
        monkeypatch.setattr("media_preview_generator.web.settings_manager.get_settings_manager", lambda: settings)
        monkeypatch.setattr("media_preview_generator.web.job_gate.get_job_gate", MagicMock())

    @staticmethod
    def at(seconds: float) -> datetime:
        return NOW + timedelta(seconds=seconds)

    @property
    def seconds(self) -> float:
        return (self.now - NOW).total_seconds()

    @property
    def paused(self) -> bool:
        return any(start <= self.seconds < end for start, end in self.pauses)

    @property
    def config(self) -> dict:
        return self.jm.get_job(self.job_id).config

    def _sleep(self, seconds: float) -> None:
        self.now += timedelta(seconds=seconds)
        for when in [when for when in self.joins if when <= self.seconds]:
            assert self.jm.update_job_config_if_pending(self.job_id, self.joins.pop(when))
        if self.stops_at is not None and self.seconds >= self.stops_at:
            raise _AppStops

    def wait(self) -> bool:
        """The runner's wait. True when it ended by itself, False when the job was cancelled."""
        job = self.jm.get_job(self.job_id)
        if self.preview:
            return not preview_wait.wait_before_retry(self.jm, self.job_id, job, None)
        return lifecycle.wait_for_retry_time(self.job_id, dict(job.config), lambda: False)

    def wait_until_the_app_stops(self, at: float) -> None:
        self.stops_at = at
        with pytest.raises(_AppStops):
            self.wait()
        self.stops_at = None

    def restart(self) -> None:
        self.jm = JobManager(config_dir=self.config_dir)
        self.jm.requeue_interrupted_jobs(processing_paused=self.paused)
        assert self.jm.get_job(self.job_id) in self.jm.get_pending_jobs()


@pytest.fixture(params=[True, False], ids=["preview-retry", "other-kinds"])
def world(request, monkeypatch, tmp_path):
    return _World(monkeypatch, tmp_path, preview=request.param)


def _about(seconds: float) -> pytest.approx:
    return pytest.approx(seconds, abs=4)  # a preview's countdown looks every 2 s


def test_without_a_pause_it_ends_at_its_time(world):
    assert world.wait() is True
    assert world.seconds == _about(WAIT_S)


def test_a_pause_adds_its_length(world):
    world.pauses = [(30, 330)]
    assert world.wait() is True
    assert world.seconds == _about(WAIT_S + 300)
    assert RETRY_WAIT_LEFT not in world.config


def test_a_restart_after_the_pause_keeps_what_the_pause_added(world):
    world.pauses = [(30, 330)]
    world.wait_until_the_app_stops(at=350)
    world.restart()
    assert world.wait() is True
    assert world.seconds == _about(WAIT_S + 300)


@pytest.mark.parametrize("restarts", [1, 3])
def test_a_restart_during_a_pause_that_goes_on_for_hours_keeps_what_was_left(world, restarts):
    """A revived job isn't run while everything is paused, so nothing counts until the resume starts it."""
    world.pauses = [(30, 8 * HOUR)]
    world.wait_until_the_app_stops(at=HOUR)
    for _ in range(restarts):
        world.restart()
    world.now = world.at(8 * HOUR)
    assert world.wait() is True
    assert world.seconds == _about(8 * HOUR + WAIT_S - 30)
    assert RETRY_WAIT_LEFT not in world.config


def test_a_second_pause_after_a_restart_stops_it_again(world):
    world.pauses = [(30, HOUR), (HOUR + 40, 2 * HOUR)]
    world.wait_until_the_app_stops(at=600)
    world.restart()
    world.now = world.at(HOUR)
    world.wait_until_the_app_stops(at=HOUR + 100)
    world.restart()
    world.now = world.at(2 * HOUR)
    assert world.wait() is True
    assert world.seconds == _about(2 * HOUR + WAIT_S - 30 - 40)


def test_a_long_pause_is_saved_when_it_starts_and_when_it_ends_only(world, monkeypatch):
    saves = []
    persist = world.jm.merge_job_config
    monkeypatch.setattr(world.jm, "merge_job_config", lambda *a, **kw: saves.append(a[1]) or persist(*a, **kw))
    world.pauses = [(30, HOUR)]
    assert world.wait() is True
    assert len([updates for updates in saves if RETRY_WAIT_LEFT in updates]) == 1
    assert len(saves) <= 3


def test_retry_now_during_the_pause_forgets_what_was_left(world):
    world.pauses = [(30, HOUR)]
    world.joins = {60: {"force_fire_now": True}}
    assert world.wait() is True
    assert world.seconds == _about(60)
    assert RETRY_WAIT_LEFT not in world.config


def test_a_stopped_countdown_holds_back_no_other_job(world, monkeypatch):
    """Its due time is long past while it is paused; until its countdown has run it isn't ready to start."""
    world.pauses = [(30, HOUR)]
    world.wait_until_the_app_stops(at=600)
    world.restart()
    world.now = world.at(HOUR)
    assert admission._policy(world.jm, world.job_id, False)[1] is False


@pytest.fixture
def joinable(monkeypatch, tmp_path):
    return _World(monkeypatch, tmp_path, preview=False)


def test_a_file_that_joins_during_the_pause_moves_the_start_later(joinable):
    joinable.pauses = [(10, 200)]
    joinable.joins = {100: {"retry_not_before": joinable.at(600).isoformat()}}
    assert joinable.wait() is True
    assert joinable.seconds == _about(700)  # the file's 500 s, which the rest of the pause stops too


def test_a_file_that_joins_while_no_runner_waits_is_given_its_time(joinable):
    joinable.pauses = [(10, HOUR)]
    joinable.wait_until_the_app_stops(at=60)
    joinable.restart()
    joinable.now = joinable.at(HOUR - 5)
    joinable.jm.update_job_config_if_pending(joinable.job_id, {"retry_not_before": joinable.at(HOUR + 300).isoformat()})
    joinable.now = joinable.at(HOUR)
    assert joinable.wait() is True
    assert joinable.seconds == _about(HOUR + 300)


def test_a_join_never_shortens_the_wait(joinable):
    joinable.pauses = [(10, 200)]
    joinable.joins = {190: {"retry_not_before": joinable.at(210).isoformat()}}
    assert joinable.wait() is True
    assert joinable.seconds == _about(200 + WAIT_S - 10)
    assert RETRY_HELD_UNTIL in joinable.config
