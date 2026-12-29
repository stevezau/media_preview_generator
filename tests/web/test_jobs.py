"""
Tests for JobManager file-backed job logs, retention, and cleanup.

Covers: log persistence to disk, reading logs from file after "restart",
retention message when file was cleared, time-based _enforce_log_retention,
periodic retention timer, and deletion of log files when jobs are deleted
or cleared.
"""

import logging
import os
import sqlite3
import threading
import time
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import patch

import pytest

from media_preview_generator.job_kinds import JOB_KIND_PREVIEWS, JOB_KINDS
from media_preview_generator.jobs.checkpoints import write_checkpoint
from media_preview_generator.web.job_logs import LOG_RETENTION_CLEARED_MESSAGE
from media_preview_generator.web.job_models import Job, JobProgress, JobStatus
from media_preview_generator.web.jobs import JobManager
from tests.helpers.job_history import keep_history_days
from tests.helpers.waiting import wait_for


@pytest.fixture
def config_dir(tmp_path):
    """Temporary config directory for job logs."""
    return str(tmp_path / "config")


@pytest.fixture
def utc_plus_10():
    """The process's local time zone is UTC+10 (a POSIX rule, so no zoneinfo files are needed)."""
    with pytest.MonkeyPatch.context() as patch:
        patch.setenv("TZ", "AEST-10")
        time.tzset()
        yield
    time.tzset()


class TestJobProgressSchemaTolerance:
    """A job persisted under a different progress schema must still load.
    Regression: removing the ``reused_outputs`` field crash-looped app boot
    because rows written by the prior image carried it and ``JobProgress(**data)``
    raised TypeError on the stale kwarg — taking down the whole JobManager."""

    def test_unknown_progress_keys_are_dropped_not_raised(self):
        job = Job(
            id="j1",
            library_name="X",
            progress={"percent": 50.0, "reused_outputs": 9, "eta": "legacy"},
        )
        assert isinstance(job.progress, JobProgress)
        assert job.progress.percent == 50.0
        assert not hasattr(job.progress, "reused_outputs")
        assert not hasattr(job.progress, "eta")


class TestJobLogPersistence:
    """File-backed job log persistence and retrieval."""

    def test_add_log_writes_to_file(self, config_dir):
        """add_log appends to both in-memory deque and to job log file."""
        os.makedirs(config_dir, exist_ok=True)
        jm = JobManager(config_dir=config_dir)
        job = jm.create_job(library_name="Test")
        jm.start_job(job.id)

        jm.add_log(job.id, "INFO - first line")
        jm.add_log(job.id, "WARNING - second line")

        log_path = os.path.join(config_dir, "logs", "jobs", f"{job.id}.log")
        assert os.path.isfile(log_path)
        with open(log_path) as f:
            content = f.read()
        assert "first line" in content
        assert "second line" in content
        assert content.count("\n") == 2

    def test_a_log_line_carries_the_containers_local_time_like_app_log(self, config_dir, utc_plus_10):
        from media_preview_generator.web import job_models

        class FixedClock(datetime):
            @classmethod
            def now(cls, tz=None):
                moment = datetime(2026, 9, 24, 0, 5, 7, tzinfo=UTC)
                return moment if tz is not None else moment.astimezone().replace(tzinfo=None)

        os.makedirs(config_dir, exist_ok=True)
        jm = JobManager(config_dir=config_dir)
        job = jm.create_job(library_name="Test")
        with patch.object(job_models, "datetime", FixedClock):
            jm.add_log(job.id, "INFO - Intro & Credits job started")
        assert jm.get_logs(job.id) == ["[2026-09-24 10:05:07] INFO - Intro & Credits job started"]

    @pytest.mark.parametrize(
        "moment",
        [datetime(2026, 9, 24, 23, 59, 59, tzinfo=UTC), datetime(2026, 9, 24, 23, 59, 59)],
        ids=["aware", "naive-read-as-utc"],
    )
    def test_log_clock_turns_a_stored_utc_time_into_local_time(self, utc_plus_10, moment):
        from media_preview_generator.web.job_models import log_clock

        assert log_clock(moment) == "2026-09-25 09:59:59"

    def test_get_logs_reads_from_file_after_restart(self, config_dir):
        """get_logs returns file content when in-memory cache is empty (e.g. after restart)."""
        os.makedirs(config_dir, exist_ok=True)
        jm1 = JobManager(config_dir=config_dir)
        job = jm1.create_job(library_name="Test")
        jm1.start_job(job.id)
        jm1.add_log(job.id, "INFO - persisted line")

        # Simulate restart: new JobManager, same config_dir. In-memory _job_logs is empty.
        jm2 = JobManager(config_dir=config_dir)
        logs = jm2.get_logs(job.id)
        assert len(logs) == 1
        assert "persisted line" in logs[0]

    def test_get_logs_returns_retention_message_when_file_missing_but_job_exists(self, config_dir):
        """get_logs returns retention message when log file is gone but job still in jobs.db."""
        os.makedirs(config_dir, exist_ok=True)
        jm = JobManager(config_dir=config_dir)
        job = jm.create_job(library_name="Test")
        jm.complete_job(job.id)
        logs = jm.get_logs(job.id)
        assert logs == [LOG_RETENTION_CLEARED_MESSAGE]

    def test_get_logs_returns_empty_when_job_does_not_exist(self, config_dir):
        """get_logs returns [] when job_id is unknown."""
        os.makedirs(config_dir, exist_ok=True)
        jm = JobManager(config_dir=config_dir)
        logs = jm.get_logs("nonexistent-job-id")
        assert logs == []


class TestLogRetentionEnforcement:
    """_enforce_log_retention removes jobs + log files older than job_history_days."""

    @pytest.mark.parametrize("days", [7, 90])
    def test_enforce_retention_removes_jobs_older_than_the_saved_days(self, config_dir, days):
        """A terminal job past ``job_history_days`` goes, with its log file; one inside it stays."""
        jm = JobManager(config_dir=config_dir)
        jobs = {}
        for name, age in (("expired", days + 1), ("recent", days - 1)):
            job = jobs[name] = jm.create_job(library_name=name)
            jm.start_job(job.id)
            jm.add_log(job.id, "INFO - test")
            jm.complete_job(job.id)
            jm._jobs[job.id].completed_at = (datetime.now(UTC) - timedelta(days=age)).isoformat()
            jm._persist_job(jm._jobs[job.id])

        with keep_history_days(days):
            jm._enforce_log_retention()

        logs = os.path.join(config_dir, "logs", "jobs")
        assert jm.get_job(jobs["expired"].id) is None
        assert not os.path.isfile(os.path.join(logs, f"{jobs['expired'].id}.log"))
        assert jm.get_job(jobs["recent"].id) is not None
        assert os.path.isfile(os.path.join(logs, f"{jobs['recent'].id}.log"))

    def test_a_hand_edited_boolean_doesnt_cut_the_history_to_one_day(self, config_dir):
        jm = JobManager(config_dir=config_dir)
        job = jm.create_job(library_name="Two days old")
        jm.complete_job(job.id)
        jm._jobs[job.id].completed_at = (datetime.now(UTC) - timedelta(days=2)).isoformat()

        with keep_history_days(True):
            jm._enforce_log_retention()

        assert jm.get_job(job.id) is not None

    def test_enforce_retention_keeps_30_days_when_the_settings_cannot_be_read(self, config_dir):
        jm = JobManager(config_dir=config_dir)
        jobs = {}
        for name, age in (("expired", 31), ("recent", 29)):
            job = jobs[name] = jm.create_job(library_name=name)
            jm.complete_job(job.id)
            jm._jobs[job.id].completed_at = (datetime.now(UTC) - timedelta(days=age)).isoformat()

        with patch(
            "media_preview_generator.web.settings_manager.get_settings_manager", side_effect=OSError("unreadable")
        ):
            jm._enforce_log_retention()

        assert jm.get_job(jobs["expired"].id) is None
        assert jm.get_job(jobs["recent"].id) is not None

    def test_enforce_retention_keeps_running_jobs(self, config_dir):
        """Running jobs are never removed by retention regardless of age."""
        os.makedirs(config_dir, exist_ok=True)
        jm = JobManager(config_dir=config_dir)
        job = jm.create_job(library_name="Running")
        jm.start_job(job.id)
        jm.add_log(job.id, "INFO - test")

        # Backdate created_at to 90 days ago
        old_time = (datetime.now(UTC) - timedelta(days=90)).isoformat()
        jm._jobs[job.id].created_at = old_time

        with keep_history_days(30):
            jm._enforce_log_retention()

        assert jm.get_job(job.id) is not None

    def test_enforce_retention_removes_orphaned_log_files(self, config_dir):
        """Log files with no matching job entry are cleaned up."""
        log_dir = os.path.join(config_dir, "logs", "jobs")
        os.makedirs(log_dir, exist_ok=True)
        orphan_path = os.path.join(log_dir, "no-such-job-id.log")
        with open(orphan_path, "w") as f:
            f.write("orphaned\n")

        jm = JobManager(config_dir=config_dir)
        with keep_history_days(30):
            jm._enforce_log_retention()

        assert not os.path.isfile(orphan_path)


class _ScanCountingDict(dict):
    """The job table, counting every pass made over it, however the pass is written."""

    scans = 0

    def __iter__(self):
        self.scans += 1
        return super().__iter__()

    def keys(self):
        self.scans += 1
        return super().keys()

    def items(self):
        self.scans += 1
        return super().items()

    def values(self):
        self.scans += 1
        return super().values()


class TestLogFileCleanup:
    """Log files are removed when jobs are deleted or cleared."""

    def test_delete_job_removes_log_file(self, config_dir):
        """delete_job removes the job's log file from disk."""
        os.makedirs(config_dir, exist_ok=True)
        jm = JobManager(config_dir=config_dir)
        job = jm.create_job(library_name="Test")
        jm.start_job(job.id)
        jm.add_log(job.id, "INFO - test")
        jm.complete_job(job.id)

        log_path = os.path.join(config_dir, "logs", "jobs", f"{job.id}.log")
        assert os.path.isfile(log_path)

        ok = jm.delete_job(job.id)
        assert ok is True
        assert not os.path.isfile(log_path)

    def test_clear_completed_jobs_removes_log_files(self, config_dir):
        """clear_completed_jobs deletes log files for cleared jobs."""
        os.makedirs(config_dir, exist_ok=True)
        jm = JobManager(config_dir=config_dir)
        job = jm.create_job(library_name="Test")
        jm.start_job(job.id)
        jm.add_log(job.id, "INFO - test")
        jm.complete_job(job.id)
        job_id = job.id

        log_path = os.path.join(config_dir, "logs", "jobs", f"{job_id}.log")
        assert os.path.isfile(log_path)

        n = jm.clear_completed_jobs()
        assert n == 1
        assert not os.path.isfile(log_path)


class TestClearCompletedJobsRetryChains:
    """ "Clear job history" must not strip the finished retry rows of a chain that is still going."""

    @staticmethod
    def _chain(jm, head_status):
        head = jm.create_job(library_name="Head", config={"is_retry_chain": True})
        child = jm.create_job(library_name="Child", config={"is_retry": True, "parent_job_id": head.id})
        second = jm.create_job(library_name="Child 2", config={"is_retry": True, "parent_job_id": head.id})
        for job in (child, second):
            jm.start_job(job.id)
            jm.complete_job(job.id)
        if head_status == "completed":
            jm.start_job(head.id)
            jm.complete_job(head.id)
        return head, child, second

    def test_keeps_finished_children_when_head_pending(self, config_dir):
        jm = JobManager(config_dir=config_dir)
        head, child, second = self._chain(jm, "pending")

        assert jm.clear_completed_jobs() == 0

        assert jm.get_job(head.id) is not None
        assert jm.get_job(child.id) is not None
        assert jm.get_job(second.id) is not None

    def test_clears_children_with_finished_head(self, config_dir):
        jm = JobManager(config_dir=config_dir)
        head, child, second = self._chain(jm, "completed")

        assert jm.clear_completed_jobs() == 3

        for job in (head, child, second):
            assert jm.get_job(job.id) is None

    def test_clears_head_and_children_when_only_head_status_targeted(self, config_dir):
        jm = JobManager(config_dir=config_dir)
        head, child, second = self._chain(jm, "completed")

        assert jm.clear_completed_jobs(["completed"]) == 3

        assert jm.get_all_jobs() == []

    def test_clears_children_of_unrelated_finished_chain_but_keeps_pending_chain(self, config_dir):
        jm = JobManager(config_dir=config_dir)
        pending_head, pending_child, _ = self._chain(jm, "pending")
        done_head, done_child, _ = self._chain(jm, "completed")

        assert jm.clear_completed_jobs() == 3

        assert jm.get_job(pending_head.id) is not None
        assert jm.get_job(pending_child.id) is not None
        assert jm.get_job(done_head.id) is None
        assert jm.get_job(done_child.id) is None

    def test_clears_orphaned_child_whose_head_is_gone(self, config_dir):
        jm = JobManager(config_dir=config_dir)
        orphan = jm.create_job(library_name="Orphan", config={"is_retry": True, "parent_job_id": "missing"})
        jm.start_job(orphan.id)
        jm.complete_job(orphan.id)

        assert jm.clear_completed_jobs() == 1

    def test_failed_head_with_completed_child_clears_both_when_failed_targeted(self, config_dir):
        jm = JobManager(config_dir=config_dir)
        head = jm.create_job(library_name="Head", config={"is_retry_chain": True})
        child = jm.create_job(library_name="Child", config={"is_retry": True, "parent_job_id": head.id})
        jm.start_job(child.id)
        jm.complete_job(child.id)
        jm.start_job(head.id)
        jm.complete_job(head.id, error="boom")

        assert jm.clear_completed_jobs(["failed"]) == 2

        assert jm.get_all_jobs() == []

    def test_finished_head_outside_requested_statuses_keeps_chain(self, config_dir):
        jm = JobManager(config_dir=config_dir)
        head, child, second = self._chain(jm, "completed")

        assert jm.clear_completed_jobs(["failed"]) == 0

        assert {j.id for j in jm.get_all_jobs()} == {head.id, child.id, second.id}

    def test_finished_head_leaves_running_child(self, config_dir):
        jm = JobManager(config_dir=config_dir)
        head = jm.create_job(library_name="Head", config={"is_retry_chain": True})
        done = jm.create_job(library_name="Done", config={"is_retry": True, "parent_job_id": head.id})
        running = jm.create_job(library_name="Running", config={"is_retry": True, "parent_job_id": head.id})
        jm.start_job(done.id)
        jm.complete_job(done.id)
        jm.start_job(running.id)
        jm.start_job(head.id)
        jm.complete_job(head.id)

        assert jm.clear_completed_jobs() == 2

        assert {j.id for j in jm.get_all_jobs()} == {running.id}

    def test_clear_scales_linearly_with_many_chains(self, config_dir):
        jm = JobManager(config_dir=config_dir)
        for _ in range(300):
            head = jm.create_job(library_name="Head", config={"is_retry_chain": True})
            child = jm.create_job(library_name="Child", config={"is_retry": True, "parent_job_id": head.id})
            for job in (child, head):
                jm.start_job(job.id)
                jm.complete_job(job.id)

        jm._jobs = _ScanCountingDict(jm._jobs)

        cleared = jm.clear_completed_jobs()

        assert cleared == 600
        # One pass to group retry rows under their head, one to pick what to clear: not one per job.
        assert jm._jobs.scans <= 2


class TestRetentionTimer:
    """Background retention timer."""

    def test_timer_starts_on_init(self, config_dir):
        """JobManager starts a daemon retention timer on init."""
        os.makedirs(config_dir, exist_ok=True)
        jm = JobManager(config_dir=config_dir)
        assert jm._retention_timer is not None
        assert jm._retention_timer.daemon is True
        jm._stop_retention_timer()


def _files_open_under(root: str) -> list[str]:
    """The files this process has open under ``root``, by path (one entry per descriptor)."""
    targets = []
    for fd in os.listdir("/proc/self/fd"):
        try:
            target = os.readlink(f"/proc/self/fd/{fd}")
        except OSError:
            continue
        if target.startswith(root + os.sep):
            targets.append(target)
    return targets


class TestClose:
    """A JobManager that's replaced releases jobs.db and its timer thread instead of holding them until exit."""

    def test_close_releases_jobs_db_and_stops_the_timer_when_called(self, config_dir):
        jm = JobManager(config_dir=config_dir)
        timer = jm._retention_timer
        assert _files_open_under(config_dir)  # jobs.db, -wal and -shm

        jm.close()

        assert _files_open_under(config_dir) == []
        timer.join(timeout=5)
        assert not timer.is_alive()
        jm.close()  # a second close is harmless

    def test_a_closed_manager_keeps_working_in_memory_when_still_in_use(self, config_dir):
        jm = JobManager(config_dir=config_dir)
        jm.close()

        job = jm.create_job(library_name="Movies")

        assert jm.get_job(job.id) is job
        assert _files_open_under(config_dir) == []

    def test_a_retention_tick_after_close_neither_sweeps_nor_schedules_a_new_timer(self, config_dir, monkeypatch):
        # A tick that fired just before close() still runs; it mustn't sweep log files a replacement manager in the
        # same config_dir now owns.
        jm = JobManager(config_dir=config_dir)
        jm.close()
        swept = []
        monkeypatch.setattr(jm, "_enforce_log_retention", lambda: swept.append(True))

        jm._retention_tick()

        assert swept == []
        assert jm._retention_timer is None

    def test_replacing_the_shared_manager_leaves_only_the_new_ones_files_open_when_config_dir_changes(self, tmp_path):
        from media_preview_generator.web.jobs import get_job_manager

        root = str(tmp_path)
        managers = [get_job_manager(config_dir=os.path.join(root, f"config{i}")) for i in range(20)]

        open_now = _files_open_under(root)
        assert open_now, "the current manager's jobs.db should be open"
        assert {os.path.dirname(path) for path in open_now} == {managers[-1].config_dir}
        assert [jm for jm in managers[:-1] if jm._retention_timer is not None] == []


class TestStartJobAfterCancel:
    """A job cancelled before its runner reaches start_job stays cancelled."""

    def test_start_job_does_not_revive_a_cancelled_job(self, config_dir):
        """Cancelled during a long file listing: the runner's later start_job leaves it cancelled."""
        os.makedirs(config_dir, exist_ok=True)
        jm = JobManager(config_dir=config_dir)
        job = jm.create_job(library_name="Manual: 2 folders")
        jm.cancel_job(job.id)

        jm.start_job(job.id)

        assert jm.get_job(job.id).status == JobStatus.CANCELLED
        assert job.id not in jm._running_job_ids

    def test_a_late_step_update_leaves_a_cancelled_job_without_a_current_step(self, config_dir):
        os.makedirs(config_dir, exist_ok=True)
        jm = JobManager(config_dir=config_dir)
        job = jm.create_job(library_name="Manual: 3 folders")
        jm.start_job(job.id)
        jm.cancel_job(job.id)

        jm.update_progress(job.id, current_item="Waiting for a free worker")

        assert jm.get_job(job.id).progress.current_item == ""

    def test_start_job_still_starts_a_pending_job(self, config_dir):
        os.makedirs(config_dir, exist_ok=True)
        jm = JobManager(config_dir=config_dir)
        job = jm.create_job(library_name="Test")

        jm.start_job(job.id)

        assert jm.get_job(job.id).status == JobStatus.RUNNING


class TestCompleteJobWarning:
    """complete_job warning= parameter produces COMPLETED status with error message."""

    def test_complete_with_warning_sets_completed_status(self, config_dir):
        """warning= marks the job as COMPLETED (not FAILED)."""
        os.makedirs(config_dir, exist_ok=True)
        jm = JobManager(config_dir=config_dir)
        job = jm.create_job(library_name="Test")
        jm.start_job(job.id)
        jm.complete_job(job.id, warning="2/3 processed; 1 sent for retry")

        result = jm.get_job(job.id)
        assert result.status == JobStatus.COMPLETED
        assert result.error == "2/3 processed; 1 sent for retry"

    def test_complete_with_error_sets_failed_status(self, config_dir):
        """error= marks the job as FAILED."""
        os.makedirs(config_dir, exist_ok=True)
        jm = JobManager(config_dir=config_dir)
        job = jm.create_job(library_name="Test")
        jm.start_job(job.id)
        jm.complete_job(job.id, error="sentinel-error-xyz")

        result = jm.get_job(job.id)
        assert result.status == JobStatus.FAILED
        assert result.error == "sentinel-error-xyz"

    def test_complete_without_args_sets_completed_no_error(self, config_dir):
        """No args marks the job as COMPLETED with no error."""
        os.makedirs(config_dir, exist_ok=True)
        jm = JobManager(config_dir=config_dir)
        job = jm.create_job(library_name="Test")
        jm.start_job(job.id)
        jm.complete_job(job.id)

        result = jm.get_job(job.id)
        assert result.status == JobStatus.COMPLETED
        assert result.error is None

    def test_error_takes_precedence_over_warning(self, config_dir):
        """If both error= and warning= are given, error= wins (FAILED)."""
        os.makedirs(config_dir, exist_ok=True)
        jm = JobManager(config_dir=config_dir)
        job = jm.create_job(library_name="Test")
        jm.start_job(job.id)
        jm.complete_job(job.id, error="hard fail", warning="soft warning")

        result = jm.get_job(job.id)
        assert result.status == JobStatus.FAILED
        assert result.error == "hard fail"

    def test_warning_emits_job_completed_event(self, config_dir):
        """warning= emits exactly one job_completed event (not job_failed).

        A second event would announce the job's end twice, and the payload must carry the warning text.
        """
        os.makedirs(config_dir, exist_ok=True)
        jm = JobManager(config_dir=config_dir)
        emitted = []
        jm._emit_event = lambda event, data: emitted.append((event, data))

        job = jm.create_job(library_name="Test")
        jm.start_job(job.id)
        jm.complete_job(job.id, warning="1 sent for retry")

        event_names = [e[0] for e in emitted]
        assert event_names.count("job_completed") == 1, f"expected exactly one job_completed event, got {event_names!r}"
        assert "job_failed" not in event_names, f"warning= must NOT emit job_failed: {event_names!r}"
        completed_data = next(d for e, d in emitted if e == "job_completed")
        assert completed_data["status"] == "completed"
        assert completed_data["error"] == "1 sent for retry"

    def test_error_emits_job_failed_event(self, config_dir):
        """error= emits job_failed (not job_completed) SocketIO event."""
        os.makedirs(config_dir, exist_ok=True)
        jm = JobManager(config_dir=config_dir)
        emitted = []
        jm._emit_event = lambda event, data: emitted.append((event, data))

        job = jm.create_job(library_name="Test")
        jm.start_job(job.id)
        jm.complete_job(job.id, error="processing failed")

        event_names = [e[0] for e in emitted]
        assert "job_failed" in event_names
        assert "job_completed" not in event_names


class TestRequeueInterruptedJobs:
    """Interrupted job recovery revives the original job in place."""

    def test_no_interrupted_returns_empty(self, config_dir):
        """No interrupted jobs means no new jobs are created."""
        os.makedirs(config_dir, exist_ok=True)
        jm = JobManager(config_dir=config_dir)

        result = jm.requeue_interrupted_jobs()

        assert result == []
        assert jm._interrupted_jobs == []
        assert jm.get_all_jobs() == []

    def test_stale_job_skipped(self, config_dir):
        """Jobs older than the max age are not requeued."""
        os.makedirs(config_dir, exist_ok=True)
        jm = JobManager(config_dir=config_dir)
        job = jm.create_job(library_name="Old Job")
        job.created_at = (datetime.now(UTC) - timedelta(hours=3)).isoformat()
        jm._interrupted_jobs = [job]

        result = jm.requeue_interrupted_jobs(max_age_minutes=60)

        assert result == []
        assert jm.get_all_jobs() == [job]

    def test_old_created_at_but_recent_started_at_revived(self, config_dir):
        """A long-running job with old created_at but recent started_at is revived."""
        os.makedirs(config_dir, exist_ok=True)
        jm = JobManager(config_dir=config_dir)
        job = jm.create_job(library_name="Long Runner")
        job.created_at = (datetime.now(UTC) - timedelta(hours=5)).isoformat()
        job.started_at = (datetime.now(UTC) - timedelta(minutes=10)).isoformat()
        job.status = JobStatus.FAILED
        job.error = "Job was interrupted by server restart"
        jm._interrupted_jobs = [job]

        result = jm.requeue_interrupted_jobs(max_age_minutes=60)

        assert len(result) == 1
        assert result[0] is job
        assert job.status == JobStatus.PENDING
        assert job.error is None

    def test_stale_started_at_also_skipped(self, config_dir):
        """Jobs whose started_at is also past the max age are skipped."""
        os.makedirs(config_dir, exist_ok=True)
        jm = JobManager(config_dir=config_dir)
        job = jm.create_job(library_name="Very Old Runner")
        job.created_at = (datetime.now(UTC) - timedelta(hours=10)).isoformat()
        job.started_at = (datetime.now(UTC) - timedelta(hours=5)).isoformat()
        job.status = JobStatus.FAILED
        jm._interrupted_jobs = [job]

        result = jm.requeue_interrupted_jobs(max_age_minutes=60)

        assert result == []

    def test_pending_job_revived_in_place(self, config_dir):
        """Pending jobs are returned as-is, still pending."""
        os.makedirs(config_dir, exist_ok=True)
        jm = JobManager(config_dir=config_dir)
        job = jm.create_job(library_name="Pending Job", config={"selected_libraries": ["1"]})
        jm._interrupted_jobs = [job]

        result = jm.requeue_interrupted_jobs()

        assert len(result) == 1
        assert result[0] is job
        assert job.status == JobStatus.PENDING
        assert job.error is None
        assert job.library_name == "Pending Job"
        assert job.config["selected_libraries"] == ["1"]

    def test_failed_job_revived_in_place(self, config_dir):
        """Interrupted running jobs (marked failed) are revived to pending."""
        os.makedirs(config_dir, exist_ok=True)
        jm = JobManager(config_dir=config_dir)
        job = jm.create_job(library_name="Interrupted Job")
        original_id = job.id
        original_created = job.created_at
        job.status = JobStatus.FAILED
        job.error = "Job was interrupted by server restart"
        job.completed_at = datetime.now(UTC).isoformat()
        jm._interrupted_jobs = [job]

        result = jm.requeue_interrupted_jobs()

        assert len(result) == 1
        assert result[0] is job
        assert job.id == original_id
        assert job.created_at == original_created
        assert job.status == JobStatus.PENDING
        assert job.error is None
        assert job.completed_at is None
        assert job.paused is False
        assert job.progress.percent == 0.0

    def test_unparseable_date_skipped(self, config_dir):
        """Jobs with invalid created_at timestamps are ignored safely."""
        os.makedirs(config_dir, exist_ok=True)
        jm = JobManager(config_dir=config_dir)
        job = jm.create_job(library_name="Bad Date")
        job.created_at = "not-a-real-date"
        jm._interrupted_jobs = [job]

        result = jm.requeue_interrupted_jobs()

        assert result == []
        assert len(jm.get_all_jobs()) == 1
        assert jm.get_all_jobs()[0].id == job.id

    @pytest.mark.parametrize(
        ("due_in_hours", "started_hours_ago", "revived"),
        [
            (11, None, True),  # a TheIntroDB recheck due tomorrow, queued 13 h ago
            (-0.1, None, True),  # a retry or version batch that fell due just before the restart
            (-13, None, False),  # due 13 h ago: as old as any other job past the cap
            (None, None, False),  # no due time: aged from created_at as before
            ("not-a-date", None, False),
            (11, 13, False),  # it started (after its due time); started_at wins
        ],
        ids=["due-later", "due-just-now", "due-long-ago", "no-due-time", "bad-due-time", "started"],
    )
    def test_a_delayed_job_is_aged_from_its_due_time(self, config_dir, due_in_hours, started_hours_ago, revived):
        """A job waiting for a due time (Intro & Credits retries, verify jobs, TheIntroDB rechecks, version batches)
        isn't old before it was due: the TheIntroDB recheck waits until the next UTC day, so aging it from created_at
        failed it on any restart more than 12 h after it was queued."""
        os.makedirs(config_dir, exist_ok=True)
        jm = JobManager(config_dir=config_dir)
        now = datetime.now(UTC)
        config = {"kind": "intro_credits"}
        if isinstance(due_in_hours, str):
            config["retry_not_before"] = due_in_hours
        elif due_in_hours is not None:
            config["retry_not_before"] = (now + timedelta(hours=due_in_hours)).isoformat()
        job = jm.create_job(library_name="TheIntroDB recheck", kind="intro_credits", config=config)
        job.created_at = (now - timedelta(hours=13)).isoformat()
        if started_hours_ago is not None:
            job.started_at = (now - timedelta(hours=started_hours_ago)).isoformat()
        jm._interrupted_jobs = [job]

        result = jm.requeue_interrupted_jobs(max_age_minutes=720)

        assert [j.id for j in result] == ([job.id] if revived else [])
        assert [j.id for j in jm._interrupted_jobs] == ([] if revived else [job.id])

    def test_list_cleared_after_revive(self, config_dir):
        """Interrupted list is cleared after processing so it only runs once."""
        os.makedirs(config_dir, exist_ok=True)
        jm = JobManager(config_dir=config_dir)
        job = jm.create_job(library_name="One Shot")
        jm._interrupted_jobs = [job]

        first = jm.requeue_interrupted_jobs()
        second = jm.requeue_interrupted_jobs()

        assert len(first) == 1
        assert first[0] is job
        assert second == []
        assert jm._interrupted_jobs == []
        assert len(jm.get_all_jobs()) == 1


class TestPublishersAttribution:
    """Per-publisher rows persisted on Job for the Jobs UI."""

    def test_default_publishers_is_empty_list(self, config_dir):
        os.makedirs(config_dir, exist_ok=True)
        jm = JobManager(config_dir=config_dir)
        job = jm.create_job(library_name="X")
        assert job.publishers == []
        assert job.to_dict()["publishers"] == []

    @pytest.mark.parametrize(
        ("publisher", "waiting"),
        [
            ({"server_type": "Emby", "counts": {"skipped_not_in_library": 1}}, ["emby"]),
            ({"server_type": "plex", "counts": {"published_pending_registration": 2}}, ["plex"]),
            ({"server_type": "plex", "counts": {"published_chapters_failed": 1}}, []),
            (
                {
                    "server_type": "plex",
                    "counts": {"published_chapters_failed": 1},
                    "retryable_counts": {"published_chapters_failed": 1},
                },
                ["plex"],
            ),
            ({"server_type": "jellyfin", "counts": {"published": 3}}, []),
            ({"server_type": "", "counts": {"skipped_not_indexed": 1}}, []),
        ],
    )
    def test_waiting_server_types_are_those_with_files_left_to_retry(self, config_dir, publisher, waiting):
        os.makedirs(config_dir, exist_ok=True)
        jm = JobManager(config_dir=config_dir)
        job = jm.create_job(library_name="X")
        jm.set_publishers(job.id, [{"server_id": "s1", **publisher}])

        assert jm.get_job(job.id).to_dict()["waiting_server_types"] == waiting

    @pytest.mark.parametrize(
        ("config", "schedule_id", "label"),
        [
            ({"source": "results_versions"}, "", "Redo older results"),
            ({}, "sched-1", "Scheduled"),
            ({"source": "sonarr"}, "sched-1", "Sonarr"),
            ({"source": "something_new"}, "", ""),
            ({}, "", ""),
        ],
    )
    def test_a_job_names_what_started_it(self, config_dir, config, schedule_id, label):
        os.makedirs(config_dir, exist_ok=True)
        jm = JobManager(config_dir=config_dir)
        job = jm.create_job(library_name="X", config=config, parent_schedule_id=schedule_id)

        assert job.to_dict()["source_label"] == label

    def test_set_publishers_replaces_existing_rows(self, config_dir):
        """set_publishers overwrites (replace), not appends. The
        dispatcher rebuilds a per-server aggregate every task and
        mirrors it onto the job; append semantics would re-introduce
        the unbounded-row bug this method exists to fix."""
        os.makedirs(config_dir, exist_ok=True)
        jm = JobManager(config_dir=config_dir)
        job = jm.create_job(library_name="X")
        jm.set_publishers(
            job.id,
            [
                {
                    "server_id": "p1",
                    "server_name": "Plex Home",
                    "server_type": "plex",
                    "counts": {"published": 10},
                }
            ],
        )
        jm.set_publishers(
            job.id,
            [
                {
                    "server_id": "p1",
                    "server_name": "Plex Home",
                    "server_type": "plex",
                    "counts": {"published": 50, "failed": 2},
                }
            ],
        )
        revived = jm.get_job(job.id)
        assert len(revived.publishers) == 1
        assert revived.publishers[0]["counts"] == {"published": 50, "failed": 2}

    def test_set_publishers_noop_when_unknown_job(self, config_dir):
        """An unknown id is silently ignored and MUST NOT create a phantom job, which would corrupt the
        dashboard count."""
        os.makedirs(config_dir, exist_ok=True)
        jm = JobManager(config_dir=config_dir)
        before = len(jm.get_all_jobs())

        jm.set_publishers("missing-id", [{"server_id": "x", "counts": {}}])

        assert len(jm.get_all_jobs()) == before
        assert jm.get_job("missing-id") is None

    def test_set_publishers_persists_through_restart(self, config_dir):
        os.makedirs(config_dir, exist_ok=True)
        jm = JobManager(config_dir=config_dir)
        job = jm.create_job(library_name="X")
        jm.set_publishers(
            job.id,
            [
                {
                    "server_id": "p1",
                    "server_name": "Plex Home",
                    "server_type": "plex",
                    "counts": {"published": 200, "skipped_output_exists": 50},
                },
                {
                    "server_id": "e1",
                    "server_name": "Emby",
                    "server_type": "emby",
                    "counts": {"published": 200},
                },
            ],
        )
        jm2 = JobManager(config_dir=config_dir)
        revived = jm2.get_job(job.id)
        assert revived is not None
        assert len(revived.publishers) == 2
        names = {p["server_name"] for p in revived.publishers}
        assert names == {"Plex Home", "Emby"}

    @staticmethod
    def _rows(published: int) -> list[dict]:
        return [{"server_id": "p1", "server_name": "Plex", "server_type": "plex", "counts": {"published": published}}]

    def test_rapid_updates_are_saved_and_announced_once_a_second(self, config_dir, monkeypatch):
        """A scan replaces the counts after every file; each save made every open Jobs page reload the whole list."""
        import media_preview_generator.web.jobs as jobs_mod

        os.makedirs(config_dir, exist_ok=True)
        jm = JobManager(config_dir=config_dir)
        job = jm.create_job(library_name="X")
        now = [1000.0]
        monkeypatch.setattr(jobs_mod, "_monotonic", lambda: now[0])
        saved: list[int] = []
        monkeypatch.setattr(jm, "_persist_job", lambda j: saved.append(j.publishers[0]["counts"]["published"]))
        events: list[tuple[str, int]] = []
        monkeypatch.setattr(
            jm, "_emit_event", lambda e, d: events.append((e, d["publishers"][0]["counts"]["published"]))
        )

        for published in (1, 2, 3):
            jm.set_publishers(job.id, self._rows(published))
            now[0] += 0.3
        assert saved == [1]
        assert events == [("job_updated", 1)]
        assert jm.get_job(job.id).publishers == self._rows(3)

        now[0] += jobs_mod.PUBLISHERS_SAVE_INTERVAL_S
        jm.set_publishers(job.id, self._rows(4))
        assert saved == [1, 4]
        assert events == [("job_updated", 1), ("job_updated", 4)]

    def test_each_job_has_its_own_spacing(self, config_dir, monkeypatch):
        import media_preview_generator.web.jobs as jobs_mod

        os.makedirs(config_dir, exist_ok=True)
        jm = JobManager(config_dir=config_dir)
        first, second = jm.create_job(library_name="A"), jm.create_job(library_name="B")
        monkeypatch.setattr(jobs_mod, "_monotonic", lambda: 1000.0)
        saved: list[str] = []
        monkeypatch.setattr(jm, "_persist_job", lambda j: saved.append(j.id))

        jm.set_publishers(first.id, self._rows(1))
        jm.set_publishers(second.id, self._rows(1))
        assert saved == [first.id, second.id]

    @pytest.mark.parametrize("end", ["complete", "fail", "cancel", "park", "app_stopping"])
    def test_ending_or_parking_saves_the_counts_held_back(self, config_dir, monkeypatch, end):
        import media_preview_generator.web.jobs as jobs_mod

        os.makedirs(config_dir, exist_ok=True)
        jm = JobManager(config_dir=config_dir)
        job = jm.create_job(library_name="X")
        jm.start_job(job.id)
        monkeypatch.setattr(jobs_mod, "_monotonic", lambda: 1000.0)
        jm.set_publishers(job.id, self._rows(1))
        jm.set_publishers(job.id, self._rows(2))
        assert JobManager(config_dir=config_dir).get_job(job.id).publishers == self._rows(1)

        if end == "complete":
            jm.complete_job(job.id)
        elif end == "fail":
            jm.complete_job(job.id, error="boom")
        elif end == "cancel":
            jm.cancel_job(job.id)
        elif end == "park":
            jm.park_job(job.id, "checkpoint-ref", "waiting")
        else:
            monkeypatch.setattr(jobs_mod, "is_shutting_down", lambda: True)
            jm.complete_job(job.id, error="killed by the stop")
            assert jm.get_job(job.id).status == JobStatus.RUNNING

        assert JobManager(config_dir=config_dir).get_job(job.id).publishers == self._rows(2)

    def test_counts_arriving_after_a_cancel_are_saved(self, config_dir, monkeypatch):
        import media_preview_generator.web.jobs as jobs_mod

        os.makedirs(config_dir, exist_ok=True)
        jm = JobManager(config_dir=config_dir)
        job = jm.create_job(library_name="X")
        jm.start_job(job.id)
        monkeypatch.setattr(jobs_mod, "_monotonic", lambda: 1000.0)
        jm.set_publishers(job.id, self._rows(1))
        jm.cancel_job(job.id)

        jm.set_publishers(job.id, self._rows(2))

        assert JobManager(config_dir=config_dir).get_job(job.id).publishers == self._rows(2)


class TestParentScheduleId:
    """Jobs spawned by a schedule carry parent_schedule_id so the
    schedule's stop cron can later find them to pause, and the next
    start tick can resume them instead of spawning a fresh job."""

    def test_create_job_persists_parent_schedule_id(self, config_dir):
        os.makedirs(config_dir, exist_ok=True)
        jm = JobManager(config_dir=config_dir)
        job = jm.create_job(library_name="Movies", parent_schedule_id="sched-xyz")
        assert job.parent_schedule_id == "sched-xyz"
        # Disk round-trip via fresh manager
        jm2 = JobManager(config_dir=config_dir)
        revived = jm2.get_job(job.id)
        assert revived is not None
        assert revived.parent_schedule_id == "sched-xyz"

    def test_create_job_defaults_parent_schedule_id_to_empty(self, config_dir):
        os.makedirs(config_dir, exist_ok=True)
        jm = JobManager(config_dir=config_dir)
        job = jm.create_job(library_name="Movies")
        assert job.parent_schedule_id == ""
        assert job.to_dict()["parent_schedule_id"] == ""


class TestJobUnknownFieldTolerance:
    """A jobs.json with future or removed fields must still load.

    Without the kwarg-filtering safeguard, adding/removing any field on the
    Job dataclass would silently drop every persisted job at startup (the
    surrounding ``except (TypeError, ...)`` swallows the failure)."""

    def test_load_skips_unknown_kwarg_fields(self, config_dir):
        """A persisted job with an extra field (e.g. one we removed since)
        must still load — the unknown field is silently dropped."""
        import json as _json

        os.makedirs(config_dir, exist_ok=True)
        jobs_file = os.path.join(config_dir, "jobs.json")
        with open(jobs_file, "w") as f:
            _json.dump(
                {
                    "jobs": [
                        {
                            "id": "j1",
                            "library_name": "Movies",
                            "future_field_we_dont_know_about": 42,
                            "another_unknown": "ignore me",
                        }
                    ]
                },
                f,
            )
        jm = JobManager(config_dir=config_dir)
        loaded = jm.get_job("j1")
        assert loaded is not None
        assert loaded.library_name == "Movies"


class TestSqliteJobsBackend:
    """Jobs persistence moved from jobs.json to jobs.db."""

    def test_creates_jobs_db_on_first_start(self, config_dir):
        os.makedirs(config_dir, exist_ok=True)
        jm = JobManager(config_dir=config_dir)
        assert os.path.isfile(os.path.join(config_dir, "jobs.db"))
        assert jm._storage is not None
        assert jm._storage.row_count() == 0

    def test_auto_vacuum_is_incremental_so_db_does_not_grow_monotonically(self, config_dir):
        """Without auto_vacuum, deleted rows leave freelist pages that never
        shrink the .db file — a live case in prod showed 4 rows occupying
        82 MB (20,067 / 20,114 pages free) after a large scan was cleared.
        INCREMENTAL auto_vacuum lets ``_retention_tick`` reclaim those pages
        via ``PRAGMA incremental_vacuum`` without a full rewrite.
        """
        os.makedirs(config_dir, exist_ok=True)
        jm = JobManager(config_dir=config_dir)
        mode = jm._storage._conn.execute("PRAGMA auto_vacuum").fetchone()[0]
        assert mode == 2, (
            f"Expected auto_vacuum=INCREMENTAL (mode 2), got mode {mode}. "
            "If this regresses, the jobs.db will grow monotonically — after "
            "a big scan + clear the file will stay bloated forever."
        )

    def test_existing_bloated_db_gets_vacuumed_on_first_upgrade(self, config_dir, tmp_path):
        """A jobs.db created without auto_vacuum should be compacted on next
        JobManager startup (that's what rescues the ~82 MB slack case
        already sitting on the production container).
        """
        import sqlite3

        os.makedirs(config_dir, exist_ok=True)
        db_path = os.path.join(config_dir, "jobs.db")
        # Simulate the pre-fix state: auto_vacuum=NONE with a bloated
        # freelist (lots of deleted rows leaving empty pages).
        seed = sqlite3.connect(db_path, isolation_level=None)
        seed.execute("PRAGMA auto_vacuum=NONE")
        seed.execute("PRAGMA journal_mode=WAL")
        seed.execute("""
            CREATE TABLE IF NOT EXISTS jobs (
                id TEXT PRIMARY KEY, status TEXT NOT NULL,
                created_at TEXT NOT NULL, started_at TEXT, completed_at TEXT,
                library_id TEXT, library_name TEXT, server_id TEXT,
                server_name TEXT, server_type TEXT,
                priority INTEGER NOT NULL DEFAULT 2,
                paused INTEGER NOT NULL DEFAULT 0, error TEXT,
                progress_json TEXT NOT NULL DEFAULT '{}',
                config_json TEXT NOT NULL DEFAULT '{}',
                publishers_json TEXT NOT NULL DEFAULT '[]',
                parent_schedule_id TEXT NOT NULL DEFAULT ''
            )
        """)
        # Create ~500 fat rows, then delete them all. Without VACUUM,
        # the freelist grows but the file does not shrink.
        payload = "x" * 50_000
        for i in range(500):
            seed.execute(
                "INSERT INTO jobs (id, status, created_at, publishers_json) VALUES (?,?,?,?)",
                (f"j{i}", "completed", "2020-01-01T00:00:00+00:00", payload),
            )
        seed.execute("DELETE FROM jobs")
        # Checkpoint the WAL into the main file before closing so the
        # "bloated_size" comparison is measuring real main-file slack,
        # not pending WAL pages that'd get reclaimed on any clean shutdown.
        seed.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        seed.close()
        bloated_size = os.path.getsize(db_path)
        assert bloated_size > 1_000_000, f"Test setup failure — bloated DB should be >1 MB, got {bloated_size}"

        # Boot a JobManager: it must detect auto_vacuum=NONE, switch to
        # INCREMENTAL, and VACUUM to reclaim the slack.
        jm = JobManager(config_dir=config_dir)
        try:
            mode = jm._storage._conn.execute("PRAGMA auto_vacuum").fetchone()[0]
            assert mode == 2, f"auto_vacuum must be flipped to INCREMENTAL, got {mode}"
            compacted_size = os.path.getsize(db_path)
            assert compacted_size < bloated_size // 10, (
                f"Expected VACUUM to reclaim >90% of {bloated_size:,}b, "
                f"only got down to {compacted_size:,}b — the on-startup "
                "VACUUM call isn't running or auto_vacuum flag isn't being applied."
            )
        finally:
            jm._storage.close()

    def test_retention_sweep_reclaims_freelist_pages(self, config_dir):
        """After ``_enforce_log_retention`` deletes expired jobs, the
        ``PRAGMA incremental_vacuum`` call must reclaim the freelist
        pages those deletes produced. Without this the .db file would
        still grow over time despite auto_vacuum=INCREMENTAL (the flag
        alone doesn't shrink the file — it only enables cheap
        reclaim-on-demand).
        """
        os.makedirs(config_dir, exist_ok=True)
        jm = JobManager(config_dir=config_dir)
        db_path = os.path.join(config_dir, "jobs.db")

        # Create 50 fat completed jobs, backdate them past retention,
        # then run the retention tick manually.
        fat_publishers = [{"server_id": f"s{i}", "counts": {"published": 9999}} for i in range(200)]
        old_time = (datetime.now(UTC) - timedelta(days=60)).isoformat()
        for i in range(50):
            j = jm.create_job(library_name=f"old-{i}")
            jm.start_job(j.id)
            jm.complete_job(j.id)
            jm._jobs[j.id].completed_at = old_time
            jm._jobs[j.id].publishers = list(fat_publishers)
            jm._persist_job(jm._jobs[j.id])
        jm._storage._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        size_before = os.path.getsize(db_path)

        with keep_history_days(30):
            with jm._lock:
                jm._enforce_log_retention()
        jm._storage._conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        size_after = os.path.getsize(db_path)
        try:
            # Confirm the rows were actually deleted (test sanity check).
            remaining = jm._storage._conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0]
            assert remaining == 0, f"Retention should have deleted all 50 expired jobs, {remaining} left"

            # And confirm that the reclaim actually ran — the file must
            # shrink, not just stay flat (flat = freelist grew but
            # incremental_vacuum never fired).
            assert size_after < size_before, (
                f"Retention sweep did not reclaim freelist pages: "
                f"before={size_before:,}b after={size_after:,}b. "
                "Check that PRAGMA incremental_vacuum is running after "
                "retention deletes (regression: the earlier draft called "
                "self._conn instead of self._storage._conn and the PRAGMA "
                "fell into the except-block silently)."
            )
        finally:
            jm._storage.close()

    def test_create_job_persists_one_row_not_a_full_file(self, config_dir):
        """The backup helper rewrites whole files; SQLite writes one row.

        Crucially, jobs.json should never appear after a fresh start — only
        jobs.db. This is what makes a future schema-drift incident structurally
        impossible.
        """
        os.makedirs(config_dir, exist_ok=True)
        jm = JobManager(config_dir=config_dir)
        jm.create_job(library_name="Movies")
        jm.create_job(library_name="TV")
        assert jm._storage.row_count() == 2
        assert not os.path.exists(os.path.join(config_dir, "jobs.json"))

    def test_state_survives_manager_recreation(self, config_dir):
        """Recreate the JobManager (simulating a restart) and verify history persists."""
        os.makedirs(config_dir, exist_ok=True)
        jm = JobManager(config_dir=config_dir)
        job = jm.create_job(library_name="Persistent")
        jm.start_job(job.id)
        jm.complete_job(job.id)

        jm._storage.close()

        jm2 = JobManager(config_dir=config_dir)
        recovered = jm2.get_job(job.id)
        assert recovered is not None
        assert recovered.status == JobStatus.COMPLETED
        assert recovered.library_name == "Persistent"

    def test_legacy_json_imports_then_renames(self, config_dir):
        """A jobs.json from an older install is imported once, then renamed to .imported.bak."""
        import json as _json

        os.makedirs(config_dir, exist_ok=True)
        legacy = os.path.join(config_dir, "jobs.json")
        with open(legacy, "w") as f:
            _json.dump(
                {
                    "jobs": [
                        {"id": "good-1", "library_name": "Movies", "status": "completed"},
                        {"id": "good-2", "library_name": "TV", "status": "failed"},
                    ]
                },
                f,
            )

        jm = JobManager(config_dir=config_dir)
        assert jm.get_job("good-1") is not None
        assert jm.get_job("good-2") is not None
        assert jm.get_job("good-2").status == JobStatus.FAILED
        # Legacy file is preserved, just out of the way
        assert not os.path.exists(legacy)
        assert os.path.isfile(legacy + ".imported.bak")

    def test_legacy_import_skips_corrupt_records(self, config_dir):
        """One bad record never blocks the others.

        ``progress`` must be a dict / JobProgress shape; a bare string trips
        ``to_dict()`` inside ``upsert()`` and the importer must catch that
        without dropping the surrounding good rows. A separate bad row with
        a ``status`` value that isn't a JobStatus enum member trips at
        ``__post_init__`` time and exercises the constructor failure path.
        """
        import json as _json

        os.makedirs(config_dir, exist_ok=True)
        with open(os.path.join(config_dir, "jobs.json"), "w") as f:
            _json.dump(
                {
                    "jobs": [
                        {"id": "ok-1", "library_name": "Movies"},
                        # status is parsed by JobStatus(...) which raises ValueError
                        {"id": "bad-status", "library_name": "X", "status": "not-a-status"},
                        {"id": "ok-2", "library_name": "TV"},
                        # progress must be a dict / JobProgress; bare string trips to_dict()
                        {"id": "bad-progress", "library_name": "Y", "progress": "not-a-dict"},
                        {"id": "ok-3", "library_name": "Anime"},
                    ]
                },
                f,
            )

        jm = JobManager(config_dir=config_dir)
        assert jm.get_job("ok-1") is not None
        assert jm.get_job("ok-2") is not None
        assert jm.get_job("ok-3") is not None
        # Both bad rows should have been skipped, not stored.
        assert jm.get_job("bad-status") is None
        assert jm.get_job("bad-progress") is None

    def test_does_not_reimport_when_db_already_populated(self, config_dir):
        """Restoring jobs.json on top of a populated DB must not duplicate."""
        import json as _json

        os.makedirs(config_dir, exist_ok=True)
        jm = JobManager(config_dir=config_dir)
        jm.create_job(library_name="Direct")
        baseline = jm._storage.row_count()
        jm._storage.close()

        # Drop a stale jobs.json next to the now-populated jobs.db.
        with open(os.path.join(config_dir, "jobs.json"), "w") as f:
            _json.dump({"jobs": [{"id": "stale", "library_name": "Should not appear"}]}, f)

        # Reopen.
        jm2 = JobManager(config_dir=config_dir)
        assert jm2._storage.row_count() == baseline
        assert jm2.get_job("stale") is None
        # The legacy file is left in place — we did NOT consume it because the
        # DB was already populated. This is intentional: don't silently merge.
        assert os.path.isfile(os.path.join(config_dir, "jobs.json"))

    def test_delete_removes_row(self, config_dir):
        os.makedirs(config_dir, exist_ok=True)
        jm = JobManager(config_dir=config_dir)
        job = jm.create_job(library_name="Doomed")
        assert jm._storage.row_count() == 1
        jm.delete_job(job.id)
        assert jm._storage.row_count() == 0
        assert jm.get_job(job.id) is None


class TestDeletingASavedFileList:
    def test_a_list_that_cannot_be_removed_is_logged_with_the_reason_and_the_job_is_gone(
        self, config_dir, loguru_caplog
    ):
        os.makedirs(config_dir, exist_ok=True)
        jm = JobManager(config_dir=config_dir)
        try:
            job = jm.create_job(kind="voice", config={"file_paths": [f"/data/tv/{i}.mkv" for i in range(501)]})
            with patch(
                "media_preview_generator.audio_jobs.inputs.delete_file_paths",
                side_effect=PermissionError("config folder is read-only"),
            ) as remove:
                assert jm.delete_job(job.id) is True
            remove.assert_called_once_with(jm.config_dir, job.config["file_paths_ref"])
            assert jm.get_job(job.id) is None
        finally:
            jm.close()

        (line,) = [r.message for r in loguru_caplog.records if r.levelname == "WARNING"]
        assert line == f"Couldn't remove the saved file list of deleted job {job.id}: config folder is read-only"


class TestJobCreationLogLine:
    """app.log's one trace of a job that never starts: an INFO line naming it, kept out of every job's own log."""

    @pytest.mark.parametrize(
        ("kwargs", "line"),
        [
            (
                {"library_name": "Movies", "server_id": "srv-1", "server_name": "Plex"},
                "Created previews job {id} for library Movies (server=Plex)",
            ),
            (
                {"library_name": "TV Shows", "server_id": "srv-1", "kind": "intro_credits"},
                "Created intro_credits job {id} for library TV Shows (server=srv-1)",
            ),
            ({}, "Created previews job {id} for library (all) (server=(all))"),
        ],
        ids=["named-server", "server-id-only", "nothing-named"],
    )
    def test_creation_writes_one_info_line_marked_to_stay_out_of_job_logs(
        self, config_dir, loguru_caplog, kwargs, line
    ):
        from media_preview_generator.jobs.worker import JOB_LOG_SKIP

        os.makedirs(config_dir, exist_ok=True)
        jm = JobManager(config_dir=config_dir)
        try:
            job = jm.create_job(**kwargs)
        finally:
            jm.close()

        created = [r for r in loguru_caplog.records if r.getMessage().startswith("Created ")]
        assert [(r.levelname, r.getMessage()) for r in created] == [("INFO", line.format(id=job.id))]
        assert created[0].extra.get(JOB_LOG_SKIP) is True


def _app_lines(caplog):
    """The captured lines the app log shows at its default level, as (level, message) pairs."""
    return [(r.levelname, r.getMessage()) for r in caplog.records if r.levelno >= logging.INFO]


class TestPriorityAndPauseAreLogged:
    """The app log records who held or reordered a job, so a scheduling incident can be reconstructed."""

    def test_a_priority_change_logs_old_and_new_as_words(self, config_dir, loguru_caplog):
        jm = JobManager(config_dir=config_dir)
        job = jm.create_job(library_name="Movies")

        jm.update_job_priority(job.id, 1)

        assert ("INFO", f"Job {job.id[:8]} (Movies) priority changed: Normal -> High") in _app_lines(loguru_caplog)
        jm.close()

    def test_an_unchanged_priority_logs_nothing(self, config_dir, loguru_caplog):
        jm = JobManager(config_dir=config_dir)
        job = jm.create_job(library_name="Movies")
        loguru_caplog.clear()

        jm.update_job_priority(job.id, 2)

        assert not [line for line in _app_lines(loguru_caplog) if "priority" in line[1]]
        jm.close()

    @pytest.mark.parametrize(
        ("by_schedule", "who"), [(False, "manual"), (True, "schedule")], ids=["manual", "schedule"]
    )
    def test_pause_and_resume_each_log_one_line(self, config_dir, loguru_caplog, by_schedule, who):
        jm = JobManager(config_dir=config_dir)
        job = jm.create_job(library_name="Movies")
        jm.start_job(job.id)
        loguru_caplog.clear()

        assert jm.request_pause(job.id, by_schedule=by_schedule)
        assert jm.request_resume(job.id, only_paused_by_schedule=by_schedule)

        assert [line for line in _app_lines(loguru_caplog) if "pause" in line[1].lower()] == [
            ("INFO", f"Job {job.id[:8]} (Movies) paused ({who})"),
            ("INFO", f"Job {job.id[:8]} (Movies) resumed ({who} pause cleared)"),
        ]
        jm.close()

    def test_a_refused_pause_logs_nothing(self, config_dir, loguru_caplog):
        jm = JobManager(config_dir=config_dir)
        assert jm.request_pause("nope") is False
        assert not [line for line in _app_lines(loguru_caplog) if "paused" in line[1]]
        jm.close()


class TestSetJobOutcome:
    """set_job_outcome mirrors the live per-file outcome breakdown onto progress,
    and a later update replaces it (the dispatcher pushes the full snapshot each
    progress tick)."""

    def test_outcome_set_and_updated(self, config_dir):
        jm = JobManager(config_dir=config_dir)
        job = jm.create_job(library_name="Test")

        jm.set_job_outcome(job.id, {"generated": 5})
        assert job.progress.outcome == {"generated": 5}

        jm.set_job_outcome(job.id, {"generated": 7, "skipped_file_not_found": 1})
        assert job.progress.outcome == {"generated": 7, "skipped_file_not_found": 1}

    def test_outcome_defaults_to_none(self, config_dir):
        jm = JobManager(config_dir=config_dir)
        job = jm.create_job(library_name="Test")
        assert job.progress.outcome is None


class TestUpdateJobConfigIfPending:
    """A file that joins a waiting job is written only while the job is still pending."""

    def test_a_pending_job_takes_the_updates_and_keeps_its_other_keys(self, config_dir):
        jm = JobManager(config_dir=config_dir)
        job = jm.create_job(library_name="Test", config={"file_paths": ["/a"], "retry_wait_left_s": 90})

        assert jm.update_job_config_if_pending(job.id, {"file_paths": ["/a", "/b"]}) is True
        assert jm.get_job(job.id).config == {"file_paths": ["/a", "/b"], "retry_wait_left_s": 90}

    @pytest.mark.parametrize("state", ["running", "completed", "cancelled"])
    def test_a_job_no_longer_pending_keeps_its_config(self, config_dir, state):
        jm = JobManager(config_dir=config_dir)
        job = jm.create_job(library_name="Test", config={"file_paths": ["/a"]})
        if state == "cancelled":
            jm.cancel_job(job.id)
        else:
            jm.start_job(job.id)
        if state == "completed":
            jm.complete_job(job.id)

        expected = dict(job.config)
        assert expected["file_paths"] == ["/a"]
        assert jm.update_job_config_if_pending(job.id, {"file_paths": ["/a", "/b"]}) is False
        assert jm.get_job(job.id).config == expected

    def test_a_missing_job_is_refused(self, config_dir):
        jm = JobManager(config_dir=config_dir)
        assert jm.update_job_config_if_pending("nope", {"file_paths": ["/b"]}) is False


class TestMergeJobConfig:
    """A running job adds keys to its config without losing what other threads wrote there (a stop-time pause)."""

    def test_the_keys_join_the_live_config_and_are_persisted(self, config_dir):
        jm = JobManager(config_dir=config_dir)
        job = jm.create_job(library_name="Test", config={"reconcile": True})
        jm.start_job(job.id)
        jm.request_pause(job.id, by_schedule=True)  # written after the runner read its config

        assert jm.merge_job_config(job.id, {"check_servers_listing": {"files": ["/a"]}}) is True

        expected = {
            "reconcile": True,
            "last_active_at": job.config["last_active_at"],
            "paused_by_schedule": True,
            "pause_reasons": ["schedule"],
            "check_servers_listing": {"files": ["/a"]},
        }
        assert jm.get_job(job.id).config == expected
        assert JobManager(config_dir=config_dir).get_job(job.id).config == expected

    def test_keys_can_be_taken_out(self, config_dir):
        jm = JobManager(config_dir=config_dir)
        job = jm.create_job(library_name="Test", config={"reconcile": True, "check_servers_listing": {"files": []}})

        assert jm.merge_job_config(job.id, {}, remove=("check_servers_listing", "absent")) is True

        assert jm.get_job(job.id).config == {"reconcile": True}
        assert JobManager(config_dir=config_dir).get_job(job.id).config == {"reconcile": True}

    def test_a_missing_job_is_refused(self, config_dir):
        jm = JobManager(config_dir=config_dir)
        assert jm.merge_job_config("nope", {"a": 1}) is False


class TestSecretsAreMaskedWhereJobTextIsStored:
    """Every writer's text passes through the job manager: a token in it is masked before it is kept or served."""

    LEAK = "GET http://plex:32400/library/metadata/1?X-Plex-Token=s3cr3t failed"
    MASKED = "GET http://plex:32400/library/metadata/1?X-Plex-Token=**** failed"

    @pytest.mark.parametrize("field", ["error", "warning"])
    def test_a_finished_jobs_error_or_warning(self, config_dir, field):
        jm = JobManager(config_dir=config_dir)
        job = jm.create_job(library_name="Test")
        jm.start_job(job.id)

        jm.complete_job(job.id, **{field: self.LEAK})

        assert jm.get_job(job.id).error == self.MASKED
        assert JobManager(config_dir=config_dir).get_job(job.id).error == self.MASKED

    def test_a_job_log_line(self, config_dir):
        jm = JobManager(config_dir=config_dir)
        job = jm.create_job(library_name="Test")

        jm.add_log(job.id, f"WARNING - {self.LEAK}")

        (line,) = jm.get_logs(job.id)
        assert line.endswith(f"WARNING - {self.MASKED}")

    @pytest.mark.parametrize("where", ["reason", "reason-from-server-message", "server-message"])
    def test_a_files_panel_row(self, config_dir, where):
        jm = JobManager(config_dir=config_dir)
        job = jm.create_job(library_name="Test")
        server = {"server_id": "plex-1", "server_name": "Plex", "server_type": "plex", "status": "failed"}
        reason = {"reason": self.LEAK, "reason-from-server-message": "", "server-message": "Couldn't publish"}[where]
        server["message"] = "" if where == "reason" else self.LEAK

        jm.record_file_result(job.id, "/m/a.mkv", "failed", reason=reason, servers=[server], server_messages=True)

        (row,) = jm.get_file_results(job.id)
        assert row["reason"] == (self.MASKED if where != "server-message" else "Couldn't publish")
        # A server's message is kept only when it differs from the row's reason.
        assert row["servers"][0].get("message") == (self.MASKED if where == "server-message" else None)
        with open(jm._file_results_path(job.id)) as f:
            assert "s3cr3t" not in f.read()


class TestPendingJobsUnderConcurrentCreation:
    """Webhook threads create jobs while other threads list the pending ones (Intro & Credits follow-up dedupe)."""

    def test_listing_pending_jobs_while_jobs_are_created_never_raises(self, config_dir):
        import threading

        os.makedirs(config_dir, exist_ok=True)
        jm = JobManager(config_dir=config_dir)
        jm._persist_job = lambda job: None  # keep creation fast so the dict grows during the listing loop
        for i in range(3000):
            jm.create_job(library_name=f"seed {i}")
        stop = threading.Event()
        created = []

        def create_jobs():
            while not stop.is_set():
                created.append(jm.create_job(library_name="webhook").id)

        errors = []
        creator = threading.Thread(target=create_jobs)
        creator.start()
        try:
            for _ in range(400):
                try:
                    pending = jm.get_pending_jobs()
                except RuntimeError as exc:  # "dictionary changed size during iteration"
                    errors.append(exc)
                    continue
                assert all(job.status is JobStatus.PENDING for job in pending)
        finally:
            stop.set()
            creator.join(timeout=5)
        assert errors == []
        assert created, "the creator thread must have run during the listing"
        assert {j.id for j in jm.get_pending_jobs()} >= set(created)


class TestFailUnrevivedInterruptedJobs:
    """Interrupted jobs a restart didn't revive are settled per kind."""

    def test_only_pending_jobs_of_the_kind_left_behind_are_failed(self, config_dir):
        os.makedirs(config_dir, exist_ok=True)
        jm = JobManager(config_dir=config_dir)
        stale_ic = jm.create_job(library_name="old backfill", kind="intro_credits")
        stale_preview = jm.create_job(library_name="old scan")
        finished_ic = jm.create_job(library_name="interrupted while running", kind="intro_credits")
        finished_ic.status = JobStatus.FAILED
        fresh_ic = jm.create_job(library_name="fresh", kind="intro_credits")
        stale_ic.created_at = stale_preview.created_at = finished_ic.created_at = (
            datetime.now(UTC) - timedelta(hours=3)
        ).isoformat()
        jm._interrupted_jobs = [stale_ic, stale_preview, finished_ic, fresh_ic]

        revived = jm.requeue_interrupted_jobs(max_age_minutes=60)
        failed = jm.fail_unrevived_interrupted_jobs("intro_credits")

        assert [j.id for j in revived] == [fresh_ic.id]
        assert finished_ic.status is JobStatus.FAILED and finished_ic.error is None  # already settled at load
        assert [j.id for j in failed] == [stale_ic.id]
        assert stale_ic.status is JobStatus.FAILED and stale_ic.error == "Interrupted by a restart and not resumed"
        assert stale_preview.status is JobStatus.PENDING
        assert fresh_ic.status is JobStatus.PENDING
        assert jm.fail_unrevived_interrupted_jobs("intro_credits") == []
        assert JobManager(config_dir=config_dir).get_job(stale_ic.id).status is JobStatus.FAILED


class _RecordingSocketIO:
    """Stands in for Flask-SocketIO: records what reaches the browser, in the order it arrives."""

    def __init__(self):
        import threading

        self.delivered: list[tuple[str, dict]] = []
        self._changed = threading.Condition()
        self.before_emit = None

    def emit(self, event, data, namespace=None):
        assert namespace == "/jobs"
        if self.before_emit is not None:
            self.before_emit(event, data)
        with self._changed:
            self.delivered.append((event, data))
            self._changed.notify_all()

    def wait_for(self, count: int, timeout: float = 5.0) -> bool:
        with self._changed:
            return self._changed.wait_for(lambda: len(self.delivered) >= count, timeout)


class TestLiveEventsArriveInOrder:
    """The browser shows the last event it got, so a "3/4" delivered after "4/4" leaves the page on 3/4."""

    @pytest.fixture
    def socketio(self):
        return _RecordingSocketIO()

    @pytest.fixture
    def jm(self, config_dir, socketio):
        os.makedirs(config_dir, exist_ok=True)
        manager = JobManager(config_dir=config_dir, socketio=socketio)
        yield manager
        manager.close()

    def test_a_slow_send_is_not_overtaken_and_does_not_block_the_caller(self, jm, socketio):
        import threading

        release_first = threading.Event()

        def hold_the_first(event, data):
            if data["n"] == 1:
                release_first.wait(5)

        socketio.before_emit = hold_the_first

        jm._emit_event("job_progress", {"n": 1})
        jm._emit_event("job_progress", {"n": 2})  # returns while the first send is still stuck

        assert not socketio.wait_for(1, timeout=0.3), "the second event went out ahead of the first"
        release_first.set()
        assert socketio.wait_for(2)
        assert [data["n"] for _, data in socketio.delivered] == [1, 2]

    def test_rapid_progress_updates_are_delivered_in_the_order_they_were_made(self, jm, socketio):
        job = jm.create_job(library_name="Movies")
        updates = 300

        for done in range(1, updates + 1):
            jm.update_progress(job.id, processed_items=done, total_items=updates)

        assert socketio.wait_for(updates + 1)  # + job_created
        progress = [data["progress"]["processed_items"] for name, data in socketio.delivered if name == "job_progress"]
        assert progress == list(range(1, updates + 1))

    def test_different_event_types_keep_their_order(self, jm, socketio):
        job = jm.create_job(library_name="Movies")
        jm.start_job(job.id)
        jm.update_progress(job.id, processed_items=1, total_items=1)
        jm.complete_job(job.id)

        assert socketio.wait_for(4)
        assert [name for name, _ in socketio.delivered] == [
            "job_created",
            "job_started",
            "job_progress",
            "job_completed",
        ]

    def test_a_send_that_fails_does_not_stop_the_ones_after_it(self, jm, socketio):
        def fail_the_first(event, data):
            if data["n"] == 1:
                raise RuntimeError("client went away")

        socketio.before_emit = fail_the_first

        jm._emit_event("job_progress", {"n": 1})
        jm._emit_event("job_progress", {"n": 2})

        assert socketio.wait_for(1)
        assert [data["n"] for _, data in socketio.delivered] == [2]

    def test_a_sender_that_dies_abnormally_is_replaced_by_the_next_event(self, jm, socketio):
        import threading

        def kill_the_sender(event, data):
            if data["n"] == 1:
                raise SystemExit  # not an Exception: the sender thread ends here

        socketio.before_emit = kill_the_sender

        jm._emit_event("job_progress", {"n": 1})
        wait_for(
            lambda: not any(t.name == "job-events" for t in threading.enumerate()), what="the job-events thread to end"
        )

        jm._emit_event("job_progress", {"n": 2})

        assert socketio.wait_for(1), "no sender was started for the event after the one that killed it"
        assert [data["n"] for _, data in socketio.delivered] == [2]

    def test_no_sender_thread_is_left_running_once_everything_is_sent(self, jm, socketio):
        import threading

        for n in range(20):
            jm._emit_event("job_progress", {"n": n})
        assert socketio.wait_for(20)

        wait_for(
            lambda: not any(t.name == "job-events" for t in threading.enumerate()), what="the job-events thread to end"
        )

        jm._emit_event("job_progress", {"n": 20})  # a later event starts a sender again
        assert socketio.wait_for(21)
        assert [data["n"] for _, data in socketio.delivered] == list(range(21))

    def test_an_event_whose_sender_thread_could_not_start_goes_out_with_the_next_one(self, jm, socketio):
        import threading

        with patch.object(threading.Thread, "start", side_effect=RuntimeError("can't start new thread")):
            jm._emit_event("job_progress", {"n": 1})  # must not raise into the processing loop

        jm._emit_event("job_progress", {"n": 2})

        assert socketio.wait_for(2)
        assert [data["n"] for _, data in socketio.delivered] == [1, 2]


def test_orphan_log_sweep_is_skipped_when_saved_jobs_could_not_be_read(config_dir):
    """An empty job list from a failed load must not make every job log look orphaned."""
    jm = JobManager(config_dir=config_dir)
    log = os.path.join(config_dir, "logs", "jobs", "abc.log")
    with open(log, "w") as f:
        f.write("line\n")
    jm._jobs_load_failed = True
    jm._enforce_log_retention()
    assert os.path.isfile(log)
    jm._jobs_load_failed = False
    jm._enforce_log_retention()
    assert not os.path.isfile(log)


class TestLogAppendsDoNotHoldTheManagerLock:
    """A job log's file append must not hold the manager's lock: every check thread's progress update and cancel
    check takes that lock, and a slow disk write behind it stalled them all."""

    def test_the_manager_lock_is_free_while_a_line_is_written(self, config_dir):
        import threading

        from media_preview_generator.web import job_logs

        jm = JobManager(config_dir=config_dir)
        job = jm.create_job(library_name="Lib")
        writing, release = threading.Event(), threading.Event()
        real_open = open

        def slow_open(path, *args, **kwargs):
            if str(path).endswith(f"{job.id}.log"):
                writing.set()
                release.wait(5)
            return real_open(path, *args, **kwargs)

        with patch.object(job_logs, "open", slow_open, create=True):
            writer = threading.Thread(target=jm.add_log, args=(job.id, "INFO - line"))
            writer.start()
            assert writing.wait(5)
            got = jm._lock.acquire(timeout=1)
            if got:
                jm._lock.release()
            release.set()
            writer.join(5)
        assert got
        assert jm.get_logs(job.id)[-1].endswith("INFO - line")

    def test_a_cancel_logging_under_the_manager_lock_does_not_deadlock_with_an_append(self, config_dir):
        import threading

        jm = JobManager(config_dir=config_dir)
        job = jm.create_job(library_name="Lib")
        jm.start_job(job.id)
        appenders = [
            threading.Thread(target=lambda: [jm.add_log(job.id, f"INFO - {n}") for n in range(200)]) for _ in range(4)
        ]
        for thread in appenders:
            thread.start()
        canceller = threading.Thread(target=jm.cancel_job_if_active, args=(job.id,))
        canceller.start()
        for thread in (*appenders, canceller):
            thread.join(10)
            assert not thread.is_alive()
        assert jm.get_job(job.id).status is JobStatus.CANCELLED
        assert any("Cancellation requested by user" in line for line in jm.get_logs(job.id))


class TestJobLogSink:
    """A job's logged lines reach its log in order, before any line added to it directly afterwards."""

    def _record(self, text, level="INFO"):
        from types import SimpleNamespace

        return SimpleNamespace(record={"level": SimpleNamespace(name=level), "message": text})

    def test_lines_arrive_in_order_and_a_direct_line_waits_for_them(self, config_dir):
        from media_preview_generator.web.job_logs import JobLogSink

        jm = JobManager(config_dir=config_dir)
        job = jm.create_job(library_name="Lib")
        sink = JobLogSink(jm, job.id)
        for n in range(300):
            sink.write(self._record(f"file {n}"))
        jm.add_log(job.id, "INFO - Done")
        lines = [line.split("] ", 1)[1] for line in jm.get_logs(job.id)]
        assert lines[-301:] == [f"INFO - file {n}" for n in range(300)] + ["INFO - Done"]
        sink.stop()

    def test_stop_returns_once_every_line_is_in(self, config_dir):
        from media_preview_generator.web.job_logs import JobLogSink, _job_log_sinks

        jm = JobManager(config_dir=config_dir)
        job = jm.create_job(library_name="Lib")
        sink = JobLogSink(jm, job.id)
        for n in range(100):
            sink.write(self._record(f"line {n}"))
        sink.stop()
        assert jm.get_logs(job.id)[-1].endswith("INFO - line 99")
        assert job.id not in _job_log_sinks

    def test_a_cancel_logging_under_the_manager_lock_does_not_wait_for_the_sink(self, config_dir):
        import threading

        from media_preview_generator.web.job_logs import JobLogSink

        jm = JobManager(config_dir=config_dir)
        job = jm.create_job(library_name="Lib")
        jm.start_job(job.id)
        sink = JobLogSink(jm, job.id)
        writer = threading.Thread(target=lambda: [sink.write(self._record(f"f {n}")) for n in range(500)])
        writer.start()
        canceller = threading.Thread(target=jm.cancel_job_if_active, args=(job.id,))
        canceller.start()
        canceller.join(5)
        writer.join(5)
        assert not canceller.is_alive()
        sink.stop()
        assert jm.get_job(job.id).status is JobStatus.CANCELLED

    def test_removing_the_loguru_handler_drains_stops_and_unregisters_it(self, config_dir):
        from loguru import logger as loguru_logger

        from media_preview_generator.web.job_logs import JobLogSink, _job_log_sinks

        jm = JobManager(config_dir=config_dir)
        job = jm.create_job(library_name="Lib")
        sink = JobLogSink(jm, job.id)
        marker = f"sink-test-{job.id}"
        handler_id = loguru_logger.add(
            sink, format="{message}", level="INFO", filter=lambda record: record["extra"].get("t") == marker
        )
        bound = loguru_logger.bind(t=marker)
        for n in range(200):
            bound.info("line {}", n)
        loguru_logger.remove(handler_id)
        lines = [line.split("] ", 1)[1] for line in jm.get_logs(job.id)]
        assert lines[-200:] == [f"INFO - line {n}" for n in range(200)]
        assert not sink._thread.is_alive()
        assert job.id not in _job_log_sinks

    def test_waiting_on_a_stopped_sink_returns_at_once(self, config_dir):
        from media_preview_generator.web.job_logs import JobLogSink

        jm = JobManager(config_dir=config_dir)
        job = jm.create_job(library_name="Lib")
        sink = JobLogSink(jm, job.id)
        sink.stop()
        started = time.monotonic()
        sink.wait_for_queued()
        assert time.monotonic() - started < 1

    def test_a_direct_line_during_the_stop_lands_after_the_queued_ones(self, config_dir, monkeypatch):
        from media_preview_generator.web.job_logs import JobLogSink

        jm = JobManager(config_dir=config_dir)
        job = jm.create_job(library_name="Lib")
        sink = JobLogSink(jm, job.id)
        real_add_log = jm.add_log
        sink_is_writing, release = threading.Event(), threading.Event()

        def add_log_held_on_the_sink_thread(job_id, message):
            if threading.current_thread() is sink._thread:
                sink_is_writing.set()
                release.wait(timeout=5)
            real_add_log(job_id, message)

        monkeypatch.setattr(jm, "add_log", add_log_held_on_the_sink_thread)
        sink.write(SimpleNamespace(record={"level": SimpleNamespace(name="INFO"), "message": "queued"}))
        assert sink_is_writing.wait(timeout=5)
        stopper = threading.Thread(target=sink.stop, daemon=True)
        stopper.start()
        wait_for(sink._lines.qsize, what="the end marker of stop()")
        direct = threading.Thread(target=jm.add_log, args=(job.id, "INFO - direct"), daemon=True)
        direct.start()
        direct.join(timeout=0.3)  # time to get in ahead of the held line, if nothing makes it wait
        release.set()
        direct.join(timeout=5)
        stopper.join(timeout=5)

        lines = [line.split("] ", 1)[1] for line in jm.get_logs(job.id)]
        assert lines == ["INFO - queued", "INFO - direct"]


def _warnings(caplog, text):
    return [r.getMessage() for r in caplog.records if r.levelname == "WARNING" and text in r.getMessage()]


class TestHistoryCleanUpSurvivesABadSetting:
    @pytest.mark.parametrize("days", [999_999, 10**9, 0, -5])
    def test_the_app_starts_and_keeps_a_job_that_just_finished(self, config_dir, days):
        jm = JobManager(config_dir=config_dir)
        job = jm.create_job(library_name="Movies")
        jm.complete_job(job.id)
        jm.close()

        with keep_history_days(days):
            restarted = JobManager(config_dir=config_dir)

        assert restarted.get_job(job.id) is not None

    @pytest.mark.parametrize(
        ("days", "age"),
        [(0, 29), (-5, 29), ("often", 29), (True, 29), (float("inf"), 29), (999_999, 4000), (10**12, 4000)],
    )
    def test_an_unusable_stored_value_deletes_no_job_it_should_keep(self, config_dir, days, age):
        """Below 1 or not a number is the default 30 days; a cut-off before year 1 expires nothing."""
        jm = JobManager(config_dir=config_dir)
        job = jm.create_job(library_name="Movies")
        jm.complete_job(job.id)
        jm._jobs[job.id].completed_at = (datetime.now(UTC) - timedelta(days=age)).isoformat()

        with keep_history_days(days):
            jm._enforce_log_retention()

        assert jm.get_job(job.id) is not None
        jm.close()

    def test_a_clean_up_that_fails_is_warned_once_and_the_next_one_is_still_scheduled(
        self, config_dir, monkeypatch, loguru_caplog
    ):
        jm = JobManager(config_dir=config_dir)

        def fail():
            raise RuntimeError("disk gone")

        monkeypatch.setattr(jm, "_enforce_log_retention", fail)
        first = jm._retention_timer
        jm._retention_tick()
        jm._retention_tick()

        assert len(_warnings(loguru_caplog, "disk gone")) == 1
        assert jm._retention_timer is not None and jm._retention_timer is not first
        jm.close()

    def test_a_failing_clean_up_does_not_stop_the_start(self, config_dir, monkeypatch, loguru_caplog):
        def fail(self):
            raise RuntimeError("ledger folder unreadable")

        monkeypatch.setattr(JobManager, "_enforce_log_retention", fail)

        jm = JobManager(config_dir=config_dir)

        assert _warnings(loguru_caplog, "ledger folder unreadable")
        jm.close()

    def test_a_heartbeat_that_fails_is_warned_and_runs_again(self, config_dir, monkeypatch, loguru_caplog):
        jm = JobManager(config_dir=config_dir)

        def fail():
            raise RuntimeError("clock broke")

        monkeypatch.setattr(jm, "write_liveness", fail)
        first = jm._activity_timer

        jm._activity_tick()

        assert _warnings(loguru_caplog, "clock broke")
        assert jm._activity_timer is not None and jm._activity_timer is not first
        jm.close()


class TestUnreadableSavedJobs:
    def test_a_row_with_an_unknown_status_is_skipped_and_keeps_its_files(self, config_dir, loguru_caplog):
        jm = JobManager(config_dir=config_dir)
        good = jm.create_job(library_name="Good")
        bad = jm.create_job(library_name="Bad")
        jm.add_log(bad.id, "INFO - kept")
        jm.record_file_result(bad.id, "/data/a.mkv", "generated")
        jm.close()
        with sqlite3.connect(os.path.join(config_dir, "jobs.db")) as conn:
            conn.execute("UPDATE jobs SET status = 'parked' WHERE id = ?", (bad.id,))

        restarted = JobManager(config_dir=config_dir)

        assert [job.id for job in restarted.get_all_jobs()] == [good.id]
        assert _warnings(loguru_caplog, bad.id)
        assert os.path.isfile(os.path.join(config_dir, "logs", "jobs", f"{bad.id}.log"))
        assert os.path.isfile(os.path.join(config_dir, "logs", "job_file_results", f"{bad.id}.jsonl"))
        with sqlite3.connect(os.path.join(config_dir, "jobs.db")) as conn:
            assert conn.execute("SELECT COUNT(*) FROM jobs").fetchone()[0] == 2

    @pytest.mark.parametrize(
        ("content", "imported"),
        [
            (b"[]", 0),
            (b'{"jobs": null}', 0),
            (b'{"jobs": ["x", {"id": "kept", "status": "completed"}]}', 1),
            (b"\xff\xfe\x00", 0),
        ],
        ids=["a-list", "no-job-list", "a-text-entry", "binary"],
    )
    def test_an_odd_legacy_jobs_file_does_not_stop_the_start(self, config_dir, content, imported):
        os.makedirs(config_dir)
        with open(os.path.join(config_dir, "jobs.json"), "wb") as fh:
            fh.write(content)

        jm = JobManager(config_dir=config_dir)

        assert len(jm.get_all_jobs()) == imported


class TestJobLogLines:
    def test_lines_the_file_takes_are_not_also_held_in_memory(self, config_dir):
        jm = JobManager(config_dir=config_dir)
        job = jm.create_job(library_name="X")

        jm.add_log(job.id, "INFO - on disk")

        assert job.id not in jm._job_logs

    def test_lines_the_file_cannot_take_are_still_shown(self, config_dir):
        jm = JobManager(config_dir=config_dir)
        job = jm.create_job(library_name="X")
        os.makedirs(os.path.join(config_dir, "logs", "jobs", f"{job.id}.log"))

        jm.add_log(job.id, "INFO - in memory")

        assert [line.split("] ", 1)[1] for line in jm.get_logs(job.id)] == ["INFO - in memory"]

    def test_a_file_name_that_is_not_utf8_is_logged_and_can_be_the_error(self, config_dir):
        jm = JobManager(config_dir=config_dir)
        job = jm.create_job(library_name="X")

        jm.add_log(job.id, "ERROR - failed: caf\udce9.mkv")
        jm.complete_job(job.id, error="failed: caf\udce9.mkv")

        assert jm.get_logs(job.id)[-1].endswith("ERROR - failed: caf\\udce9.mkv")
        restarted = JobManager(config_dir=config_dir)
        assert restarted.get_job(job.id).error == "failed: caf\\udce9.mkv"

    def test_a_bad_byte_in_a_log_file_does_not_stop_it_being_read(self, config_dir):
        jm = JobManager(config_dir=config_dir)
        job = jm.create_job(library_name="X")
        with open(os.path.join(config_dir, "logs", "jobs", f"{job.id}.log"), "wb") as fh:
            fh.write(b"caf\xe9\n")

        assert jm.get_logs(job.id) == ["caf\ufffd"]
        assert jm.get_logs_paginated(job.id)["lines"] == ["caf\ufffd"]

    @pytest.mark.parametrize("retried", [False, True], ids=["plain-job", "retried-job"])
    def test_a_finished_job_with_no_log_file_says_it_was_cleared(self, config_dir, retried):
        jm = JobManager(config_dir=config_dir)
        config = {"is_retry_chain": True, "is_retry": True} if retried else {}
        job = jm.create_job(library_name="X", config=config)
        jm.complete_job(job.id)

        assert jm.get_logs(job.id) == [LOG_RETENTION_CLEARED_MESSAGE]
        assert jm.get_logs(job.id, last_n=5) == [LOG_RETENTION_CLEARED_MESSAGE]
        # The job window probes with offset=0 and limit=0, and reads the notice from that answer.
        assert jm.get_logs_paginated(job.id, offset=0, limit=0) == {
            "lines": [LOG_RETENTION_CLEARED_MESSAGE],
            "total_lines": 1,
            "offset": 0,
        }

    def test_an_unfinished_job_with_no_log_file_has_an_empty_log(self, config_dir):
        jm = JobManager(config_dir=config_dir)
        job = jm.create_job(library_name="X", config={"is_retry_chain": True})

        assert jm.get_logs(job.id) == []
        assert jm.get_logs_paginated(job.id) == {"lines": [], "total_lines": 0, "offset": 0}


class TestRemovingAJob:
    def test_a_job_waiting_for_a_slot_stops_waiting_when_it_is_deleted(self, config_dir):
        from media_preview_generator.web.job_gate import STARTUP_SLOTS, JobGate

        jm = JobManager(config_dir=config_dir)
        job = jm.create_job(library_name="X")
        gate = JobGate()
        for _ in range(STARTUP_SLOTS):
            assert gate.acquire(2, lambda: False)
        admitted: list[bool] = []
        waiter = threading.Thread(
            target=lambda: admitted.append(gate.acquire(2, lambda: jm.is_cancellation_requested(job.id))),
            daemon=True,
        )
        waiter.start()

        assert jm.delete_job(job.id)
        waiter.join(timeout=10)

        assert admitted == [False]

    @pytest.mark.parametrize("removal", ["delete", "clear", "retention"])
    def test_nothing_about_a_removed_job_stays_in_memory(self, config_dir, removal):
        jm = JobManager(config_dir=config_dir)
        job = jm.create_job(library_name="X")
        jm.request_pause(job.id)
        jm.request_cancellation(job.id)
        job.status = JobStatus.COMPLETED
        job.completed_at = (datetime.now(UTC) - timedelta(days=400)).isoformat()

        if removal == "delete":
            jm.delete_job(job.id)
        elif removal == "clear":
            jm.clear_completed_jobs()
        else:
            with jm._lock:
                jm._enforce_log_retention()

        assert jm.get_job(job.id) is None
        assert job.id not in jm._pause_flags
        assert job.id not in jm._cancellation_flags

    def test_cancelling_a_retried_job_releases_its_retrys_worker_pool(self, config_dir):
        jm = JobManager(config_dir=config_dir)
        head = jm.create_job(library_name="X", config={"is_retry_chain": True})
        retry = jm.create_job(library_name="X", config={"is_retry": True, "parent_job_id": head.id})
        jm.set_active_worker_pool(retry.id, object())

        jm.cancel_job(head.id)

        assert jm.get_job(retry.id).status is JobStatus.CANCELLED
        assert jm.get_active_worker_pool(retry.id) is None


class TestJobsDatabaseColumnsAddedLater:
    @staticmethod
    def _database_without_them(config_dir):
        os.makedirs(config_dir)
        path = os.path.join(config_dir, "jobs.db")
        with sqlite3.connect(path) as conn:
            conn.execute("PRAGMA journal_mode=WAL")
            conn.execute(
                "CREATE TABLE jobs (id TEXT PRIMARY KEY, status TEXT NOT NULL, created_at TEXT NOT NULL, "
                "started_at TEXT, completed_at TEXT, library_id TEXT, library_name TEXT, server_id TEXT, "
                "server_name TEXT, server_type TEXT, priority INTEGER NOT NULL DEFAULT 2, "
                "paused INTEGER NOT NULL DEFAULT 0, error TEXT, progress_json TEXT NOT NULL DEFAULT '{}', "
                "config_json TEXT NOT NULL DEFAULT '{}', publishers_json TEXT NOT NULL DEFAULT '[]')"
            )
        return path

    def test_both_are_added_and_a_job_can_be_saved(self, config_dir):
        self._database_without_them(config_dir)

        jm = JobManager(config_dir=config_dir)
        job = jm.create_job(library_name="X", parent_schedule_id="s1")
        jm.close()

        saved = JobManager(config_dir=config_dir).get_job(job.id)
        assert (saved.parent_schedule_id, saved.kind) == ("s1", "previews")

    def test_a_database_that_is_locked_while_they_are_added_is_reported(self, config_dir, monkeypatch, loguru_caplog):
        path = self._database_without_them(config_dir)
        real_connect = sqlite3.connect
        monkeypatch.setattr(sqlite3, "connect", lambda *a, **kw: real_connect(*a, **{**kw, "timeout": 0.1}))
        holder = real_connect(path, isolation_level=None)
        holder.execute("BEGIN IMMEDIATE")

        try:
            jm = JobManager(config_dir=config_dir)
        finally:
            holder.close()

        assert jm._storage is None
        assert [r for r in loguru_caplog.records if r.levelname == "ERROR" and "locked" in r.getMessage()]


class TestParkedCheckpointsGoWithTheirJob:
    """A job a restart interrupted keeps its checkpoint, so removing the job has to remove the file."""

    @staticmethod
    def _interrupted_parked_job(jm):
        job = jm.create_job(library_name="Movies")
        reference = write_checkpoint(jm.config_dir, job.id, {"items": [], "state": {}})
        job.config["parked_checkpoint"] = reference
        job.status = JobStatus.FAILED
        job.error = "Job was interrupted by server restart"
        job.completed_at = (datetime.now(UTC) - timedelta(days=40)).isoformat()
        jm._persist_job(job)
        return job, Path(jm.config_dir, "job_checkpoints", reference)

    @pytest.mark.parametrize("how", ["delete", "clear", "retention"])
    def test_removing_the_job_removes_its_checkpoint(self, config_dir, how):
        jm = JobManager(config_dir=config_dir)
        job, checkpoint = self._interrupted_parked_job(jm)
        assert checkpoint.is_file()

        if how == "delete":
            assert jm.delete_job(job.id)
        elif how == "clear":
            assert jm.clear_completed_jobs() == 1
        else:
            with keep_history_days(30):
                jm._enforce_log_retention()

        assert jm.get_job(job.id) is None
        assert not checkpoint.exists()
        jm.close()

    def test_the_clean_up_removes_only_old_files_no_job_refers_to(self, config_dir):
        jm = JobManager(config_dir=config_dir)
        job, kept = self._interrupted_parked_job(jm)
        job.completed_at = datetime.now(UTC).isoformat()
        orphan = Path(config_dir, "job_checkpoints", write_checkpoint(config_dir, "gone", {"items": [], "state": {}}))
        fresh = Path(config_dir, "job_checkpoints", write_checkpoint(config_dir, "new", {"items": [], "state": {}}))
        old = time.time() - 3600
        for path in (kept, orphan):
            os.utime(path, (old, old))

        with keep_history_days(30):
            jm._enforce_log_retention()

        assert kept.is_file() and fresh.is_file()
        assert not orphan.exists()
        jm.close()


class TestGeneratedPreviewCount:
    """The Dashboard's star card counts every file whose previews were made, removed jobs included."""

    def _finished_job(self, manager, outcome, **job_args):
        job = manager.create_job(**job_args)
        manager.set_job_outcome(job.id, outcome)
        manager.complete_job(job.id)
        return job

    def test_adds_up_generated_files_across_preview_jobs(self, config_dir):
        manager = JobManager(config_dir=config_dir)
        self._finished_job(manager, {"generated": 700, "skipped_bif_exists": 50, "failed": 3, "partly_failed": 2})
        self._finished_job(manager, {"generated": 45})
        manager.create_job()  # no outcome yet

        assert manager.generated_preview_count() == 745

    @pytest.mark.parametrize("kind", [k for k in JOB_KINDS if k != JOB_KIND_PREVIEWS])
    def test_other_job_kinds_are_not_counted(self, config_dir, kind):
        manager = JobManager(config_dir=config_dir)
        self._finished_job(manager, {"generated": 500}, kind=kind)

        assert manager.generated_preview_count() == 0

    def test_count_comes_from_the_saved_jobs_after_a_restart(self, config_dir):
        first = JobManager(config_dir=config_dir)
        self._finished_job(first, {"generated": 1200})
        first.close()

        assert JobManager(config_dir=config_dir).generated_preview_count() == 1200

    @staticmethod
    def _expire(manager, job):
        job.completed_at = (datetime.now(UTC) - timedelta(days=400)).isoformat()
        manager._enforce_log_retention()

    @pytest.mark.parametrize(
        "remove",
        [
            lambda manager, job: manager.delete_job(job.id),
            lambda manager, job: manager.clear_completed_jobs(),
            lambda manager, job: manager.clear_finished_jobs_by_id([job.id]),
            _expire,
        ],
        ids=["deleted", "all cleared", "selected cleared", "expired"],
    )
    def test_a_removed_job_still_counts_now_and_after_restarts(self, config_dir, remove):
        first = JobManager(config_dir=config_dir)
        job = self._finished_job(first, {"generated": 600, "failed": 9})
        remove(first, job)
        assert first.get_job(job.id) is None
        self._finished_job(first, {"generated": 50})
        assert first.generated_preview_count() == 650
        first.close()

        second = JobManager(config_dir=config_dir)
        assert second.generated_preview_count() == 650
        second.clear_completed_jobs()
        second.close()

        assert JobManager(config_dir=config_dir).generated_preview_count() == 650

    def test_a_job_with_a_damaged_count_can_still_be_removed(self, config_dir):
        manager = JobManager(config_dir=config_dir)
        job = self._finished_job(manager, {"generated": "many"})

        assert manager.delete_job(job.id) is True
        assert manager.generated_preview_count() == 0

    @pytest.mark.parametrize("kind", [k for k in JOB_KINDS if k != JOB_KIND_PREVIEWS])
    def test_a_removed_job_of_another_kind_adds_nothing(self, config_dir, kind):
        manager = JobManager(config_dir=config_dir)
        manager.delete_job(self._finished_job(manager, {"generated": 500}, kind=kind).id)

        assert manager.generated_preview_count() == 0

    @pytest.mark.parametrize("write", ["DELETE ON jobs", "INSERT ON totals"])
    def test_a_job_that_stays_on_disk_is_not_counted_twice_after_a_restart(self, config_dir, write):
        """The job's removal and the total are saved together: a failed removal can't count it twice."""
        first = JobManager(config_dir=config_dir)
        job = self._finished_job(first, {"generated": 600})
        with sqlite3.connect(first.jobs_db_path) as other:
            other.execute(f"CREATE TRIGGER full BEFORE {write} BEGIN SELECT RAISE(ABORT, 'disk full'); END")
        first.delete_job(job.id)
        assert first.generated_preview_count() == 600
        first.close()

        second = JobManager(config_dir=config_dir)
        assert second.get_job(job.id) is not None
        assert second.generated_preview_count() == 600
