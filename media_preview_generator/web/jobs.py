"""Job management for the web interface.

Provides JobManager class for tracking job state, emitting SocketIO events,
and persisting job data to disk via SQLite.

Each job is one row of jobs.db (see ``JobStorage``). Free-form fields (progress, config, publishers) are JSON
blobs inside their columns, so adding a field there needs no schema change. A jobs.json left by an older install is
imported once and renamed ``jobs.json.imported.bak``.
"""

import json
import os
import sqlite3
import threading
import time
import uuid
from collections import deque
from dataclasses import fields
from datetime import UTC, datetime
from typing import Any, Optional, cast

from loguru import logger

from ..job_kinds import (
    JOB_KIND_PREVIEWS,
    LEDGER_KINDS,
    PRIORITY_NORMAL,
    parse_job_kind,
)
from ..results_versions.registry import REDO_MARKER
from ..shutdown import is_shutting_down
from ..utils import get_config_dir, redact_secrets
from . import job_models
from .job_base import JobManagerBase
from .job_control import JobControlMixin
from .job_file_results import FileResultsMixin
from .job_logs import JobLogsMixin
from .job_models import (
    CHAIN_LIVE_OUTCOMES,
    LAST_ACTIVE_AT,
    PRIORITY_LABELS,
    TERMINAL_STATUSES,
    Job,
    JobStatus,
    chain_waiting_progress,
    is_live_retry_chain,
    is_user_visible_job,
    job_pause_reasons,
    parse_priority,
    retry_parent_id_of,
)
from .job_recovery import JobRecoveryMixin
from .job_retention import JobRetentionMixin, previews_made
from .job_storage import JobStorage

# This module's clock, so a test can freeze it without freezing every other thread's.
_monotonic = time.monotonic
# A scan replaces its per-server counts after every file, up to hundreds a second; saving the job and telling each
# open Jobs page (which then reloads the whole list) that often took CPU from the scan itself. Progress events carry
# the live counts, and finishing, cancelling, parking or stopping the app saves the last ones.
PUBLISHERS_SAVE_INTERVAL_S = 1.0


def _storable_text(text: str) -> str:
    """``text`` with anything UTF-8 can't hold (a file name's undecodable bytes) written as ``\\udcxx`` escapes."""
    return text.encode("utf-8", "backslashreplace").decode("utf-8")


# Sentinel for update_progress kwargs that need to distinguish
# "not passed" from "explicitly set to None" — the existing fields use
# None as "leave alone," but retry_eta needs an explicit clear path.
class _UnsetType:
    pass


_UNSET = _UnsetType()


def _retry_child_ids_of(parent_id: str, jobs: "dict[str, Job]") -> list[str]:
    """IDs of every retry child belonging to ``parent_id``. Caller must hold the JobManager lock."""
    return [jid for jid, j in jobs.items() if retry_parent_id_of(j) == parent_id]


class JobManager(JobRecoveryMixin, JobControlMixin, JobLogsMixin, JobRetentionMixin, FileResultsMixin, JobManagerBase):
    """Manages job queue and state for the web interface.

    Provides methods for creating, updating, and querying jobs,
    as well as emitting SocketIO events for real-time updates.
    """

    def __init__(self, config_dir: str = "/config", socketio=None):
        """Initialize job manager with config directory and optional SocketIO instance."""
        self.config_dir = config_dir
        # Legacy path, kept on the instance only so the legacy-import code
        # path can find any old jobs.json that's still on disk.
        self.jobs_file = os.path.join(config_dir, "jobs.json")
        self.jobs_db_path = os.path.join(config_dir, "jobs.db")
        self._job_logs_dir = os.path.join(config_dir, "logs", "jobs")
        self._job_file_results_dir = os.path.join(config_dir, "logs", "job_file_results")
        self.socketio = socketio
        self._jobs = {}
        self._storage = None
        self._lock = threading.RLock()
        self._log_write_lock = threading.Lock()
        self._running_job_ids = set()
        self._publishers_saved_at = {}

        # SocketIO events waiting to be sent, oldest first, and whether a sender thread is draining them.
        self._pending_events = deque()
        self._pending_events_lock = threading.Lock()
        self._event_sender_running = False

        # Job log lines go to files under _job_logs_dir; here are the ones a file couldn't take.
        self._job_logs = {}
        self._max_log_lines = 500

        # Per-job, per-outcome file-results JSONL counter — keyed by
        # ``job_id`` -> ``{outcome: count}``. Lazily seeded from disk on
        # the first record_file_result call. Without this, the cap check
        # would re-scan the JSONL on EVERY append and a 100k-item scan
        # past the cap would do ~95k * O(5k) = 475M file reads.
        #
        # Per-outcome (not a single total) so a flood of ``generated``
        # rows can't push out the (typically rare) ``failed`` /
        # ``skipped_file_not_found`` / ``unresolved_vendor`` rows the
        # user actually wants to filter to. Before this shape change,
        # filtering the Files panel to "failed" on a 100k-item scan
        # returned zero even when the job's aggregate counter showed
        # failures — every failure row had been dropped past the cap.
        self._file_result_counts = {}
        self._file_result_counts_lock = threading.Lock()
        # Jobs already warned that a row couldn't be written: a full config disk loses every row of a job.
        self._file_results_warned_jobs = set()

        # Worker status tracking
        self._worker_statuses = {}

        # Cancellation flags
        self._cancellation_flags = {}
        self._pause_flags = {}
        self._active_worker_pools = {}

        # Background retention timer
        self._retention_timer = None
        self._activity_timer = None
        self._closed = False
        self._interrupted_jobs = []
        self._restored_capacity_chain_ids = set()
        # Chain Jobs that were in PENDING/RUNNING at load time. The
        # retry children that drive the chain are real Jobs and are
        # revived by the generic ``_requeue_interrupted_on_startup``
        # path; this list lets the app's boot phase reconcile the
        # remaining "chain head with no living child" cases. Surfaced
        # via ``consume_interrupted_retry_chains()``.
        self._interrupted_retry_chains = []

        # Set when the saved jobs could not be read: an empty job list then says nothing about which logs are orphans.
        self._jobs_load_failed = False
        # Saved jobs this build couldn't read: not loaded, but their logs and results are not orphans either.
        self._unreadable_job_ids = set()
        self._removed_jobs_previews = 0
        # The last failure of each piece of background work, so a repeating one is warned about once.
        self._background_failures = {}

        # When the previous run last wrote its liveness file; read before this run's first write.
        self.previous_alive_at = self._read_liveness()
        # The newest activity the saved jobs show, read before the load below stamps interrupted jobs with the boot
        # time. A stale liveness file can't make the app look stopped earlier than this.
        self._newest_saved_activity = None
        self._remove_stale_liveness_temps()
        self.write_liveness()

        # Load existing jobs from disk
        self._load_jobs()
        try:
            os.makedirs(self._job_logs_dir, exist_ok=True)
            os.makedirs(self._job_file_results_dir, exist_ok=True)
        except OSError as e:
            logger.warning(
                "Could not create the job-logs directory at {} ({}: {}). "
                "Jobs will still run, but per-job log lines won't be saved to disk: "
                "they'll only show in Job details while the job is running. "
                "Check the config directory is writable (Docker: confirm volume mount permissions and PUID/PGID).",
                self._job_logs_dir,
                type(e).__name__,
                e,
            )
        with self._lock:
            self._run_guarded("clean up old jobs", self._enforce_log_retention)
        self._start_retention_timer()
        self._start_activity_timer()

    def set_socketio(self, socketio) -> None:
        """Set the SocketIO instance for real-time updates."""
        self.socketio = socketio

    def _load_jobs(self) -> None:
        """Open the SQLite store, import any legacy jobs.json once, hydrate cache.

        Any RUNNING job from the previous process becomes FAILED with a clear error, and PENDING jobs join
        self._interrupted_jobs so the app can offer to revive them.
        """
        try:
            self._storage = JobStorage(self.jobs_db_path)
        except sqlite3.Error as e:
            logger.error(
                "Could not open jobs database at {} ({}: {}). "
                "Jobs will run this session but their state will not survive a restart. "
                "Check that the config directory is writable (Docker: confirm volume mount + PUID/PGID).",
                self.jobs_db_path,
                type(e).__name__,
                e,
            )
            self._storage = None
            self._jobs_load_failed = True
            return

        self._maybe_import_legacy_json()

        try:
            stored_jobs = self._storage.all_jobs()
            self._removed_jobs_previews = self._storage.removed_jobs_previews()
        except sqlite3.Error as e:
            logger.error(
                "Could not read jobs from {} ({}: {}). Starting this session with an empty jobs list: "
                "your history is still on disk and should reappear on the next clean start.",
                self.jobs_db_path,
                type(e).__name__,
                e,
            )
            self._jobs_load_failed = True
            return
        self._unreadable_job_ids = set(self._storage.unreadable_ids)

        needs_resave: list[Job] = []
        boot_time = job_models.utc_now()
        for job in stored_jobs:
            self._note_saved_activity(job)
            if job.status == JobStatus.RUNNING:
                # Older releases had no heartbeat. Only this job's pre-existing
                # activity log can extend its age; boot-time database writes cannot.
                if LAST_ACTIVE_AT not in job.config:
                    try:
                        activity = datetime.fromtimestamp(
                            os.path.getmtime(os.path.join(self._job_logs_dir, f"{job.id}.log")), UTC
                        )
                        if activity <= boot_time:
                            job.config[LAST_ACTIVE_AT] = activity.isoformat()
                    except OSError:
                        pass

            # A retry chain's head in PENDING/RUNNING is kept for resume, not failed: its retries are real jobs the
            # requeue path revives, and the boot reconciler fails a head that has none left.
            if job.config.get("is_retry_chain") and job.status in (JobStatus.PENDING, JobStatus.RUNNING):
                if job.status == JobStatus.RUNNING:
                    # RUNNING means a retry child was mid-dispatch when
                    # the process died. Recover the chain as PENDING so
                    # the boot reconciler treats the absent dispatch as
                    # "needs the next retry child to resume" rather than
                    # leaving the row stuck claiming work is in flight.
                    job.status = JobStatus.PENDING
                    # Ensure retry_eta exists so the chip has a
                    # countdown to show until the next retry child
                    # comes back online — default to "now" if it was
                    # cleared by the running transition.
                    if not job.progress.retry_eta:
                        job.progress.retry_eta = datetime.now(UTC).isoformat()
                    job.progress.current_item = ""
                    needs_resave.append(job)
                self._interrupted_retry_chains.append(job)
                self._jobs[job.id] = job
                continue

            # Mark any "running" jobs as failed on startup (interrupted by
            # restart/crash).
            if job.status == JobStatus.RUNNING:
                logger.warning(
                    "Job {} was still running when the app last shut down: marking it as failed. "
                    "If Restart interrupted jobs is on (Settings → Processing options → Restart recovery), it starts again shortly; "
                    "otherwise re-run it from the Dashboard when you're ready.",
                    job.id,
                )
                job.status = JobStatus.FAILED
                job.error = "Job was interrupted by server restart"
                job.completed_at = datetime.now(UTC).isoformat()
                needs_resave.append(job)
                self._interrupted_jobs.append(job)
            elif job.status == JobStatus.PENDING:
                self._interrupted_jobs.append(job)
            self._jobs[job.id] = job

        if self._interrupted_retry_chains:
            logger.info(
                "Found {} retry-chain Job(s) interrupted by restart: keeping PENDING; "
                "the boot reconciler will check each for a living retry child.",
                len(self._interrupted_retry_chains),
            )

        for job in needs_resave:
            self._persist_job(job)

        logger.info("Loaded {} jobs from {}", len(self._jobs), self.jobs_db_path)
        if self._interrupted_jobs:
            logger.info("Found {} interrupted/pending job(s) from previous run", len(self._interrupted_jobs))

    def _maybe_import_legacy_json(self) -> None:
        """One-shot import of legacy jobs.json into the SQLite store.

        Only runs when the DB is empty (so a manually restored jobs.json
        doesn't double-import on top of an existing DB). After import, the
        legacy file is renamed ``jobs.json.imported.bak`` so we never try
        again. Unknown keys are dropped, and one bad record never blocks the rest.
        """
        legacy = self.jobs_file
        if not os.path.exists(legacy):
            return
        if self._storage is None or self._storage.row_count() > 0:
            return

        try:
            with open(legacy) as f:
                data = json.load(f)
        except (OSError, ValueError) as e:
            logger.warning(
                "Could not import legacy {} ({}: {}). Starting with an empty jobs DB.",
                legacy,
                type(e).__name__,
                e,
            )
            return

        entries = data.get("jobs", []) if isinstance(data, dict) else None
        if not isinstance(entries, list):
            logger.warning(
                "Could not import legacy {}: it has no list of jobs. Starting with an empty jobs DB.", legacy
            )
            return

        _job_field_names = {f.name for f in fields(Job)}
        imported = skipped = 0
        for job_data in entries:
            if not isinstance(job_data, dict):
                skipped += 1
                logger.warning("Skipping an entry that is not a job during legacy import.")
                continue
            try:
                filtered = {k: v for k, v in job_data.items() if k in _job_field_names}
                job = Job(**filtered)
                self._storage.upsert(job)
                imported += 1
            except (TypeError, KeyError, ValueError, AttributeError, sqlite3.Error) as exc:
                # AttributeError covers untrusted-data shapes like progress="str"
                # — Job.__post_init__ keeps it as a string, then to_dict() trips.
                skipped += 1
                logger.warning(
                    "Skipping job {} during legacy import ({}: {}).",
                    job_data.get("id", "<no id>"),
                    type(exc).__name__,
                    exc,
                )

        archive = legacy + ".imported.bak"
        try:
            os.replace(legacy, archive)
        except OSError as exc:
            logger.warning("Imported {} jobs but could not rename {} → {}: {}", imported, legacy, archive, exc)

        logger.info(
            "Imported {} job(s) from {} into {} ({} skipped). Legacy file preserved at {}.",
            imported,
            legacy,
            self.jobs_db_path,
            skipped,
            archive,
        )

    def emit_processing_paused_changed(self, paused: bool) -> None:
        """Emit event when global processing pause state changes."""
        self._emit_event("processing_paused_changed", {"paused": paused})

    def create_job(
        self,
        library_id: str | None = None,
        library_name: str = "",
        config: dict[str, Any] | None = None,
        priority: int = PRIORITY_NORMAL,
        server_id: str | None = None,
        server_name: str | None = None,
        server_type: str | None = None,
        parent_schedule_id: str = "",
        kind: str = JOB_KIND_PREVIEWS,
    ) -> Job:
        """Create a new job.

        Args:
            library_id: Library section ID (vendor-specific).
            library_name: Human-readable library name.
            config: Job configuration overrides.
            priority: Dispatch priority (1=high, 2=normal, 3=low).
            server_id: Configured media-server id this job targets (optional).
            server_name: Display name of the targeted server (optional).
            server_type: Vendor type — "plex" / "emby" / "jellyfin".
            parent_schedule_id: id of the schedule that spawned this job.
                Empty for manual / webhook-triggered jobs. Used
                for pause-on-stop-time and resume-on-next-start lookups.
            kind: Job kind (``job_kinds.JOB_KINDS``).
        """
        with self._lock:
            if parse_job_kind(kind) in LEDGER_KINDS:
                from ..audio_jobs.inputs import store_file_paths

                config = store_file_paths(self.config_dir, config or {})
            job = Job(
                id=str(uuid.uuid4()),
                library_id=library_id,
                library_name=library_name,
                server_id=server_id,
                server_name=server_name,
                server_type=server_type,
                config=config or {},
                priority=parse_priority(priority),
                parent_schedule_id=parent_schedule_id or "",
                kind=parse_job_kind(kind),
            )
            self._jobs[job.id] = job
            self._persist_job(job)
            self._emit_event("job_created", job.to_dict())
        from ..jobs.worker import JOB_LOG_SKIP

        # The app log's one trace of a job that never starts. Kept out of job logs: a job that queues a retry or a
        # follow-up runs this on its own thread, and its job log is for its user.
        logger.bind(**{JOB_LOG_SKIP: True}).info(
            "Created {} job {} for library {} (server={})",
            job.kind,
            job.id,
            library_name or "(all)",
            server_name or server_id or "(all)",
        )
        return job

    def get_pending_jobs(self) -> list[Job]:
        """Get all pending jobs."""
        # Under the lock: webhook threads create jobs while others list them, and iterating the dict while it
        # grows raises "dictionary changed size during iteration".
        with self._lock:
            return [j for j in self._jobs.values() if j.status == JobStatus.PENDING]

    def get_running_job(self) -> Job | None:
        """Get a currently running job (first found).

        For backward compatibility. Prefer ``get_running_jobs`` when
        multiple jobs may run concurrently.
        """
        with self._lock:
            for jid in list(self._running_job_ids):
                job = self._jobs.get(jid)
                if job and job.status == JobStatus.RUNNING:
                    return job
        return None

    def get_running_jobs(self) -> list[Job]:
        """Get all currently running jobs."""
        with self._lock:
            return [
                self._jobs[jid]
                for jid in self._running_job_ids
                if jid in self._jobs and self._jobs[jid].status == JobStatus.RUNNING
            ]

    def dismiss_chapter_warning(self, job_id: str) -> bool:
        """Hide a job's chapter warning until it completes again.

        The warning check and the write share one hold of the lock, so a retry re-arming the job meanwhile can't be
        marked. The saved value is the completion time it was dismissed at.

        Args:
            job_id: Job identifier.

        Returns:
            True when the job had a warning and is now dismissed.
        """
        from .job_details import job_has_chapter_warning

        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or not job_has_chapter_warning(job):
                return False
            return self.merge_job_config(job_id, {"chapter_warning_dismissed": job.completed_at})

    def update_job_config_if_pending(self, job_id: str, updates: dict[str, Any]) -> bool:
        """Set some keys of a job's stored config only while it is still PENDING, keeping every other key as it is now.

        The status check and the write happen under one hold of the manager's lock, so a cancel (or a start) can't
        land between them: files joining a waiting job are never written into a job that will no longer run them.

        Args:
            job_id: Job identifier.
            updates: Keys to set.

        Returns:
            True when the config was written; False when the job is missing or no longer pending.
        """
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.status != JobStatus.PENDING:
                return False
            job.config = {**(job.config or {}), **updates}
            self._persist_job(job)
            self._emit_event("job_updated", job.to_dict())
            return True

    def update_job_library_name(self, job_id: str, library_name: str) -> None:
        """Update the displayed ``library_name`` of an existing job.

        Used by the Job-at-batch-open webhook flow to flip the title from
        the first-webhook's media name to ``"N files"`` once a debounce
        batch picks up additional paths.
        """
        with self._lock:
            job = self._jobs.get(job_id)
            if job and job.library_name != library_name:
                job.library_name = library_name
                self._persist_job(job)
                self._emit_event("job_updated", job.to_dict())

    def update_job_priority(self, job_id: str, priority: int) -> Job | None:
        """Update the dispatch priority of a job.

        Args:
            job_id: Job identifier.
            priority: New priority value (1=high, 2=normal, 3=low).

        Returns:
            The updated Job, or None if not found.
        """
        priority = parse_priority(priority)
        with self._lock:
            job = self._jobs.get(job_id)
            if not job:
                return None
            previous = job.priority
            job.priority = priority
            self._persist_job(job)
            self._emit_event("job_updated", job.to_dict())
        if previous != priority:
            logger.info(
                "Job {} ({}) priority changed: {} -> {}",
                job_id[:8],
                job.library_name or "(all)",
                PRIORITY_LABELS[previous].title(),
                PRIORITY_LABELS[priority].title(),
            )
        return job

    def start_job(self, job_id: str) -> Job | None:
        """Mark a job as started.

        Idempotent: if the job is already running, this is a no-op.  The
        existing ``started_at`` timestamp is preserved so wall-clock
        duration reflects when the worker thread began, not when items
        were first dispatched.  A cancelled job stays cancelled: its runner
        can reach here after a long file listing the user cancelled during.
        """
        started = False
        with self._lock:
            job = self._jobs.get(job_id)
            if job and job.status not in (JobStatus.RUNNING, JobStatus.CANCELLED):
                job.status = JobStatus.RUNNING
                self._set_pause_reasons(job, job_pause_reasons(job))
                job.started_at = job.started_at or datetime.now(UTC).isoformat()
                job.config[LAST_ACTIVE_AT] = job_models.utc_now().isoformat()
                self._running_job_ids.add(job_id)
                self._persist_job(job)
                self._emit_event("job_started", job.to_dict())
                started = True
        if started:
            logger.info("Started job {}", job_id)
        return job

    def _mirror_chain_resource_wait(self, job: Job, wait: dict) -> None:
        """A hidden attempt's capacity wait belongs on its visible chain head too (manager lock held)."""
        parent = self._jobs.get(cast(str, (job.config or {}).get("parent_job_id")))
        if parent is None or not is_live_retry_chain(parent.config) or parent.status is JobStatus.CANCELLED:
            return
        parent.status = JobStatus.PENDING
        parent.config = {**parent.config, "resource_wait": dict(wait)}
        parent.progress.current_item = wait["reason"]
        parent.progress.retry_eta = None
        parent.progress.retry_wait_total = None
        self._running_job_ids.discard(parent.id)
        self._persist_job(parent)
        self._emit_event("job_updated", parent.to_dict())

    def mark_resource_wait(self, job_id: str, reason: str, next_eligible: str | None = None) -> bool:
        """Persist an intentional capacity wait without changing attempts or pause ownership."""
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.status not in (JobStatus.PENDING, JobStatus.RUNNING):
                return False
            wait = {"reason": reason, "next_eligible": next_eligible}
            if (job.config or {}).get("resource_wait") == wait:
                return True
            job.config = {**(job.config or {}), "resource_wait": wait}
            job.progress.current_item = reason
            self._mirror_chain_resource_wait(job, wait)
            self._persist_job(job)
            self._emit_event("job_updated", job.to_dict())
            return True

    def park_job(self, job_id: str, checkpoint_ref: str, reason: str, next_eligible: str | None = None) -> bool:
        """Durably park a drained job before its dispatcher state or admission slot can be released.

        Raises:
            RuntimeError: Persistent job storage is unavailable.
            sqlite3.Error: The checkpoint reference could not be committed. The live job remains intact.
        """
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.status not in (JobStatus.PENDING, JobStatus.RUNNING):
                return False
            if not self._storage:
                raise RuntimeError("Cannot park safely without persistent job storage")
            old_status, old_config = job.status, job.config
            job.config = {
                **(job.config or {}),
                "parked_checkpoint": checkpoint_ref,
                "resource_wait": {"reason": reason, "next_eligible": next_eligible},
            }
            job.status = JobStatus.PENDING
            try:
                self._storage.upsert(job)
            except Exception:
                job.status, job.config = old_status, old_config
                raise
            self._running_job_ids.discard(job_id)
            self._mirror_chain_resource_wait(job, job.config["resource_wait"])
            self._emit_event("job_updated", job.to_dict())
            return True

    def resume_parked_job(self, job_id: str) -> Job | None:
        """Resume the same job with its committed checkpoint, counters, start time and holds intact."""
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.status not in (JobStatus.PENDING, JobStatus.RUNNING):
                return None
            job.config = dict(job.config or {})
            job.config.pop("resource_wait", None)
            return self.start_job(job_id)

    def set_publishers(self, job_id: str, publisher_rows: list[dict]) -> None:
        """Replace the per-server publisher aggregate on a job.

        The dispatcher rebuilds a fixed-size per-server summary (one entry per server_id) on every task and
        overwrites the field, which keeps job.publishers bounded by
        the number of registered media servers, not by file count.
        Saved and announced at most once per ``PUBLISHERS_SAVE_INTERVAL_S``
        per job; the in-memory rows are always the latest.
        """
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return
            job.publishers = list(publisher_rows or [])
            now = _monotonic()
            saved_at = self._publishers_saved_at.get(job_id)
            # A job that already ended (a check finishing after a cancel) isn't saved again by anything else.
            ended = job.status in TERMINAL_STATUSES
            if not ended and saved_at is not None and now - saved_at < PUBLISHERS_SAVE_INTERVAL_S:
                return
            self._publishers_saved_at[job_id] = now
            self._persist_job(job)
            self._emit_event("job_updated", job.to_dict())

    def update_progress(
        self,
        job_id: str,
        percent: float | None = None,
        current_item: str | None = None,
        total_items: int | None = None,
        processed_items: int | None = None,
        speed: str | None = None,
        current_file: str | None = None,
        current_files: list[str] | None = None,
        file_started: str | None = None,
        file_finished: str | None = None,
        retry_eta: str | None | _UnsetType = _UNSET,
        retry_wait_total: int | None | _UnsetType = _UNSET,
    ) -> Job | None:
        """Update job progress."""
        with self._lock:
            job = self._jobs.get(job_id)
            if job:
                if percent is not None:
                    job.progress.percent = percent
                # A cancelled job has no current step; a late update from its runner mustn't give it one.
                if current_item is not None and job.status is not JobStatus.CANCELLED:
                    job.progress.current_item = current_item
                if total_items is not None:
                    job.progress.total_items = total_items
                if processed_items is not None:
                    job.progress.processed_items = processed_items
                if speed is not None:
                    job.progress.speed = speed
                if current_file is not None:
                    job.progress.current_file = current_file
                if current_files is not None:
                    job.progress.current_files = list(current_files)
                # One entry per active slot keeps duplicate paths active until their last slot finishes.
                if file_started is not None:
                    job.progress.current_files.append(file_started)
                if file_finished is not None and file_finished in job.progress.current_files:
                    job.progress.current_files.remove(file_finished)
                # Sentinel-default lets callers explicitly set retry_eta
                # back to None to clear the countdown — `None` already
                # means "leave it alone" for the other fields.
                if retry_eta is not _UNSET:
                    job.progress.retry_eta = cast("str | None", retry_eta)
                if retry_wait_total is not _UNSET:
                    job.progress.retry_wait_total = cast("int | None", retry_wait_total)

                # Emit progress event (don't save to disk on every update).
                # Include the per-server publisher aggregate so the Job UI's
                # per-server breakdown refreshes live on every progress tick
                # instead of only on the slower job_updated/full-reload cycle.
                self._emit_event(
                    "job_progress",
                    {
                        "job_id": job_id,
                        "kind": job.kind,
                        "progress": chain_waiting_progress(job) or job.progress.to_dict(),
                        "publishers": list(job.publishers or []),
                    },
                )
            return job

    def set_job_outcome(self, job_id: str, outcome: dict[str, int]) -> Optional["Job"]:
        """Store the per-file processing outcome breakdown on a job.

        Args:
            job_id: Job identifier.
            outcome: Dict mapping outcome key strings (ProcessingResult values or a job kind's outcome keys) to counts.

        """
        with self._lock:
            job = self._jobs.get(job_id)
            if job:
                job.progress.outcome = outcome
            return job

    def generated_preview_count(self) -> int:
        """How many files preview jobs made previews for, jobs since removed from the history included.

        A file counts once per job however many servers it went to. A file made again by a later job counts again.
        """
        with self._lock:
            return self._removed_jobs_previews + sum(previews_made(job) for job in self._jobs.values())

    def set_job_cpu_fallback_files(self, job_id: str, count: int) -> Optional["Job"]:
        """Store how many of a job's files ran on the CPU because the GPU failed.

        Args:
            job_id: Job identifier.
            count: Files so far (``JobTracker.cpu_fallback_files``).

        Returns:
            The job, or None when there's no such job.
        """
        with self._lock:
            job = self._jobs.get(job_id)
            if job:
                job.progress.cpu_fallback_files = count
            return job

    def set_job_slow_path_files(self, job_id: str, count: int, interval: int) -> Optional["Job"]:
        """Store how many of a job's files needed a slow decode, and the thumbnail interval they ran with.

        Args:
            job_id: Job identifier.
            count: Files so far (``JobTracker.slow_path_files``).
            interval: The thumbnail interval in seconds (``JobTracker.slow_path_interval``).

        Returns:
            The job, or None when there's no such job.
        """
        with self._lock:
            job = self._jobs.get(job_id)
            if job:
                job.progress.slow_path_files = count
                job.progress.slow_path_interval = interval
            return job

    def set_marker_sources(self, job_id: str, counts: dict[str, dict[str, int]]) -> Optional["Job"]:
        """Store an Intro & Credits job's "Decided by" counts; the next progress event and the finished job carry them.

        Args:
            job_id: Job identifier.
            counts: Files per marker type and source group (``markers.source_counts.DecidedByTally.snapshot``).

        Returns:
            The job, or None when there's no such job.
        """
        with self._lock:
            job = self._jobs.get(job_id)
            if job:
                job.progress.marker_sources = counts
            return job

    def complete_job(
        self,
        job_id: str,
        error: str | None = None,
        warning: str | None = None,
    ) -> Job | None:
        """Mark a job as completed, completed-with-warning, or failed.

        Args:
            job_id: Job identifier.
            error: If set, marks job as FAILED (red badge).
            warning: If set (and error is not), marks job as COMPLETED with a
                     warning message (amber badge in UI). The warning text is
                     stored in `job.error` so the UI can display it.

        """
        # Stored, served by GET /api/jobs and logged: exception text in it can carry a server URL with its token.
        # A file name in it can hold bytes SQLite won't take.
        error = _storable_text(redact_secrets(error)) if error else error
        warning = _storable_text(redact_secrets(warning)) if warning else warning
        log_msg = None
        log_level = "info"
        with self._lock:
            job = self._jobs.get(job_id)
            if job:
                if (error or warning) and is_shutting_down() and job.status == JobStatus.RUNNING:
                    # A stop kills FFmpeg along with the app, so files that failed or warned now are mostly victims of
                    # it. Staying RUNNING lets requeue_interrupted_jobs revive the job on the next start.
                    log_msg = f"Job {job_id} left running: the app is shutting down ({error or warning})"
                    log_level = "warning"
                    self._persist_job(job)
                elif job.status == JobStatus.CANCELLED:
                    self.clear_pause_flag(job_id)
                    self.clear_cancellation_flag(job_id)
                    self.clear_active_worker_pool(job_id)
                    self._persist_job(job)
                    log_msg = f"Job {job_id} already cancelled; skipping completion update"
                    # Early return after logging outside the lock
                elif (
                    job.config.get("is_retry_chain")
                    and job.status in (JobStatus.PENDING, JobStatus.RUNNING)
                    and job.config.get("last_outcome") in CHAIN_LIVE_OUTCOMES
                ):
                    # The retry chain owns this job's lifecycle: ``upsert_retry_chain_job`` lands the final status,
                    # and this call must not overwrite PENDING with COMPLETED. The ``last_outcome`` test keeps a copied
                    # ``is_retry_chain`` flag (issue #242) from leaving a job RUNNING with no chain to finish it.
                    #
                    # The dispatch is done, so its worker bookkeeping is still cleared here; the chain's own final
                    # updates don't clear it.
                    self._running_job_ids.discard(job_id)
                    self.clear_pause_flag(job_id)
                    self.clear_cancellation_flag(job_id)
                    self.clear_active_worker_pool(job_id)
                    self._persist_job(job)
                    log_msg = (
                        f"Job {job_id} dispatch finished but chain is active; "
                        f"skipping worker completion update (chain drives lifecycle)"
                    )
                    log_level = "debug"  # bookkeeping: the job's own log already announced the retry
                else:
                    job.completed_at = datetime.now(UTC).isoformat()
                    if error:
                        job.status = JobStatus.FAILED
                        job.error = error
                        job.paused = False
                        self._emit_event("job_failed", job.to_dict())
                        log_msg = f"Job {job_id} failed: {error}"
                        log_level = "error"
                    elif warning:
                        job.status = JobStatus.COMPLETED
                        job.error = warning
                        job.paused = False
                        job.progress.percent = 100.0
                        self._emit_event("job_completed", job.to_dict())
                        log_msg = f"Job {job_id} completed with warnings: {warning}"
                    else:
                        job.status = JobStatus.COMPLETED
                        job.paused = False
                        job.progress.percent = 100.0
                        self._emit_event("job_completed", job.to_dict())
                        log_msg = f"Job {job_id} completed successfully"

                    self._running_job_ids.discard(job_id)
                    self.clear_pause_flag(job_id)
                    self.clear_cancellation_flag(job_id)
                    self.clear_active_worker_pool(job_id)
                    self._persist_job(job)

        if log_msg:
            getattr(logger, log_level)(log_msg)
        if job is not None and job.status == JobStatus.COMPLETED and (job.config or {}).get(REDO_MARKER):
            try:
                from ..results_versions.actions import mark_redone_if_clean

                mark_redone_if_clean(job)
            except Exception as exc:
                logger.warning("Couldn't record that the redo of older results finished: {}", exc)
        return job

    def cancel_job(self, job_id: str) -> Job | None:
        """Cancel a job.

        Leaves the cancellation flag set. A PENDING job can already have a thread (waiting for a slot or for a
        worker), so the flag's lifetime belongs to ``run_job``, whose ``finally`` block clears it. A flag for a job
        with no thread is harmless: ids are UUIDs.
        """
        job, _reason = self._cancel_job(job_id, active_only=False)
        return job

    def cancel_job_if_active(self, job_id: str) -> tuple[Job | None, str | None]:
        """Cancel a job only if it is still PENDING or RUNNING, deciding under the manager lock.

        What the Cancel button does, for one job or several. A job that finished after
        the caller looked at it gets no cancellation flag or "Cancellation requested
        by user" log line. Cancelling a retry-chain head also cancels its pending or
        running retries.

        Args:
            job_id: Id of the job to cancel.

        Returns:
            ``(job, None)`` when cancelled; ``(job_or_None, reason)`` when skipped,
            with reason ``not_found`` or ``not_active (<status>)``.
        """
        return self._cancel_job(job_id, active_only=True)

    def _cancel_job(self, job_id: str, active_only: bool) -> tuple[Job | None, str | None]:
        """Shared body of ``cancel_job`` / ``cancel_job_if_active``."""
        cancelled = False
        cancel_children_of_chain: str | None = None
        with self._lock:
            job = self._jobs.get(job_id)
            if active_only:
                if job is None:
                    return None, "not_found"
                if job.status not in (JobStatus.PENDING, JobStatus.RUNNING):
                    return job, f"not_active ({job.status.value})"
                self.request_cancellation(job_id)
                self.add_log(job_id, "WARNING - Cancellation requested by user")
            if job and job.status in (JobStatus.PENDING, JobStatus.RUNNING):
                self._mark_cancelled(job)
                cancelled = True
                # Cascade for retry-chain rows: mark any pending retry
                # child Jobs (is_retry=true, parent_job_id=chain.id) as
                # CANCELLED so the chain doesn't continue spawning new
                # attempts. The retry Job's thread polls
                # ``is_cancellation_requested`` inside the backoff loop
                # and bails before acquiring the gate. Captured here for
                # use outside the lock — request_cancellation flips a
                # flag the in-flight thread polls.
                if job.config.get("is_retry_chain"):
                    cancel_children_of_chain = job.id
        # Outside the JobManager lock: cancel retry children. They live
        # on their own threads; setting the cancellation flag is enough
        # to make the backoff loop bail.
        if cancel_children_of_chain:
            child_jobs: list[Job] = []
            with self._lock:
                for j in self._jobs.values():
                    if (
                        j.config.get("is_retry")
                        and j.config.get("parent_job_id") == cancel_children_of_chain
                        and j.status in (JobStatus.PENDING, JobStatus.RUNNING)
                    ):
                        child_jobs.append(j)
            for child in child_jobs:
                # Signal cancellation first so the in-flight thread's
                # backoff-wait poller picks it up, then flip the row to
                # CANCELLED for any thread that's already past the wait.
                self.request_cancellation(child.id)
                with self._lock:
                    if child.status in (JobStatus.PENDING, JobStatus.RUNNING):
                        self._mark_cancelled(child, error="Parent retry chain was cancelled.")
        if cancelled:
            logger.info("Cancelled job {}", job_id)
        return job, None

    def _mark_cancelled(self, job: Job, error: str | None = None) -> None:
        """Move an unfinished job to CANCELLED, save it and announce it. Caller must hold _lock."""
        job.status = JobStatus.CANCELLED
        if error:
            job.error = error
        job.paused = False
        job.completed_at = datetime.now(UTC).isoformat()
        job.progress.retry_eta = None
        job.progress.retry_wait_total = None
        job.progress.current_item = ""
        self._running_job_ids.discard(job.id)
        self.clear_pause_flag(job.id)
        self.clear_active_worker_pool(job.id)
        self._persist_job(job)
        self._emit_event("job_cancelled", job.to_dict())

    def delete_job(self, job_id: str) -> bool:
        """Delete a job and any retry children that point at it.

        Retry children (``is_retry`` + ``parent_job_id``) are hidden from the queue
        UI but still counted by ``get_stats``. Without this cascade, deleting
        a chain head from the queue leaves orphan children that keep the
        Failed KPI inflated — see discussion #239.

        Refuses (returns False) if the head OR any descendant is currently
        running, or the job is a retry its head still waits for (nothing would
        end the head then); the caller should cancel first.
        """
        deleted_ids: list[str] = []
        with self._lock:
            if job_id not in self._jobs:
                return False
            job = self._jobs[job_id]
            if (
                job.status not in TERMINAL_STATUSES
                and job.config.get("is_retry")
                and job.config.get("parent_job_id") in self._jobs
            ):
                logger.warning("Refusing to delete job {}: the job it retries still waits for it", job_id)
                return False
            child_ids = _retry_child_ids_of(job_id, self._jobs)
            blockers = [jid for jid in (job_id, *child_ids) if jid in self._running_job_ids]
            if blockers:
                logger.warning(
                    "Refusing to delete job {}: running descendants: {}",
                    job_id,
                    ", ".join(b[:8] for b in blockers),
                )
                return False
            # A thread still waiting to run one of these stops: a job that is gone counts as cancelled.
            for jid in (job_id, *child_ids):
                self._forget_job(jid)
                deleted_ids.append(jid)
        for jid in deleted_ids:
            self._emit_event("job_deleted", {"job_id": jid})
        if len(deleted_ids) == 1:
            logger.info("Deleted job {}", deleted_ids[0])
        else:
            logger.info(
                "Deleted job {} and {} retry child(ren)",
                deleted_ids[0],
                len(deleted_ids) - 1,
            )
        return True

    def clear_completed_jobs(self, statuses: list[str] | None = None) -> int:
        """Clear jobs by status.

        Args:
            statuses: List of status strings to clear (e.g. ["completed", "failed"]).
                Defaults to all terminal statuses: completed, failed, cancelled.

        Returns:
            Number of jobs removed, including finished retry rows cleared with their chain head.

        """
        if statuses:
            target = {JobStatus(s) for s in statuses if s in {e.value for e in TERMINAL_STATUSES}}
        else:
            target = set(TERMINAL_STATUSES)
        return len(self._clear_terminal_jobs(target))

    def clear_finished_jobs_by_id(self, job_ids: list[str]) -> list[str]:
        """Remove only the listed jobs, and only if they are finished.

        Args:
            job_ids: Jobs the user selected. Running, queued and unknown ids are left alone.

        Returns:
            Ids actually removed (a cleared chain head also takes its finished retry rows).

        """
        return self._clear_terminal_jobs(set(TERMINAL_STATUSES), only_ids=set(job_ids))

    def _clear_terminal_jobs(self, target: set[JobStatus], only_ids: set[str] | None = None) -> list[str]:
        with self._lock:
            children_by_parent: dict[str, list[str]] = {}
            for job_id, job in self._jobs.items():
                parent_id = retry_parent_id_of(job)
                if parent_id:
                    children_by_parent.setdefault(parent_id, []).append(job_id)

            to_delete: list[str] = []
            queued: set[str] = set()
            for job_id, job in self._jobs.items():
                if job.status not in target or (only_ids is not None and job_id not in only_ids):
                    continue
                head = self._jobs.get(retry_parent_id_of(job) or "")
                # Finished retry rows are the history of a chain that is still going; keep them.
                if head is not None and head.status not in TERMINAL_STATUSES:
                    continue
                to_delete.append(job_id)
                queued.add(job_id)
            # A cleared chain head takes its finished retry rows with it, as delete_job does.
            for job_id in list(to_delete):
                for child_id in children_by_parent.get(job_id, []):
                    if child_id not in queued and self._jobs[child_id].status in TERMINAL_STATUSES:
                        to_delete.append(child_id)
                        queued.add(child_id)
            for job_id in to_delete:
                self._forget_job(job_id)
            if to_delete:
                self._emit_event("jobs_cleared", {"count": len(to_delete)})
                logger.info("Cleared {} job(s)", len(to_delete))
            return to_delete

    def get_stats(self) -> dict:
        """Counts that match what the queue UI shows.

        Filters by ``is_user_visible_job`` so retry children — which the
        queue collapses under the chain head — don't double-count in the
        Failed/Total tiles. See discussion #239.
        """
        stats = {
            "total": 0,
            "pending": 0,
            "running": 0,
            "completed": 0,
            "failed": 0,
            "cancelled": 0,
        }
        with self._lock:
            for job in self._jobs.values():
                if not is_user_visible_job(job):
                    continue
                stats["total"] += 1
                stats[job.status.value] += 1
        return stats


# Global job manager instance
job_manager: JobManager | None = None
job_lock = threading.Lock()


def get_job_manager(config_dir: str | None = None, socketio=None) -> JobManager:
    """Get or create the global JobManager instance (thread-safe).

    When ``config_dir`` is explicitly provided and differs from the
    current singleton's directory, the singleton is recreated so that
    all derived paths (jobs file, log directory) stay consistent.
    In production this never happens; it guards against race conditions
    in tests where background threads can recreate the singleton with
    the module-level default between fixture resets.

    Args:
        config_dir: Configuration directory path, or ``None`` to use
            the existing singleton / module default.
        socketio: Optional SocketIO instance for real-time events.

    Returns:
        The global ``JobManager`` singleton.

    """
    global job_manager
    with job_lock:
        if job_manager is None:
            job_manager = JobManager(config_dir=config_dir or get_config_dir(), socketio=socketio)
        else:
            if config_dir and job_manager.config_dir != config_dir:
                job_manager.close()
                job_manager = JobManager(config_dir=config_dir, socketio=socketio)
            elif socketio and job_manager.socketio is None:
                job_manager.set_socketio(socketio)
        return job_manager
