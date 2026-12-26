"""Revive age counts the time the app was running, not the time it was stopped."""

import os
import threading
import time
from datetime import UTC, datetime, timedelta

import pytest

from media_preview_generator.utils import parse_utc
from media_preview_generator.web import app as app_mod
from media_preview_generator.web import job_models, jobs


@pytest.fixture(autouse=True)
def _no_timer(monkeypatch):
    monkeypatch.setattr(jobs.JobManager, "_start_activity_timer", lambda self: None)


def _stopped_running_job(config_dir, activity):
    """Leave a RUNNING job last active at ``activity`` in the store, as a stop does."""
    first = jobs.JobManager(str(config_dir))
    job = first.create_job()
    first.start_job(job.id)
    job.started_at = (activity - timedelta(hours=5)).isoformat()
    job.config[job_models.LAST_ACTIVE_AT] = activity.isoformat()
    first._persist_job(job)
    # created_at is fixed when the job is made; back-date it so the test's fake clock isn't before it.
    first._storage._conn.execute("UPDATE jobs SET created_at = ? WHERE id = ?", (job.started_at, job.id))
    first._storage._conn.commit()
    first.close()
    return job.id


def _write_alive(config_dir, when):
    (config_dir / "last_alive").write_text(when.isoformat())


def _reopen(config_dir, monkeypatch, now):
    monkeypatch.setattr(job_models, "utc_now", lambda: now)
    return jobs.JobManager(str(config_dir))


def test_outage_does_not_age_a_running_job(tmp_path, monkeypatch):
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
        monkeypatch.setattr(job_models, "utc_now", lambda: later)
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
        monkeypatch.setattr(job_models, "utc_now", lambda: later)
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


def test_two_threads_writing_liveness_at_once_use_their_own_temp_files(tmp_path, monkeypatch):
    manager = _reopen(tmp_path, monkeypatch, datetime(2026, 1, 1, 12, 0, tzinfo=UTC))
    # Both writers must be alive at the rename: a finished thread's id is reused.
    both_at_rename = threading.Barrier(2, timeout=5)
    sources: list[str] = []
    real_replace = os.replace

    def replace(source, target):
        sources.append(source)
        both_at_rename.wait()
        real_replace(source, target)

    monkeypatch.setattr(jobs.os, "replace", replace)
    try:
        writers = [threading.Thread(target=manager.write_liveness) for _ in range(2)]
        for writer in writers:
            writer.start()
        for writer in writers:
            writer.join()
    finally:
        manager.close()
    assert len(set(sources)) == 2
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
        job.config[job_models.LAST_ACTIVE_AT] = activity.isoformat()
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


@pytest.mark.parametrize(
    ("hours_old_at_stop", "status"),
    [(2, job_models.JobStatus.PENDING), (30, job_models.JobStatus.FAILED)],
    ids=["outage-does-not-age-a-chain", "older-than-a-day-before-the-stop"],
)
def test_the_chain_age_cap_counts_only_time_the_app_was_running(tmp_path, monkeypatch, hours_old_at_stop, status):
    stopped = datetime(2026, 1, 20, 12, 0, tzinfo=UTC)
    began = (stopped - timedelta(hours=hours_old_at_stop)).isoformat()
    first = jobs.JobManager(str(tmp_path))
    chain = first.create_job(config={"is_retry_chain": True, "retry_started_at": began})
    retry = first.create_job(config={"is_retry": True, "parent_job_id": chain.id, "retry_attempt": 1})
    for job in (chain, retry):
        # The newest saved activity moves the age reference forward, so both rows predate the stop.
        job.created_at = began
        first._persist_job(job)
        first._storage._conn.execute("UPDATE jobs SET created_at = ? WHERE id = ?", (began, job.id))
        first._storage._conn.commit()
    first.close()
    _write_alive(tmp_path, stopped)
    manager = _reopen(tmp_path, monkeypatch, stopped + timedelta(days=3))
    monkeypatch.setattr(app_mod, "get_job_manager", lambda: manager)
    try:
        app_mod._resume_interrupted_retry_chains_on_startup()

        judged = manager.get_job(chain.id)
        assert judged.status is status
        assert (">24h" in (judged.error or "")) is (status is job_models.JobStatus.FAILED)
    finally:
        manager.close()


def test_leave_for_revive_keeps_a_running_job_revivable_and_logs_why(tmp_path):
    manager = jobs.JobManager(str(tmp_path))
    job = manager.create_job()
    manager.start_job(job.id)
    manager.leave_for_revive(job.id)
    assert manager.get_job(job.id).status is job_models.JobStatus.RUNNING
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
    assert manager.get_job(job.id).status is job_models.JobStatus.COMPLETED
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
    created = parse_utc(pending.created_at)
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
