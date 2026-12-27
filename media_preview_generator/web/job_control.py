"""Worker rows, cancel and pause requests, and the worker pool of each running job."""

import os
import time
from dataclasses import replace
from typing import Any

from loguru import logger

from .job_logs import JobLogsMixin
from .job_models import (
    JOB_PAUSE_REASONS,
    PAUSED_BY_SCHEDULE,
    TERMINAL_STATUSES,
    Job,
    JobStatus,
    WorkerStatus,
    is_live_retry_chain,
    job_pause_reasons,
    retry_parent_id_of,
)

# This app's own machine, where a node's id would be (``files_by_node``).
THIS_APP = ""


class JobControlMixin(JobLogsMixin):
    """Stop, pause and watch the work of a running job."""

    def update_worker_status(self, worker_key: str, status: WorkerStatus) -> None:
        """Update status for a worker."""
        with self._lock:
            self._worker_statuses[worker_key] = status

    def get_worker_statuses(self) -> list[WorkerStatus]:
        """Get all worker statuses."""
        with self._lock:
            statuses = []
            for status in self._worker_statuses.values():
                job = self._jobs.get(status.job_id) if status.job_id else None
                # Resolve live pause ownership here, including between progress callbacks.
                reasons = job_pause_reasons(job) if job else set()
                aged_out = status.fallback_until is not None and time.time() >= status.fallback_until
                statuses.append(
                    replace(
                        status,
                        job_kind=job.kind if job else None,
                        # Mirrors job_freeze_check; the dashboard adds Pause all and quiet hours itself.
                        paused="schedule" in reasons,
                        job_paused=bool(reasons),
                        fallback_active=status.fallback_active and not aged_out,
                        fallback_title="" if aged_out else status.fallback_title,
                    )
                )
            return statuses

    def files_by_node(self) -> dict[str, list[dict[str, Any]]]:
        """Node id (or ``THIS_APP``) -> ``[{"title", "kind", "percent"}]`` for each file a worker there holds, in slot
        order."""
        files: dict[str, list[dict[str, Any]]] = {}
        for w in sorted(self.get_worker_statuses(), key=lambda w: w.worker_id):
            if w.status != "processing" or not w.current_file:
                continue
            # A file with no title of its own carries its path there.
            titled = w.current_title and w.current_title != w.current_file
            files.setdefault(w.node["id"] if w.node else THIS_APP, []).append(
                {
                    "title": w.current_title if titled else os.path.basename(w.current_file),
                    "kind": w.job_kind or "",
                    "percent": float(w.progress_percent or 0),
                }
            )
        return files

    def clear_worker_statuses(self) -> None:
        """Clear all worker statuses."""
        with self._lock:
            self._worker_statuses.clear()

    def prune_worker_statuses(self, valid_keys: set[str]) -> None:
        """Remove stale worker statuses not present in the latest snapshot."""
        with self._lock:
            for key in list(self._worker_statuses.keys()):
                if key not in valid_keys:
                    del self._worker_statuses[key]

    def emit_worker_statuses(self) -> None:
        """Emit current worker statuses to connected clients via SocketIO."""
        workers = self.get_worker_statuses()
        self._emit_event(
            "worker_update",
            {"workers": [w.to_dict() for w in workers]},
        )

    def request_cancellation(self, job_id: str) -> bool:
        """Request cancellation of a job."""
        with self._lock:
            if job_id in self._jobs:
                self._cancellation_flags[job_id] = True
                return True
            return False

    def is_cancellation_requested(self, job_id: str) -> bool:
        """Whether a job was cancelled, or no longer exists (deleted or cleared)."""
        # No lock: one dict lookup is atomic, and every check thread asks this several times a file, so waiting for
        # the manager's lock (held by progress updates and log appends) slowed every check.
        return job_id not in self._jobs or self._cancellation_flags.get(job_id, False)

    def clear_cancellation_flag(self, job_id: str) -> None:
        """Clear the cancellation flag for a job."""
        with self._lock:
            if job_id in self._cancellation_flags:
                del self._cancellation_flags[job_id]

    def _set_pause_reasons(self, job: Job, reasons: set[str]) -> None:
        """Update the persisted pause fields and the in-memory pause flag under the manager lock."""
        job.config = dict(job.config or {})
        if reasons:
            job.config[JOB_PAUSE_REASONS] = sorted(reasons)
        else:
            job.config.pop(JOB_PAUSE_REASONS, None)
        if "schedule" in reasons:
            job.config[PAUSED_BY_SCHEDULE] = True
        else:
            job.config.pop(PAUSED_BY_SCHEDULE, None)
        job.paused = bool(reasons)
        self._pause_flags[job.id] = job.paused

    def request_pause(self, job_id: str, *, by_schedule: bool = False) -> bool:
        """Add a manual or schedule hold to a pending/running job without replacing another owner's hold."""
        with self._lock:
            job = self._jobs.get(job_id)
            if not job or job.status not in (JobStatus.PENDING, JobStatus.RUNNING):
                return False
            if is_live_retry_chain(job.config):
                return False
            reasons = job_pause_reasons(job)
            reason = "schedule" if by_schedule else "manual"
            if reason in reasons:
                return False
            reasons.add(reason)
            self._set_pause_reasons(job, reasons)
            self._persist_job(job)
            self._emit_event("job_paused", {"job_id": job_id, "paused": True})
        self.add_log(job_id, f"INFO - {reason.title()} pause requested; no new tasks will start.")
        self._log_pause_change(job, f"paused ({reason})")
        return True

    def request_resume(self, job_id: str, *, only_paused_by_schedule: bool = False) -> bool:
        """Remove this caller's pause cause; a remaining owner keeps the job held.

        A resume by hand also removes a schedule's hold that the schedule will never clear (deleted, turned off, or
        changed so its start ticks no longer resume this job).

        Args:
            job_id: The job.
            only_paused_by_schedule: The caller is the schedule, clearing its own hold.

        Returns:
            True when a hold was removed.
        """
        # Asked before the lock: the schedule manager has its own.
        abandoned = not only_paused_by_schedule and not self._schedule_will_resume(job_id)
        with self._lock:
            job = self._jobs.get(job_id)
            if not job or job.status not in (JobStatus.PENDING, JobStatus.RUNNING):
                return False
            reasons = job_pause_reasons(job)
            ours = {"schedule"} if only_paused_by_schedule else {"manual"} | ({"schedule"} if abandoned else set())
            cleared = sorted(reasons & ours)
            if not cleared:
                return False
            self._set_pause_reasons(job, reasons - ours)
            self._persist_job(job)
            self._emit_event("job_paused" if job.paused else "job_resumed", {"job_id": job_id, "paused": job.paused})
        for reason in cleared:
            self.add_log(job_id, f"INFO - {reason.title()} pause cleared.")
            self._log_pause_change(job, f"resumed ({reason} pause cleared)")
        return True

    def _schedule_will_resume(self, job_id: str) -> bool:
        """Whether the schedule that holds a job, or the retry chain it belongs to, will still resume it."""
        from .scheduler import schedule_will_resume

        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or "schedule" not in job_pause_reasons(job):
                return True
            # A retry carries no schedule id of its own: its chain's head does.
            owner = job if job.parent_schedule_id else self._jobs.get(retry_parent_id_of(job) or "", job)
        return schedule_will_resume(owner)

    @staticmethod
    def _log_pause_change(job: Job, what: str) -> None:
        """One app-log line for a job pause/resume; kept out of the job's own log, which already has its line."""
        from ..jobs.worker import JOB_LOG_SKIP

        logger.bind(**{JOB_LOG_SKIP: True}).info("Job {} ({}) {}", job.id[:8], job.library_name or "(all)", what)

    def is_pause_requested(self, job_id: str) -> bool:
        """Read persistent ownership too, including a job revived before it has a runner."""
        with self._lock:
            job = self._jobs.get(job_id)
            return bool(job_pause_reasons(job)) if job is not None else self._pause_flags.get(job_id, False)

    def clear_pause_flag(self, job_id: str) -> None:
        """Clear pause state for a job, including where the pause came from (``PAUSED_BY_SCHEDULE``).

        Nothing is persisted here: ``complete_job`` and ``cancel_job`` persist the job right after, and the runners'
        own teardown calls this once the job has ended.
        """
        with self._lock:
            self._pause_flags.pop(job_id, None)
            job = self._jobs.get(job_id)
            if job and job.status in TERMINAL_STATUSES:
                job.paused = False
                job.config = {
                    key: value
                    for key, value in (job.config or {}).items()
                    if key not in (PAUSED_BY_SCHEDULE, JOB_PAUSE_REASONS)
                }

    def set_active_worker_pool(self, job_id: str, worker_pool: Any) -> None:
        """Store the active worker pool for a running job."""
        with self._lock:
            self._active_worker_pools[job_id] = worker_pool

    def get_active_worker_pool(self, job_id: str = "") -> Any | None:
        """Get active worker pool for a job, or any running pool.

        Args:
            job_id: Specific job ID, or empty string to return any active pool.

        """
        with self._lock:
            if job_id:
                return self._active_worker_pools.get(job_id)
            # Return the first available pool (shared pool model)
            for pool in self._active_worker_pools.values():
                if pool is not None:
                    return pool
            return None

    def clear_active_worker_pool(self, job_id: str) -> None:
        """Clear active worker pool reference for a job."""
        with self._lock:
            self._active_worker_pools.pop(job_id, None)
