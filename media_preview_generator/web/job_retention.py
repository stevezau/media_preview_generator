"""Removing old jobs and their files, the liveness file, and the timers that drive both."""

import os
import threading
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from loguru import logger

from ..job_kinds import JOB_KIND_PREVIEWS
from ..processing.failures import ProcessingResult
from ..setting_values import whole_number_setting
from ..utils import parse_utc
from . import job_models
from .job_file_results import FileResultsMixin
from .job_models import (
    ACTIVITY_HEARTBEAT_S,
    DEFAULT_JOB_HISTORY_DAYS,
    LAST_ACTIVE_AT,
    LIVENESS_FILE,
    TERMINAL_STATUSES,
    Job,
    JobStatus,
)


def previews_made(job: Job) -> int:
    """How many files a job made previews for; 0 for the other job kinds, or when its saved count isn't a number."""
    made = (job.progress.outcome or {}).get(ProcessingResult.GENERATED.value, 0)
    return made if job.kind == JOB_KIND_PREVIEWS and isinstance(made, int) else 0


class JobRetentionMixin(FileResultsMixin):
    """Forget jobs that have expired and keep the liveness file current."""

    def _delete_job_log_file(self, job_id: str) -> None:
        """Remove the persisted log file for a job if it exists. Caller must hold _lock."""
        path = os.path.join(self._job_logs_dir, f"{job_id}.log")
        try:
            if os.path.isfile(path):
                os.remove(path)
        except OSError as e:
            logger.debug("Could not remove job log file {}: {}", path, e)

    def _forget_job(self, job_id: str) -> None:
        """Remove a job and everything kept under its id, except what it adds to the total of previews made.

        Caller must hold _lock.

        Dropping the cancellation flag is safe: a job that no longer exists counts as cancelled.
        """
        self._delete_job_log_file(job_id)
        self._delete_file_results(job_id)
        self._job_logs.pop(job_id, None)
        self._publishers_saved_at.pop(job_id, None)
        self._pause_flags.pop(job_id, None)
        self._cancellation_flags.pop(job_id, None)
        removed = self._jobs.pop(job_id)
        made = previews_made(removed)
        self._removed_jobs_previews += made
        self._persist_delete(job_id, removed.config, made)

    def _get_job_history_days(self) -> int:
        """Read job_history_days from settings; unreadable, not a number or below 1 reads as the default."""
        try:
            from .settings_manager import get_settings_manager

            stored = get_settings_manager().get("job_history_days", DEFAULT_JOB_HISTORY_DAYS)
        except Exception:
            logger.opt(exception=True).debug("Could not read job_history_days from settings")
            return DEFAULT_JOB_HISTORY_DAYS
        days = whole_number_setting(stored)
        return days if days is not None and days >= 1 else DEFAULT_JOB_HISTORY_DAYS

    def _enforce_log_retention(self) -> None:
        """Delete terminal jobs and their log files older than job_history_days.

        Also removes orphaned log files (no matching job entry).
        Caller must hold _lock.
        """
        days = self._get_job_history_days()
        try:
            cutoff_iso = (datetime.now(UTC) - timedelta(days=days)).isoformat()
        except OverflowError:
            cutoff_iso = ""  # Before the first date Python can hold: nothing is that old.

        expired_ids = []
        for job_id, job in self._jobs.items():
            if job.status not in TERMINAL_STATUSES:
                continue
            ref_time = job.completed_at or job.created_at
            if ref_time and ref_time < cutoff_iso:
                expired_ids.append(job_id)

        if expired_ids:
            for job_id in expired_ids:
                self._forget_job(job_id)
            logger.info("Retention: removed {} job(s) older than {} day(s)", len(expired_ids), days)
            # Reclaim the freelist pages those deletes produced so the
            # .db file shrinks back to live-data size. Cheap with
            # auto_vacuum=INCREMENTAL (only the freelist is rewritten,
            # not the whole table). Goes through the storage layer's
            # connection — JobManager does not own a raw sqlite3 handle.
            if self._storage is not None:
                self._storage.reclaim_space()

        if self._jobs_load_failed:
            return

        self._sweep_ledgers()
        self._sweep_parked_checkpoints()

        # Clean orphaned job log files
        if os.path.isdir(self._job_logs_dir):
            for name in os.listdir(self._job_logs_dir):
                if not name.endswith(".log"):
                    continue
                job_id = name[:-4]
                if job_id not in self._jobs and job_id not in self._unreadable_job_ids:
                    path = os.path.join(self._job_logs_dir, name)
                    try:
                        os.remove(path)
                        logger.debug("Removed orphaned job log: {}", path)
                    except OSError:
                        pass

        # Clean orphaned file-result JSONL files
        if os.path.isdir(self._job_file_results_dir):
            for name in os.listdir(self._job_file_results_dir):
                if not name.endswith(".jsonl"):
                    continue
                job_id = name[:-6]
                if job_id not in self._jobs and job_id not in self._unreadable_job_ids:
                    path = os.path.join(self._job_file_results_dir, name)
                    try:
                        os.remove(path)
                        logger.debug("Removed orphaned file results: {}", path)
                    except OSError:
                        pass

    def _sweep_ledgers(self) -> None:
        """Remove the ledgers of jobs that can no longer resume. Caller must hold _lock.

        Only pending or running jobs resume, and so do the interrupted ones a restart may still revive.
        """
        from ..jobs.ledger import delete_unneeded_ledgers

        needed = {job.id for job in self._jobs.values() if job.status in (JobStatus.PENDING, JobStatus.RUNNING)}
        needed.update(job.id for job in self._interrupted_jobs)
        needed.update(job.id for job in self._interrupted_retry_chains)
        needed.update(self._unreadable_job_ids)
        removed = delete_unneeded_ledgers(self.config_dir, needed)
        if removed:
            logger.info("Retention: removed the saved progress of {} ended job(s)", removed)

    def _sweep_parked_checkpoints(self) -> None:
        """Remove checkpoint files no job refers to. Caller must hold _lock."""
        from ..jobs.checkpoints import delete_unreferenced_checkpoints

        removed = delete_unreferenced_checkpoints(
            self.config_dir,
            {(job.config or {}).get("parked_checkpoint") for job in self._jobs.values()},
            keep_job_ids=self._unreadable_job_ids,
        )
        if removed:
            logger.info("Retention: removed {} checkpoint(s) no job refers to", removed)

    _RETENTION_INTERVAL_SEC = 3600  # 1 hour

    def _start_retention_timer(self) -> None:
        """Start (or restart) the background hourly retention timer."""
        self._stop_retention_timer()
        timer = threading.Timer(self._RETENTION_INTERVAL_SEC, self._retention_tick)
        timer.daemon = True
        timer.start()
        self._retention_timer = timer

    def _stop_retention_timer(self) -> None:
        """Cancel the background retention timer if running."""
        if self._retention_timer is not None:
            self._retention_timer.cancel()
            self._retention_timer = None

    def _retention_tick(self) -> None:
        """Periodic callback: run retention then schedule the next tick."""
        with self._lock:
            if self._closed:  # a tick that fired just before close() still reaches here; cancel() can't stop it
                return
            self._run_guarded("clean up old jobs", self._enforce_log_retention)
            self._start_retention_timer()

    def _run_guarded(self, action: str, work: Callable[[], None]) -> None:
        """Run one round of background work, so that a failure is logged and never stops the caller.

        Args:
            action: What the work does, for the log ("clean up old jobs").
            work: The work.
        """
        try:
            work()
        except Exception as exc:
            failure = f"{type(exc).__name__}: {exc}"
            if self._background_failures.get(action) == failure:
                logger.debug("Couldn't {} again: {}", action, failure)
            else:
                self._background_failures[action] = failure
                logger.opt(exception=True).warning("Couldn't {}: {}. It will be tried again.", action, failure)
        else:
            self._background_failures.pop(action, None)

    def _liveness_path(self) -> str:
        return os.path.join(self.config_dir, LIVENESS_FILE)

    def _remove_stale_liveness_temps(self) -> None:
        """Delete ``last_alive.*.tmp`` files a crashed write left behind (older than a minute, so a live writer is
        safe)."""
        try:
            names = os.listdir(self.config_dir)
        except OSError:
            return
        cutoff = time.time() - 60
        for name in names:
            if not (name.startswith(f"{LIVENESS_FILE}.") and name.endswith(".tmp")):
                continue
            path = os.path.join(self.config_dir, name)
            try:
                if os.path.isfile(path) and os.path.getmtime(path) < cutoff:
                    os.unlink(path)
            except OSError:
                pass

    def _read_liveness(self) -> datetime | None:
        """When the previous run last wrote its liveness file, or None if it is missing or unreadable."""
        try:
            with open(self._liveness_path(), encoding="utf-8") as fh:
                return parse_utc(fh.read().strip())
        except (OSError, ValueError):
            return None

    def write_liveness(self) -> None:
        """Record that the app is alive now, so a restart can tell downtime from time the app was running."""
        path = self._liveness_path()
        # A name per writer: two managers on one folder (a reload) must not write the same temp file.
        tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                fh.write(job_models.utc_now().isoformat())
                fh.flush()
                os.fsync(fh.fileno())
            os.replace(tmp, path)
        except OSError as e:
            logger.debug("Could not write {}: {}", path, e)
            try:
                os.unlink(tmp)
            except OSError:
                pass

    def _note_saved_activity(self, job: Job) -> None:
        """Remember the newest creation, start, heartbeat or finish a saved job shows."""
        config = job.config or {}
        for raw in (job.created_at, job.started_at, config.get(LAST_ACTIVE_AT), job.completed_at):
            when = parse_utc(raw)
            if when is not None and (self._newest_saved_activity is None or when > self._newest_saved_activity):
                self._newest_saved_activity = when

    def age_reference_now(self) -> datetime:
        """The "now" that interrupted work is aged against: the moment the app stopped, if that was earlier.

        Time the app was stopped doesn't count toward a job's age, so a long outage doesn't make every job stale.
        A liveness file older than the newest saved job activity is stale (the app was running then), so the
        reference never falls before that activity.
        """
        now = job_models.utc_now()
        if self.previous_alive_at is None:
            return now
        alive = max(self.previous_alive_at, self._newest_saved_activity or self.previous_alive_at)
        return min(now, alive)

    def _start_activity_timer(self) -> None:
        """Keep crash recovery alive for long tasks with no per-file progress yet."""
        if self._activity_timer is not None:
            self._activity_timer.cancel()
        timer = threading.Timer(ACTIVITY_HEARTBEAT_S, self._activity_tick)
        timer.daemon = True
        self._activity_timer = timer
        timer.start()

    def _activity_tick(self) -> None:
        """Record that the app and its running jobs are alive, then schedule the next heartbeat."""
        if self._closed:
            return
        # The file write (an fsync) stays outside the manager's lock, which progress updates share.
        self._run_guarded("record that the app is running", self.write_liveness)
        with self._lock:
            if self._closed:
                return
            self._run_guarded("save the running jobs' last activity", self._save_running_activity)
            self._start_activity_timer()

    def _save_running_activity(self) -> None:
        """Persist running-job liveness at most once per minute per job. Caller must hold _lock."""
        now = job_models.utc_now()
        for job_id in tuple(self._running_job_ids):
            job = self._jobs.get(job_id)
            if job is None or job.status != JobStatus.RUNNING:
                continue
            last = parse_utc(job.config.get(LAST_ACTIVE_AT))
            if last is not None and 0 <= (now - last).total_seconds() < ACTIVITY_HEARTBEAT_S:
                continue
            job.config[LAST_ACTIVE_AT] = now.isoformat()
            self._persist_job(job)

    def close(self) -> None:
        """Stop the background timers and close jobs.db. Safe to call more than once.

        The timer thread holds this manager, so a manager that's been replaced but never closed stays alive, with
        jobs.db and its WAL and shared-memory files open, for as long as the process runs. After close the manager
        still works in memory; it just stops saving jobs to disk.
        """
        with self._lock:
            self._closed = True
            self._stop_retention_timer()
            if self._activity_timer is not None:
                self._activity_timer.cancel()
                self._activity_timer = None
            if self._storage is not None:
                self._storage.close()
                self._storage = None
