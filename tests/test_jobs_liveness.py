"""Revive age counts the time the app was running, not the time it was stopped."""

import os
import time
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
    # created_at is fixed when the job is made; back-date it so the test's fake clock isn't before it.
    first._storage._conn.execute("UPDATE jobs SET created_at = ? WHERE id = ?", (job.started_at, job.id))
    first._storage._conn.commit()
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


def test_garbage_liveness_file_does_not_stop_startup(tmp_path, monkeypatch):
    (tmp_path / "last_alive").write_bytes(b"\xff\xfe\x80")
    now = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    manager = _reopen(tmp_path, monkeypatch, now)
    try:
        assert manager.previous_alive_at is None
        assert manager.age_reference_now() == now
    finally:
        manager.close()


def test_liveness_write_leaves_no_temp_file_and_uses_a_unique_name(tmp_path, monkeypatch):
    now = datetime(2026, 1, 1, 12, 0, tzinfo=UTC)
    manager = _reopen(tmp_path, monkeypatch, now)
    opened = []
    real_open = open

    def spy(path, *args, **kwargs):
        opened.append(str(path))
        return real_open(path, *args, **kwargs)

    monkeypatch.setattr("builtins.open", spy)
    try:
        manager.write_liveness()
    finally:
        manager.close()
    temps = [p for p in opened if p.startswith(str(tmp_path / "last_alive"))]
    assert temps and all(p != str(tmp_path / "last_alive.tmp") for p in temps)
    assert sorted(p.name for p in tmp_path.iterdir() if p.name.startswith("last_alive")) == ["last_alive"]


def test_activity_tick_writes_liveness_outside_the_manager_lock(tmp_path, monkeypatch):
    manager = _reopen(tmp_path, monkeypatch, datetime(2026, 1, 1, 12, 0, tzinfo=UTC))
    held = []
    monkeypatch.setattr(manager, "write_liveness", lambda: held.append(manager._lock._is_owned()))
    try:
        manager._activity_tick()
    finally:
        manager.close()
    assert held == [False]


def test_stale_liveness_file_does_not_revive_jobs_beyond_max_age(tmp_path, monkeypatch):
    newest = datetime(2026, 1, 20, 12, 0, tzinfo=UTC)
    first = jobs.JobManager(str(tmp_path))
    old, new = first.create_job(), first.create_job()
    for job, activity in ((old, newest - timedelta(hours=10)), (new, newest)):
        first.start_job(job.id)
        job.started_at = (activity - timedelta(hours=5)).isoformat()
        job.config[jobs.LAST_ACTIVE_AT] = activity.isoformat()
        first._persist_job(job)
        first._storage._conn.execute("UPDATE jobs SET created_at = ? WHERE id = ?", (job.started_at, job.id))
        first._storage._conn.commit()
    first.close()
    old_id, new_id = old.id, new.id
    _write_alive(tmp_path, newest - timedelta(days=28))
    manager = _reopen(tmp_path, monkeypatch, newest + timedelta(days=1))
    try:
        assert manager.age_reference_now() == newest
        assert [j.id for j in manager.requeue_interrupted_jobs(max_age_minutes=60)] == [new_id]
        assert old_id != new_id
    finally:
        manager.close()


def test_stale_liveness_file_still_applies_the_chain_age_cap(tmp_path, monkeypatch):
    newest = datetime(2026, 1, 20, 12, 0, tzinfo=UTC)
    _stopped_running_job(tmp_path, newest)
    _write_alive(tmp_path, newest - timedelta(days=28))
    manager = _reopen(tmp_path, monkeypatch, newest + timedelta(days=3))
    try:
        chain_started = newest - timedelta(hours=30)
        assert manager.age_reference_now() - chain_started > timedelta(hours=24)
    finally:
        manager.close()


def test_close_cancels_the_activity_timer(tmp_path, monkeypatch):
    monkeypatch.undo()
    manager = jobs.JobManager(str(tmp_path))
    timer = manager._activity_timer
    assert timer is not None
    manager.close()
    assert manager._activity_timer is None
    assert timer.finished.is_set()
    assert not timer.is_alive() or timer.finished.is_set()


def test_leave_for_revive_keeps_a_running_job_revivable_and_logs_why(tmp_path):
    manager = jobs.JobManager(str(tmp_path))
    job = manager.create_job()
    manager.start_job(job.id)
    manager.leave_for_revive(job.id)
    assert manager.get_job(job.id).status is jobs.JobStatus.RUNNING
    assert any("app is stopping" in line for line in manager.get_logs(job.id))
    manager.close()
    restored = jobs.JobManager(str(tmp_path))
    try:
        assert [j.id for j in restored.requeue_interrupted_jobs()] == [job.id]
    finally:
        restored.close()


def test_leave_for_revive_ignores_a_finished_job(tmp_path):
    manager = jobs.JobManager(str(tmp_path))
    job = manager.create_job()
    manager.start_job(job.id)
    manager.complete_job(job.id)
    manager.leave_for_revive(job.id)
    assert manager.get_job(job.id).status is jobs.JobStatus.COMPLETED
    manager.close()


def test_retry_slot_yields_only_the_live_retry_of_that_parent_and_attempt(tmp_path):
    manager = jobs.JobManager(str(tmp_path))
    try:
        retry = manager.create_job(config={"is_retry": True, "parent_job_id": "p1", "retry_attempt": 2})
        done = manager.create_job(config={"is_retry": True, "parent_job_id": "p1", "retry_attempt": 3})
        manager.start_job(done.id)
        manager.complete_job(done.id)
        for parent, attempt, expected in [("p1", 2, retry.id), ("p1", 1, None), ("p1", 3, None), ("other", 2, None)]:
            with manager.retry_slot(parent, attempt) as existing:
                assert (existing.id if existing else None) == expected
    finally:
        manager.close()


def test_a_pending_job_created_after_a_stale_liveness_file_moves_the_age_reference(tmp_path, monkeypatch):
    first = jobs.JobManager(str(tmp_path))
    pending = first.create_job()
    first.close()
    created = jobs._parse_utc(pending.created_at)
    _write_alive(tmp_path, created - timedelta(days=28))
    manager = _reopen(tmp_path, monkeypatch, created + timedelta(days=3))
    try:
        assert manager.age_reference_now() >= created
    finally:
        manager.close()


def test_startup_removes_old_liveness_temp_files_only(tmp_path):
    old_tmp = tmp_path / "last_alive.123.456.tmp"
    new_tmp = tmp_path / "last_alive.789.1.tmp"
    other = tmp_path / "other.tmp"
    for f in (old_tmp, new_tmp, other):
        f.write_text("x")
    long_ago = time.time() - 3600
    os.utime(old_tmp, (long_ago, long_ago))
    os.utime(other, (long_ago, long_ago))
    manager = jobs.JobManager(str(tmp_path))
    manager.close()
    assert not old_tmp.exists()
    assert new_tmp.exists()
    assert other.exists()


def test_retry_slot_lets_only_one_of_two_racing_threads_create_the_retry(tmp_path):
    import threading

    manager = jobs.JobManager(str(tmp_path))
    created: list[str] = []
    problems: list[str] = []
    first_in_slot = threading.Event()
    second_started = threading.Event()
    second_in_slot = threading.Event()

    def first() -> None:
        with manager.retry_slot("p1", 2) as existing:
            first_in_slot.set()
            second_started.wait(timeout=5)
            # The second thread is about to ask for the slot; while this one holds it, it must not get in.
            if second_in_slot.wait(timeout=0.5):
                problems.append("the second thread entered while the first held the slot")
            if existing is not None:
                problems.append("the first thread saw a retry that did not exist")
            job = manager.create_job(config={"is_retry": True, "parent_job_id": "p1", "retry_attempt": 2})
            created.append(job.id)

    def second() -> None:
        first_in_slot.wait(timeout=5)
        second_started.set()
        with manager.retry_slot("p1", 2) as existing:
            second_in_slot.set()
            if existing is not None:
                return
            job = manager.create_job(config={"is_retry": True, "parent_job_id": "p1", "retry_attempt": 2})
            created.append(job.id)

    try:
        threads = [threading.Thread(target=first), threading.Thread(target=second)]
        for t in threads:
            t.start()
        for t in threads:
            t.join()
        assert problems == []
        assert len(created) == 1
        with manager.retry_slot("p1", 2) as existing:
            assert existing.id == created[0]
    finally:
        manager.close()
