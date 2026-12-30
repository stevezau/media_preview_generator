"""The state every part of the job manager shares, and saving and announcing a job's changes."""

import sqlite3
import threading
from collections import deque
from datetime import datetime
from typing import Any

from loguru import logger

from .job_models import TERMINAL_STATUSES, Job, WorkerStatus
from .job_storage import JobStorage


class JobManagerBase:
    """The job manager's shared state, set up by ``JobManager.__init__``."""

    config_dir: str
    jobs_file: str
    jobs_db_path: str
    _job_logs_dir: str
    _job_file_results_dir: str
    socketio: Any
    _jobs: dict[str, Job]
    _storage: JobStorage | None
    _lock: threading.RLock
    _log_write_lock: threading.Lock
    _running_job_ids: set
    _publishers_saved_at: dict[str, float]
    _pending_events: deque[tuple[str, dict]]
    _pending_events_lock: threading.Lock
    _event_sender_running: bool
    _job_logs: dict[str, deque]
    _max_log_lines: int
    _file_result_counts: dict[str, dict[str, int]]
    _file_result_counts_lock: threading.Lock
    _file_results_warned_jobs: set[str]
    _worker_statuses: dict[str, WorkerStatus]
    _cancellation_flags: dict[str, bool]
    _pause_flags: dict[str, bool]
    _active_worker_pools: dict[str, Any]
    _retention_timer: threading.Timer | None
    _activity_timer: threading.Timer | None
    _closed: bool
    _interrupted_jobs: list[Job]
    _restored_capacity_chain_ids: set[str]
    _interrupted_retry_chains: list[Job]
    _jobs_load_failed: bool
    _unreadable_job_ids: set[str]
    _removed_jobs_previews: int
    _background_failures: dict[str, str]
    previous_alive_at: datetime | None
    _newest_saved_activity: datetime | None

    def _persist_job(self, job: "Job") -> None:
        """Upsert a single job's row to disk. No-op if storage couldn't open.

        A retry chain's head and its attempts are saved like any job, so Job details keeps a chain's history across
        a restart (see ``_load_jobs``).
        """
        if self._storage is None:
            return
        previous_config = job.config
        reference = None
        if job.status in TERMINAL_STATUSES and job.error != "Job was interrupted by server restart":
            reference = (job.config or {}).get("parked_checkpoint")
            job.config = {
                key: value
                for key, value in (job.config or {}).items()
                if key not in ("parked_checkpoint", "resource_wait")
            }
        try:
            self._storage.upsert(job)
            if reference:
                self._delete_parked_checkpoint(job.id, reference)
        except sqlite3.Error as e:
            job.config = previous_config
            logger.error(
                "Could not persist job {} to {} ({}: {}). Job state will be lost on restart.",
                job.id,
                self.jobs_db_path,
                type(e).__name__,
                e,
            )

    def _delete_parked_checkpoint(self, job_id: str, reference: str) -> None:
        """Remove the checkpoint of a job that no longer needs it."""
        from ..jobs.checkpoints import delete_checkpoint

        try:
            delete_checkpoint(self.config_dir, job_id, reference)
        except (OSError, ValueError) as exc:
            logger.warning("Could not remove the parked checkpoint of job {}: {}", job_id, exc)

    def _persist_delete(self, job_id: str, config: dict | None = None, previews_made: int = 0) -> None:
        """Delete a single job's row from disk, with the files only its config refers to.

        Args:
            job_id: The removed job.
            config: Its config: its saved file list and parked checkpoint go too.
            previews_made: How many files it made previews for; the saved total keeps them.
        """
        if self._storage is None:
            return
        input_reference = (config or {}).get("file_paths_ref")
        parked = (config or {}).get("parked_checkpoint")
        try:
            self._storage.delete(job_id, previews_made)
            if parked:
                self._delete_parked_checkpoint(job_id, parked)
            if (
                input_reference
                and not any((job.config or {}).get("file_paths_ref") == input_reference for job in self._jobs.values())
                and not self._storage.references_file_input(input_reference)
            ):
                from ..audio_jobs.inputs import delete_file_paths

                try:
                    delete_file_paths(self.config_dir, input_reference)
                except (OSError, ValueError) as exc:
                    logger.warning("Couldn't remove the saved file list of deleted job {}: {}", job_id, exc)
        except sqlite3.Error as e:
            logger.error(
                "Could not delete job {} from {} ({}: {}).",
                job_id,
                self.jobs_db_path,
                type(e).__name__,
                e,
            )

    def _emit_event(self, event: str, data: dict) -> None:
        """Emit a SocketIO event without blocking the caller.

        Events are queued and sent by one sender thread at a time, so the processing loop never pauses while data
        is being sent to clients, and clients receive events in the order they were emitted: the page shows the
        last one it got, so a "3/4" arriving after "4/4" would leave it on 3/4.
        """
        if not self.socketio:
            return
        with self._pending_events_lock:
            self._pending_events.append((event, data))
            if self._event_sender_running:
                return
            self._event_sender_running = True
        try:
            threading.Thread(target=self._send_pending_events, name="job-events", daemon=True).start()
        except RuntimeError:
            # No thread to be had (a process limit, usually brief). The events stay queued; the next one starts
            # a sender for all of them. Left set, the flag would stop every later event from being sent.
            with self._pending_events_lock:
                self._event_sender_running = False
            logger.opt(exception=True).debug("Could not start the SocketIO sender thread for {}", event)

    def _send_pending_events(self) -> None:
        """Send queued SocketIO events in order; return once the queue is empty."""
        drained = False
        try:
            while True:
                with self._pending_events_lock:
                    if not self._pending_events:
                        # Cleared under the lock that guards the queue, so an event queued after this starts a sender.
                        self._event_sender_running = False
                        drained = True
                        return
                    event, data = self._pending_events.popleft()
                try:
                    self.socketio.emit(event, data, namespace="/jobs")
                except Exception:
                    logger.opt(exception=True).debug("SocketIO emit failed for {}", event)
        finally:
            if not drained:
                # Ended some other way (an error that isn't an Exception). Left set, the flag would stop every later
                # event from being sent while the queue grows. Not after a normal end: a new sender may be running.
                with self._pending_events_lock:
                    self._event_sender_running = False

    def get_job(self, job_id: str) -> Job | None:
        """Get a job by ID."""
        return self._jobs.get(job_id)

    def get_all_jobs(self) -> list[Job]:
        """Get all jobs."""
        return list(self._jobs.values())

    def merge_job_config(self, job_id: str, updates: dict[str, Any], *, remove: tuple[str, ...] = ()) -> bool:
        """Set (or remove) some keys of a job's stored config, keeping every other key as it is now.

        The read and the write happen under one hold of the manager's lock, so a key another thread writes meanwhile
        (``request_pause`` records a stop-time pause in the config) isn't lost the way a read-then-write would lose it.

        Args:
            job_id: Job identifier.
            updates: Keys to set.
            remove: Keys to take out.

        Returns:
            True when the config was written; False when the job is missing.
        """
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return False
            config = {**(job.config or {}), **updates}
            job.config = {key: value for key, value in config.items() if key not in remove}
            self._persist_job(job)
            self._emit_event("job_updated", job.to_dict())
            return True
