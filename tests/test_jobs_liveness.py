"""Revive age counts the time the app was running, not the time it was stopped."""

from datetime import UTC, datetime, timedelta

import pytest

from media_preview_generator.web import jobs


@pytest.fixture(autouse=True)
def _no_timer(monkeypatch):
    monkeypatch.setattr(jobs.JobManager, "_start_activity_timer", lambda self: None)


def _stopped_running_job(config_dir, activity):
    """Leave a RUNNING job last active at ``activity`` in the store, as a stop does."""
    first = jobs.JobManager(str(config_dir))
    job = first.create_job()
    first.start_job(job.id)
    job.started_at = (activity - timedelta(hours=5)).isoformat()
    job.config[jobs.LAST_ACTIVE_AT] = activity.isoformat()
    first._persist_job(job)
    first.close()
    return job.id


def _write_alive(config_dir, when):
    (config_dir / "last_alive").write_text(when.isoformat())


def _reopen(config_dir, monkeypatch, now):
    monkeypatch.setattr(jobs, "_now", lambda: now)
    return jobs.JobManager(str(config_dir))


def test_outage_does_not_age_a_pending_job(tmp_path, monkeypatch):
    activity = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    job_id = _stopped_running_job(tmp_path, activity)
    _write_alive(tmp_path, activity + timedelta(minutes=1))
    manager = _reopen(tmp_path, monkeypatch, activity + timedelta(minutes=88))
    try:
        assert [j.id for j in manager.requeue_interrupted_jobs(max_age_minutes=60)] == [job_id]
    finally:
        manager.close()


def test_job_idle_before_stop_beyond_max_age_is_not_revived(tmp_path, monkeypatch):
    activity = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    _stopped_running_job(tmp_path, activity)
    _write_alive(tmp_path, activity + timedelta(minutes=90))
    manager = _reopen(tmp_path, monkeypatch, activity + timedelta(minutes=95))
    try:
        assert manager.requeue_interrupted_jobs(max_age_minutes=60) == []
    finally:
        manager.close()


@pytest.mark.parametrize("content", [None, "not a date"])
def test_missing_liveness_file_falls_back_to_now(tmp_path, monkeypatch, content):
    activity = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    _stopped_running_job(tmp_path, activity)
    (tmp_path / "last_alive").unlink(missing_ok=True)
    if content is not None:
        (tmp_path / "last_alive").write_text(content)
    now = activity + timedelta(minutes=88)
    manager = _reopen(tmp_path, monkeypatch, now)
    try:
        assert manager.previous_alive_at is None
        assert manager.age_reference_now() == now
        assert manager.requeue_interrupted_jobs(max_age_minutes=60) == []
    finally:
        manager.close()


def test_liveness_file_written_on_open_and_by_write_liveness(tmp_path, monkeypatch):
    now = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    manager = _reopen(tmp_path, monkeypatch, now)
    try:
        assert (tmp_path / "last_alive").read_text() == now.isoformat()
        later = now + timedelta(minutes=3)
        monkeypatch.setattr(jobs, "_now", lambda: later)
        manager.write_liveness()
        assert (tmp_path / "last_alive").read_text() == later.isoformat()
        assert manager.previous_alive_at is None
    finally:
        manager.close()


def test_activity_tick_writes_liveness_with_no_running_jobs(tmp_path, monkeypatch):
    now = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    manager = _reopen(tmp_path, monkeypatch, now)
    try:
        later = now + timedelta(minutes=2)
        monkeypatch.setattr(jobs, "_now", lambda: later)
        manager._activity_tick()
        assert (tmp_path / "last_alive").read_text() == later.isoformat()
    finally:
        manager.close()
