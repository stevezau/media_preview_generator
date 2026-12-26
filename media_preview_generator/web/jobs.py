"""Job management for the web interface.

Provides JobManager class for tracking job state, emitting SocketIO events,
and persisting job data to disk via SQLite.

Storage moved from jobs.json (per-write whole-file rewrite, schema-fragile)
to jobs.db (per-row upserts, schema-stable) — see ``JobStorage``
below. Free-form fields (progress, config, publishers) stay as JSON blobs
inside their columns so adding a new field there is a no-op at the schema
level. The first start of the new code imports any existing jobs.json then
renames it ``jobs.json.imported.bak``.
"""

import json
import os
import queue
import sqlite3
import threading
import time
import uuid
from collections import deque
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from dataclasses import asdict, dataclass, field, fields, replace
from datetime import UTC, datetime, timedelta
from enum import Enum
from typing import Any, Optional, cast

from loguru import logger

from ..job_kinds import JOB_KIND_INTEGRITY, JOB_KIND_PREVIEWS, JOB_KIND_VOICE, LEDGER_KINDS, parse_job_kind
from ..shutdown import is_shutting_down
from ..sqlite_maintenance import ensure_incremental_autovacuum, reclaim_space
from ..utils import redact_secrets
from .job_gate import format_wait_message

# Message shown in UI when a job's log file was removed by retention policy.
LOG_RETENTION_CLEARED_MESSAGE = "Log file was cleared due to log retention policy."


def log_clock(moment: datetime | None = None) -> str:
    """A job log line's date and time in local time (the container's ``TZ``), as app.log writes it.

    The date is included because a scan can run for days: a time alone can't be placed.

    Args:
        moment: The time (now when None); a naive value is read as UTC, the zone every stored time is written in.

    Returns:
        ``YYYY-MM-DD HH:MM:SS``.
    """
    value = moment or datetime.now(UTC)
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone().strftime("%Y-%m-%d %H:%M:%S")


# Compatibility flag for the schedule-owned member of the independently persisted pause causes.
PAUSED_BY_SCHEDULE = "paused_by_schedule"
JOB_PAUSE_REASONS = "pause_reasons"


def job_pause_reasons(job: "Job") -> set[str]:
    """Read explicit owners, falling back to a legacy paused job's recorded owner."""
    raw = (job.config or {}).get(JOB_PAUSE_REASONS)
    if isinstance(raw, list):
        return {reason for reason in raw if isinstance(reason, str) and reason in {"manual", "schedule"}}
    if job.paused:
        return {"schedule" if (job.config or {}).get(PAUSED_BY_SCHEDULE) else "manual"}
    return set()


# Every key ``upsert_retry_chain_job`` and ``_spawn_retry_job`` write
# onto a Job's config to mark it as part of a retry chain. Single
# source of truth — imported by ``reprocess_job`` to strip stale
# chain state from a re-run's config so the new dispatch starts
# fresh. Issue #242: a missing key here let stale ``is_retry_chain``
# leak into a manually-rerun job's config, routing ``complete_job``
# into the chain-active branch and stranding the dispatch in
# RUNNING. Adding a new chain-state config key? Append it here.
RETRY_STATE_CONFIG_KEYS: tuple[str, ...] = (
    "is_retry",
    "is_retry_chain",
    "retry_chain_for",
    "retry_started_at",
    "retry_basename",
    "retry_delay",
    "retry_attempt",
    "retry_not_before",
    "retry_baseline",
    "retry_baseline_in_input",
    "retry_sender_paths",
    "retry_max_attempts",
    "retry_reason",
    "last_outcome",
    "max_retries",
    "parent_job_id",
    "webhook_retry_count",
    "webhook_retry_delay",
    "webhook_basenames",
    "resolution_summary",
    "scheduled_at",
    "parked_checkpoint",
    "resource_wait",
    "pause_reasons",
    "paused_by_schedule",
)

# ``last_outcome`` values that mean a retry chain is actively firing
# (a child dispatch is mid-flight, waiting for a slot, or scheduled
# to fire). Used by ``complete_job``'s chain-active guard to skip
# the terminal transition ONLY when the chain truly owns the
# lifecycle. Terminal outcomes (``completed`` / ``exhausted``) and
# absence (config-clone leakage) fall through to the normal
# transition so the dispatch can land in COMPLETED / FAILED.
_CHAIN_LIVE_OUTCOMES: frozenset[str] = frozenset({"scheduled", "queued_for_slot", "running"})


def is_live_retry_chain(config: dict | None) -> bool:
    """Whether a job is a retry-chain head whose chain still owns its lifecycle (a retry is scheduled or running).

    The same test ``complete_job``'s chain-active guard makes. Such a head does no work itself: its hidden retry job
    runs the files, and the head's status follows that retry.

    Args:
        config: The job's config.

    Returns:
        True while the chain is live.
    """
    cfg = config or {}
    return bool(cfg.get("is_retry_chain")) and cfg.get("last_outcome") in _CHAIN_LIVE_OUTCOMES


def _short_duration(seconds: int) -> str:
    """``7199`` -> ``1h 59m``, ``300`` -> ``5m``, ``42`` -> ``42s``."""
    hours, rest = divmod(seconds, 3600)
    minutes = rest // 60
    if hours:
        return f"{hours}h {minutes}m"
    return f"{minutes}m" if minutes else f"{seconds}s"


def chain_waiting_progress(job: "Job") -> dict | None:
    """The progress a retry-chain head shows while it only waits for its retries, or None when it isn't doing that.

    A head that is still ``running`` after its own pass, while its hidden retry runs or waits, would otherwise keep
    that pass's 100% and read as stuck. Only the view is changed; the stored progress is not.

    Args:
        job: The job.

    Returns:
        The job's progress as a dict with ``percent`` 0 and a "Running retry N of M" or "Waiting for retry N of M"
        ``current_item``.
    """
    cfg = job.config or {}
    if job.status is not JobStatus.RUNNING or not is_live_retry_chain(cfg):
        return None
    attempt = f"retry {cfg.get('retry_attempt', 0)} of {cfg.get('retry_max_attempts', 0)}"
    if cfg.get("last_outcome") == "running":
        return {**job.progress.to_dict(), "percent": 0, "current_item": f"Running {attempt}"}
    label = f"Waiting for {attempt}"
    eta = job.progress.retry_eta
    if eta:
        try:
            remaining = int((datetime.fromisoformat(eta) - datetime.now(UTC)).total_seconds())
        except (TypeError, ValueError):
            remaining = 0
        if remaining > 0:
            label += f" · starts in {_short_duration(remaining)}"
    return {**job.progress.to_dict(), "percent": 0, "current_item": label}


# Config key: the last time a job was seen waiting for a gate slot. Both runners write it as they start waiting and
# refresh it while they wait (``JobManager.note_slot_wait``), so a restart ages a job queued behind a long scan by the
# downtime only (``JobManager.requeue_interrupted_jobs``).
SLOT_WAIT_SINCE = "slot_wait_since"
# How often a waiting job's ``SLOT_WAIT_SINCE`` is refreshed: a write to jobs.db per job per minute at most, and far
# inside the revival window's 5-minute minimum.
SLOT_WAIT_HEARTBEAT_S = 60.0
LAST_ACTIVE_AT = "last_active_at"
ACTIVITY_HEARTBEAT_S = 60.0
# Beside jobs.db: when the app last ran, written on the same heartbeat. It covers the idle gaps that LAST_ACTIVE_AT
# (kept per running job) can't: a stop with nothing running still tells the next start how long the app was down.
LIVENESS_FILE = "last_alive"
# A scan replaces its per-server counts after every file, up to hundreds a second; saving the job and telling each
# open Jobs page (which then reloads the whole list) that often took CPU from the scan itself. Progress events carry
# the live counts, and finishing, cancelling, parking or stopping the app saves the last ones.
PUBLISHERS_SAVE_INTERVAL_S = 1.0


def _now() -> datetime:
    return datetime.now(UTC)


def _parse_utc(raw: object) -> datetime | None:
    """An ISO-8601 time from a job's config as UTC, or None when it is missing or can't be read."""
    if not isinstance(raw, str) or not raw:
        return None
    try:
        when = datetime.fromisoformat(raw.replace("Z", "+00:00"))
    except ValueError:
        return None
    return when if when.tzinfo is not None else when.replace(tzinfo=UTC)


def _due_time(config: dict | None) -> datetime | None:
    """The moment a job that hasn't started could first run: its due time (``retry_not_before`` of an Intro & Credits
    job queued to wait, ``scheduled_at`` of a preview retry).

    Returns:
        That time (UTC), or None when the job has none that can be read.
    """
    cfg = config or {}
    times = [when for key in ("retry_not_before", "scheduled_at") if (when := _parse_utc(cfg.get(key)))]
    return max(times, default=None)


def _synthesize_retry_chain_log_lines(job: "Job") -> list[str]:
    """Render a retry-chain Job's state as readable log-style lines.

    Retry-chain rows (``config["is_retry_chain"]``) are the parent
    rollup for the headless retry queue — they don't run themselves.
    Each firing inside the chain spawns a real per-attempt Job (UUID
    in ``config["child_job_ids"]``) that writes its own properly-
    levelled log file, so the user has somewhere with INFO/WARNING
    colour-coded lines to drill into.

    The lines below are prefixed with ``INFO -`` / ``WARNING -`` so
    ``colorizeLogLine`` in ``job_modal.js`` paints them the same teal
    /amber as every other Job log — without prefixes the chain row's
    log was the one un-coloured surface in the dashboard.
    """

    def _ts(iso_value: str | None) -> str:
        if not iso_value:
            return "--:--:--"
        try:
            return log_clock(datetime.fromisoformat(iso_value))
        except (TypeError, ValueError):
            return "--:--:--"

    cfg = job.config or {}
    started_at = cfg.get("retry_started_at") or job.created_at
    started_ts = _ts(started_at)
    basename = cfg.get("retry_basename") or job.library_name or "(unknown)"
    canonical = cfg.get("retry_chain_for") or "(unknown)"
    attempt = cfg.get("retry_attempt", 0)
    max_attempts = cfg.get("retry_max_attempts", 0)
    last_outcome = cfg.get("last_outcome") or "(unknown)"
    status_text = job.status.value if hasattr(job.status, "value") else job.status

    lines = [
        f"[{started_ts}] INFO - Retry-chain summary row for '{basename}'.",
        f"[{started_ts}] INFO - Each attempt below is its own job with its own log "
        "(open it from the Dashboard for line-by-line dispatch output).",
        f"[{started_ts}] INFO - Source path: {canonical}",
        f"[{started_ts}] INFO - Chain status: {status_text}",
        f"[{started_ts}] INFO - Attempt: {attempt} of {max_attempts}",
        f"[{started_ts}] INFO - Last outcome: {last_outcome}",
    ]

    child_ids = list(cfg.get("child_job_ids") or [])
    if child_ids:
        lines.append(f"[{started_ts}] INFO - Per-attempt job IDs (newest last): " + ", ".join(child_ids))
    else:
        lines.append(
            f"[{started_ts}] INFO - No per-attempt jobs recorded yet: the first firing will spawn one and link it here."
        )

    if job.progress and job.progress.retry_eta:
        eta_ts = _ts(job.progress.retry_eta)
        lines.append(f"[{started_ts}] INFO - Next attempt scheduled at: {eta_ts}")
    if job.error:
        lines.append(f"[{started_ts}] WARNING - Reason: {job.error}")
    return lines


# Sentinel for update_progress kwargs that need to distinguish
# "not passed" from "explicitly set to None" — the existing fields use
# None as "leave alone," but retry_eta needs an explicit clear path.
class _UnsetType:
    pass


_UNSET = _UnsetType()

PRIORITY_HIGH = 1
PRIORITY_NORMAL = 2
PRIORITY_LOW = 3

PRIORITY_LABELS = {
    PRIORITY_HIGH: "high",
    PRIORITY_NORMAL: "normal",
    PRIORITY_LOW: "low",
}
PRIORITY_FROM_LABEL = {v: k for k, v in PRIORITY_LABELS.items()}


def parse_priority(value) -> int:
    """Parse a priority value from int or string label.

    Args:
        value: Integer (1-3) or string ("high", "normal", "low").

    Returns:
        Priority integer, defaulting to PRIORITY_NORMAL for invalid input.
    """
    if isinstance(value, int) and value in PRIORITY_LABELS:
        return value
    if isinstance(value, str):
        return PRIORITY_FROM_LABEL.get(value.lower(), PRIORITY_NORMAL)
    return PRIORITY_NORMAL


def incoming_job_priority() -> int:
    """Priority for jobs the app creates for itself, from settings.

    Covers the two "new media just landed" paths — webhook deliveries
    (Sonarr/Radarr/Plex/Emby/Jellyfin) and Recently Added sweeps. It
    defaults to :data:`PRIORITY_HIGH` (issue #285) so a freshly imported
    episode overtakes a running full-library regeneration instead of
    queueing behind its remaining ~100k items. Users who prefer the old
    behaviour set it to Normal under Settings → Processing →
    Job Execution → Incoming job priority.

    Returns:
        The configured priority as an int (1=high, 2=normal, 3=low).
    """
    from .settings_manager import get_settings_manager

    return parse_priority(get_settings_manager().get("incoming_job_priority", PRIORITY_HIGH))


class JobStatus(str, Enum):
    """Job status enumeration."""

    PENDING = "pending"
    RUNNING = "running"
    COMPLETED = "completed"
    FAILED = "failed"
    CANCELLED = "cancelled"


def is_user_visible_job(job: "Job") -> bool:
    """Whether a Job should appear in user-facing surfaces (queue, KPI tile).

    Retry children are bookkeeping rows — the queue collapses them under the
    chain head (one row per file). Stats must agree, otherwise discussion #239
    repeats: deleting the visible failed row leaves a stale failed count
    backed by hidden children. Single source of truth for the predicate;
    ``routes/api_jobs.get_jobs`` and ``JobManager.get_stats`` both import it.
    """
    cfg = job.config or {}
    if cfg.get("is_retry_attempt"):
        return False
    if cfg.get("is_retry") and not cfg.get("is_retry_chain"):
        return False
    return True


def _retry_parent_id_of(job: "Job") -> str | None:
    """Chain head ID a retry child points at, or None for non-retry rows (either flag family)."""
    cfg = job.config or {}
    if cfg.get("is_retry"):
        return cfg.get("parent_job_id")
    if cfg.get("is_retry_attempt"):
        return cfg.get("parent_chain_id")
    return None


def _retry_child_ids_of(parent_id: str, jobs: "dict[str, Job]") -> list[str]:
    """IDs of every retry child belonging to ``parent_id``.

    Walks both flag families so legacy rows from before the 2026-05-13 retry
    refactor still cascade: post-refactor children carry ``is_retry=True`` +
    ``parent_job_id``; legacy children carry ``is_retry_attempt=True`` +
    ``parent_chain_id``. Caller must hold the JobManager lock.
    """
    out: list[str] = []
    for jid, j in jobs.items():
        cfg = j.config or {}
        if cfg.get("is_retry") and cfg.get("parent_job_id") == parent_id:
            out.append(jid)
        elif cfg.get("is_retry_attempt") and cfg.get("parent_chain_id") == parent_id:
            out.append(jid)
    return out


@dataclass
class WorkerStatus:
    """Status information for a single worker."""

    worker_id: int = 0
    #: 1..N within the worker's group member; what the dashboard shows as #N.
    slot_number: int = 0
    worker_type: str = "CPU"  # "GPU" or "CPU"
    worker_name: str = "CPU Worker"
    group_id: str | None = None
    member_id: str | None = None
    group_name: str | None = None
    group_resource: str | None = None
    retiring: bool = False
    status: str = "idle"  # "idle", "processing"
    job_id: str | None = None
    job_kind: str | None = None
    # paused: the job's schedule stop froze this worker's FFmpeg (SIGSTOP). A job paused by hand only stops new files
    # being picked, so its running file keeps going: job_paused without paused (#452).
    paused: bool = False
    job_paused: bool = False
    current_file: str = ""
    current_title: str = ""
    library_name: str = ""
    progress_percent: float = 0.0
    speed: str = "0.0x"
    eta: str = ""
    # True once FFmpeg's progress parser has reported at least once
    # for this task. Lets the UI distinguish "doing pre-FFmpeg setup
    # work" (resolving item ids, unpacking a sibling BIF, publishing
    # — all of which leave progress at 0%) from "FFmpeg is actually
    # encoding right now and we're between progress events." Without
    # it both render as "0.0% / 0.0x" and look like a stuck worker.
    ffmpeg_started: bool = False
    # Live sub-phase string set by the multi-server processor at each
    # stage transition (cache check, frame extract/reuse, per-server
    # publish, item-id resolution). The UI shows this in place of a
    # generic "Working…" so an op can tell at a glance *what* the
    # worker is busy with — e.g. "Resolving item id on EmbyTest…"
    # explains a 30s gap that would otherwise look like a hang.
    current_phase: str = ""
    chapter_progress: dict | None = None
    # GPU→CPU fallback state of the worker's current (or just-finished)
    # task. fallback_title names the file that fell back: current_title
    # is blank once the task is done, and a short clip's CPU rerun can
    # finish inside one poll interval, so the toast needs its own copy.
    fallback_active: bool = False
    fallback_reason: str | None = None
    fallback_title: str = ""
    # The node a remote worker runs on ({"id", "name"}; None = this app) and that node's registry state.
    node: dict | None = None
    node_state: str | None = None
    # When an idle worker stops showing its last file's fallback (time.time()); None: while it runs. The saved
    # statuses can go unrefreshed while no job feeds the workers, so the read ages it out too.
    fallback_until: float | None = None

    def to_dict(self) -> dict:
        """Serialize to dictionary."""
        return asdict(self)


@dataclass
class JobProgress:
    """Progress information for a job."""

    percent: float = 0.0
    current_item: str = ""
    total_items: int = 0
    processed_items: int = 0
    speed: str = "0.0x"
    current_file: str = ""
    workers: list[WorkerStatus] = field(default_factory=list)
    # Canonical paths currently in a checking or processing slot, never the whole library.
    current_files: list[str] = field(default_factory=list)
    outcome: dict[str, int] | None = None
    # ISO end-time + duration of an in-progress retry-backoff wait.
    # Lets the UI render a smooth client-side countdown + a bar that
    # fills as the wait elapses, instead of a stuck-looking 0% bar.
    retry_eta: str | None = None
    retry_wait_total: int | None = None
    # Intro & Credits: files per marker type and source group that decided them, {"credits": {"chapters": 40}}
    # (markers.source_counts). None on other jobs.
    marker_sources: dict[str, dict[str, int]] | None = None
    # Files a GPU worker finished on the CPU because its GPU failed (JobTracker.cpu_fallback_files).
    cpu_fallback_files: int = 0
    # Files fully decoded because their snapshot frames were further apart than the thumbnail interval
    # (JobTracker.slow_path_files), and that interval in seconds.
    slow_path_files: int = 0
    slow_path_interval: int = 0

    def to_dict(self) -> dict:
        """Serialize to dictionary."""
        result = asdict(self)
        result["workers"] = [w.to_dict() if isinstance(w, WorkerStatus) else w for w in self.workers]
        return result


@dataclass
class Job:
    """Represents a processing job."""

    id: str
    status: JobStatus = JobStatus.PENDING
    created_at: str = ""
    started_at: str | None = None
    completed_at: str | None = None
    library_id: str | None = None
    library_name: str = ""
    # Source attribution: which configured server originated this job
    # (the webhook sender, or the user-picked server on a manual / scheduled
    # run). NOT the publish target — that's an explicit pin at
    # ``config.server_id``. For Plex ``media.added`` fan-out, these point
    # at Plex (source) even though the dispatch publishes to every owning
    # server. Optional / nullable for back-compat with jobs created before
    # the multi-server transition (those render as "All servers" in the UI).
    # See ``_spawn_retry_job`` in ``web/routes/job_runner.py`` for the
    # source-vs-pin discrimination logic — getting this wrong has shipped
    # before.
    server_id: str | None = None
    server_name: str | None = None
    server_type: str | None = None  # plex / emby / jellyfin
    # Per-publisher outcomes from the multi-server dispatcher. Each entry:
    # {server_id, server_name, server_type, adapter_name, status, message,
    #  canonical_path}. Persists in jobs.json so historical jobs keep their
    # publisher breakdown across restarts. Empty list for legacy jobs.
    publishers: list[dict] = field(default_factory=list)
    progress: JobProgress = field(default_factory=JobProgress)
    error: str | None = None
    config: dict[str, Any] = field(default_factory=dict)
    paused: bool = False
    priority: int = PRIORITY_NORMAL
    # id of the schedule that spawned this job, or "" for manual /
    # webhook jobs. Used by execute_schedule_stop() to find which jobs
    # to pause when a schedule's stop_time fires, and by
    # execute_scheduled_job() to detect "is there an existing paused
    # job from this schedule that should be resumed instead of spawning
    # a new one?" so library scans can naturally span multiple nights.
    parent_schedule_id: str = ""
    kind: str = JOB_KIND_PREVIEWS

    def __post_init__(self):
        if not self.created_at:
            self.created_at = datetime.now(UTC).isoformat()
        if isinstance(self.progress, dict):
            # Filter to JobProgress's current fields so a job persisted under a
            # different schema still loads instead of raising TypeError on an
            # unexpected kwarg. This covers both the legacy 'eta' and any field
            # since removed (e.g. 'reused_outputs', dropped when the per-server
            # frame breakdown replaced the job-level reuse total) — without this,
            # a single stale row crashes JobManager init and the whole app fails
            # to boot.
            valid = {f.name for f in fields(JobProgress)}
            data = {k: v for k, v in self.progress.items() if k in valid}
            self.progress = JobProgress(**data)
        if isinstance(self.status, str):
            self.status = JobStatus(self.status)
        self.priority = parse_priority(self.priority)
        self.kind = parse_job_kind(self.kind)

    def to_dict(self) -> dict:
        """Serialize to dictionary."""
        return {
            "id": self.id,
            "status": self.status.value,
            "created_at": self.created_at,
            "started_at": self.started_at,
            "completed_at": self.completed_at,
            "library_id": self.library_id,
            "library_name": self.library_name,
            "server_id": self.server_id,
            "server_name": self.server_name,
            "server_type": self.server_type,
            "publishers": list(self.publishers or []),
            "progress": chain_waiting_progress(self) or self.progress.to_dict(),
            "error": self.error,
            "config": self.config,
            "paused": self.paused,
            "priority": self.priority,
            "parent_schedule_id": self.parent_schedule_id,
            "kind": self.kind,
        }


class JobStorage:
    """SQLite-backed persistence for jobs.

    One table, one connection (gunicorn runs a single worker, so no
    multi-process write contention). Free-form data — JobProgress, the
    per-job config dict, the publishers list — lives in JSON-text columns
    so adding a field inside any of those structures is a no-op at the
    schema level. That's the whole point of moving off jobs.json: schema
    drift on those fields can never wipe history again.

    Columns we *do* break out are the ones the UI / API filter or sort
    on (status, created_at, server_id) so the common queries hit indexes.
    """

    _SCHEMA_SQL = (
        """
        CREATE TABLE IF NOT EXISTS jobs (
            id                  TEXT PRIMARY KEY,
            status              TEXT NOT NULL,
            created_at          TEXT NOT NULL,
            started_at          TEXT,
            completed_at        TEXT,
            library_id          TEXT,
            library_name        TEXT,
            server_id           TEXT,
            server_name         TEXT,
            server_type         TEXT,
            priority            INTEGER NOT NULL DEFAULT 2,
            paused              INTEGER NOT NULL DEFAULT 0,
            error               TEXT,
            progress_json       TEXT NOT NULL DEFAULT '{}',
            config_json         TEXT NOT NULL DEFAULT '{}',
            publishers_json     TEXT NOT NULL DEFAULT '[]',
            parent_schedule_id  TEXT NOT NULL DEFAULT '',
            kind                TEXT NOT NULL DEFAULT 'previews'
        );
        """,
        "CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status);",
        "CREATE INDEX IF NOT EXISTS idx_jobs_created_at ON jobs(created_at);",
    )

    def __init__(self, db_path: str):
        self.db_path = db_path
        parent = os.path.dirname(db_path) or "."
        os.makedirs(parent, exist_ok=True)
        # check_same_thread=False so worker threads can persist progress
        # without going through the main thread; isolation_level=None puts
        # us in autocommit mode (we want every UPSERT durable immediately).
        self._conn = sqlite3.connect(db_path, check_same_thread=False, isolation_level=None)
        self._conn.row_factory = sqlite3.Row
        # WAL: concurrent reads + a single writer with no fsync stalls on
        # every commit. Safe with one gunicorn worker (project default).
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._lock = threading.RLock()
        for stmt in self._SCHEMA_SQL:
            self._conn.execute(stmt)
        self._migrate_schema()
        ensure_incremental_autovacuum(self._conn, "Jobs DB")

    def reclaim_space(self) -> None:
        """Shrink the file after bulk deletes, serialised with every other use of the shared connection."""
        with self._lock:
            reclaim_space(self._conn, "Jobs DB")

    def _migrate_schema(self) -> None:
        """One-shot ALTER TABLE migrations for columns added after launch.

        SQLite's ALTER TABLE ADD COLUMN is idempotent only via try/except
        (no IF NOT EXISTS). Each statement is independently best-effort —
        a duplicate-column OperationalError on ALTER just means the
        column is already there from a prior run, and the index creation
        is IF NOT EXISTS so it's safe to run on every startup.
        """
        with self._lock:
            try:
                self._conn.execute("ALTER TABLE jobs ADD COLUMN parent_schedule_id TEXT NOT NULL DEFAULT ''")
            except sqlite3.OperationalError:
                pass
            try:
                self._conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_parent_schedule_id ON jobs(parent_schedule_id)")
            except sqlite3.OperationalError:
                pass
            try:
                self._conn.execute("ALTER TABLE jobs ADD COLUMN kind TEXT NOT NULL DEFAULT 'previews'")
            except sqlite3.OperationalError:
                pass

    def upsert(self, job: "Job") -> None:
        d = job.to_dict()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO jobs (id, status, created_at, started_at, completed_at,
                                  library_id, library_name, server_id, server_name, server_type,
                                  priority, paused, error,
                                  progress_json, config_json, publishers_json,
                                  parent_schedule_id, kind)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(id) DO UPDATE SET
                    status=excluded.status,
                    started_at=excluded.started_at,
                    completed_at=excluded.completed_at,
                    library_id=excluded.library_id,
                    library_name=excluded.library_name,
                    server_id=excluded.server_id,
                    server_name=excluded.server_name,
                    server_type=excluded.server_type,
                    priority=excluded.priority,
                    paused=excluded.paused,
                    error=excluded.error,
                    progress_json=excluded.progress_json,
                    config_json=excluded.config_json,
                    publishers_json=excluded.publishers_json,
                    parent_schedule_id=excluded.parent_schedule_id,
                    kind=excluded.kind
                """,
                (
                    d["id"],
                    d["status"],
                    d["created_at"],
                    d["started_at"],
                    d["completed_at"],
                    d["library_id"],
                    d["library_name"],
                    d["server_id"],
                    d["server_name"],
                    d["server_type"],
                    int(d["priority"]),
                    1 if d["paused"] else 0,
                    d["error"],
                    json.dumps(job.progress.to_dict()),
                    json.dumps(d["config"]),
                    json.dumps(d["publishers"]),
                    d.get("parent_schedule_id") or "",
                    d.get("kind") or JOB_KIND_PREVIEWS,
                ),
            )

    def delete(self, job_id: str) -> None:
        with self._lock:
            self._conn.execute("DELETE FROM jobs WHERE id = ?", (job_id,))

    def references_file_input(self, reference: str) -> bool:
        """Keep inputs used by durable records even if an earlier deletion failed."""
        with self._lock:
            return (
                self._conn.execute(
                    "SELECT 1 FROM jobs WHERE json_extract(config_json, '$.file_paths_ref') = ? LIMIT 1",
                    (reference,),
                ).fetchone()
                is not None
            )

    def all_jobs(self) -> list["Job"]:
        with self._lock:
            rows = self._conn.execute("SELECT * FROM jobs ORDER BY created_at ASC").fetchall()
        return [self._row_to_job(r) for r in rows]

    def original_job_times(self) -> dict[str, str]:
        """Read each job's creation time without loading its full config.

        ``created_at`` never changes after a job is created. The loudness job
        (``audio_jobs/deleted_sources.py``) needs only these times to decide which missing
        sources are confirmed deletions, so reading ``id, created_at`` straight
        from storage avoids deserialising every job's config. On a read error
        this returns ``{}`` so missing evidence never becomes a confirmed deletion.
        """
        try:
            with self._lock:
                rows = self._conn.execute("SELECT id, created_at FROM jobs").fetchall()
            return {row["id"]: row["created_at"] for row in rows}
        except sqlite3.Error:
            logger.warning("Could not read original job times; missing sources will keep retrying")
            return {}

    def row_count(self) -> int:
        with self._lock:
            row = self._conn.execute("SELECT COUNT(*) AS c FROM jobs").fetchone()
        return int(row["c"]) if row else 0

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except sqlite3.Error:
                pass

    @staticmethod
    def _row_to_job(row) -> "Job":
        def _safe_json(blob, fallback):
            """Parse JSON blob, falling back to ``fallback`` on parse error
            OR when the parsed value's type doesn't match the fallback's
            type. Without the type guard a row with e.g. progress_json='[]'
            (list) would deserialize to a list and trip Job.to_dict() later
            because JobProgress.to_dict() only works on dicts.
            """
            if not blob:
                return fallback
            try:
                parsed = json.loads(blob)
            except (json.JSONDecodeError, TypeError):
                return fallback
            if not isinstance(parsed, type(fallback)):
                return fallback
            return parsed

        # parent_schedule_id was added post-launch via _migrate_schema;
        # row.keys() may not include it on a fresh-built dataclass row
        # in tests, so guard the access.
        _psi = ""
        try:
            _psi = row["parent_schedule_id"] or ""
        except (IndexError, KeyError):
            pass
        _kind = JOB_KIND_PREVIEWS
        try:
            _kind = row["kind"] or JOB_KIND_PREVIEWS
        except (IndexError, KeyError):
            pass
        return Job(
            id=row["id"],
            status=row["status"],
            created_at=row["created_at"],
            started_at=row["started_at"],
            completed_at=row["completed_at"],
            library_id=row["library_id"],
            library_name=row["library_name"] or "",
            server_id=row["server_id"],
            server_name=row["server_name"],
            server_type=row["server_type"],
            priority=row["priority"],
            paused=bool(row["paused"]),
            error=row["error"],
            progress=_safe_json(row["progress_json"], {}),
            config=_safe_json(row["config_json"], {}),
            publishers=_safe_json(row["publishers_json"], []),
            parent_schedule_id=_psi,
            kind=_kind,
        )


def chapter_artifact_statuses(servers: list[dict] | None) -> set[str]:
    """Collect the chapter artifact statuses a file row's servers reported.

    Args:
        servers: The row's per-server attribution list.

    Returns:
        Statuses such as ``failed``, ``waiting`` or ``skipped``; empty when no server reported chapters.
    """
    statuses: set[str] = set()
    for server in servers or []:
        artifacts = server.get("artifacts") if isinstance(server, dict) else None
        chapters = artifacts.get("chapters") if isinstance(artifacts, dict) else None
        status = chapters.get("status") if isinstance(chapters, dict) else None
        if isinstance(status, str):
            statuses.add(status)
    return statuses


class JobManager:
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
        self._jobs: dict[str, Job] = {}
        self._storage: JobStorage | None = None
        self._lock = threading.RLock()
        self._log_write_lock = threading.Lock()
        self._running_job_ids: set = set()
        self._publishers_saved_at: dict[str, float] = {}
        self._on_progress_callbacks: list[Callable] = []

        # SocketIO events waiting to be sent, oldest first, and whether a sender thread is draining them.
        self._pending_events: deque[tuple[str, dict]] = deque()
        self._pending_events_lock = threading.Lock()
        self._event_sender_running = False

        # Job logs storage (in-memory for running jobs, plus file-backed under _job_logs_dir)
        self._job_logs: dict[str, deque] = {}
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
        self._file_result_counts: dict[str, dict[str, int]] = {}
        self._file_result_counts_lock = threading.Lock()

        # Worker status tracking
        self._worker_statuses: dict[str, WorkerStatus] = {}

        # Cancellation flags
        self._cancellation_flags: dict[str, bool] = {}
        self._pause_flags: dict[str, bool] = {}
        self._pause_events: dict[str, threading.Event] = {}
        self._active_worker_pools: dict[str, Any] = {}

        # Background retention timer
        self._retention_timer: threading.Timer | None = None
        self._activity_timer: threading.Timer | None = None
        self._closed = False
        self._interrupted_jobs: list[Job] = []
        self._restored_capacity_chain_ids: set[str] = set()
        # Chain Jobs that were in PENDING/RUNNING at load time. The
        # retry children that drive the chain are real Jobs and are
        # revived by the generic ``_requeue_interrupted_on_startup``
        # path; this list lets the app's boot phase reconcile the
        # remaining "chain head with no living child" cases. Surfaced
        # via ``interrupted_retry_chains()``.
        self._interrupted_retry_chains: list[Job] = []

        # Set when the saved jobs could not be read: an empty job list then says nothing about which logs are orphans.
        self._jobs_load_failed = False

        # When the previous run last wrote its liveness file; read before this run's first write.
        self.previous_alive_at: datetime | None = self._read_liveness()
        # The newest activity the saved jobs show, read before the load below stamps interrupted jobs with the boot
        # time. A stale liveness file can't make the app look stopped earlier than this.
        self._newest_saved_activity: datetime | None = None
        self._remove_stale_liveness_temps()
        self.write_liveness()

        # Load existing jobs from disk
        self._load_jobs()
        try:
            os.makedirs(self._job_logs_dir, exist_ok=True)
            os.makedirs(self._job_file_results_dir, exist_ok=True)
            self._enforce_log_retention()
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
        self._start_retention_timer()
        self._start_activity_timer()

    def set_socketio(self, socketio) -> None:
        """Set the SocketIO instance for real-time updates."""
        self.socketio = socketio

    def _load_jobs(self) -> None:
        """Open the SQLite store, import any legacy jobs.json once, hydrate cache.

        Mirrors the prior JSON loader's behaviour: any RUNNING job from the
        previous process becomes FAILED with a clear error, and PENDING jobs
        join self._interrupted_jobs so the app can offer to revive them.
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

        needs_resave: list[Job] = []
        retry_interrupted_count = 0
        legacy_retry_ids: list[str] = []
        boot_time = _now()
        for job in stored_jobs:
            # Legacy ``retry-<sha256(path)[:16]>`` rows are obsolete after
            # the chain rewrite (the chain is now the originating
            # dispatch's UUID — no separate row). Drop them at load AND
            # remove from the SQLite store so the next graceful exit
            # doesn't re-write them. Per-attempt rows whose
            # ``parent_chain_id`` pointed at one of these legacy
            # chains are also orphans — their parent is gone — but we
            # keep them for log-history purposes (their .log files are
            # still on disk; the dropdown won't surface them but
            # direct ID URLs still work).
            if job.id.startswith("retry-"):
                legacy_retry_ids.append(job.id)
                continue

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

            # Chain Jobs (originating dispatch with is_retry_chain=True)
            # in PENDING/RUNNING get RECOVERED for resume rather than
            # failed. The retry children that drive the chain are real
            # Jobs revived by the generic requeue path; this list lets
            # the app's boot-phase reconciler check whether each chain
            # has a living child or needs to be marked FAILED. Pre-fix
            # this branch marked chains FAILED with a "re-trigger the
            # source webhook to resume" error; that was hostile UX
            # (DEV_RELOAD reload nuked in-flight chains for no
            # controllable reason).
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

            # Per-attempt rows (is_retry_attempt) that were RUNNING when
            # the process died ARE dead work — a fresh attempt Job will
            # be created when the chain's next firing executes, so this
            # one's log/state should reflect that it was interrupted.
            # Keep them visible in the modal Attempts dropdown for
            # history but mark FAILED.
            if job.config.get("is_retry_attempt") and job.status in (JobStatus.PENDING, JobStatus.RUNNING):
                job.status = JobStatus.FAILED
                job.error = (
                    "Attempt interrupted by container restart: a fresh attempt will run from the chain's next firing."
                )
                job.completed_at = datetime.now(UTC).isoformat()
                needs_resave.append(job)
                retry_interrupted_count += 1
                self._jobs[job.id] = job
                continue
            # Mark any "running" jobs as failed on startup (interrupted by
            # restart/crash). Same policy as the legacy JSON loader had.
            if job.status == JobStatus.RUNNING:
                logger.warning(
                    "Job {} was still running when the app last shut down: marking it as failed. "
                    "If auto-requeue-on-restart is enabled (Settings → Processing options → Restart recovery), it will be revived shortly; "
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

        if retry_interrupted_count:
            logger.info(
                "Marked {} interrupted per-attempt Job(s) as failed (their worker thread "
                "didn't survive restart; history kept for the modal Attempts dropdown).",
                retry_interrupted_count,
            )
        if self._interrupted_retry_chains:
            logger.info(
                "Found {} retry-chain Job(s) interrupted by restart: keeping PENDING; "
                "the boot reconciler will check each for a living retry child.",
                len(self._interrupted_retry_chains),
            )

        for job in needs_resave:
            self._persist_job(job)

        # Clean up legacy retry-<hash> rows from disk. After the chain
        # rewrite (commit replacing this comment), the chain identity
        # IS the originating dispatch's UUID — there is no separate
        # retry-<sha256(path)[:16]> row. Any such rows on disk are
        # from before the rewrite; drop them so the dashboard doesn't
        # show them on first boot of the new code.
        if legacy_retry_ids and self._storage is not None:
            logger.info(
                "Dropping {} stale retry job row(s) saved in an old format. Nothing else is affected.",
                len(legacy_retry_ids),
            )
            for legacy_id in legacy_retry_ids:
                try:
                    self._storage.delete(legacy_id)
                except Exception as exc:
                    logger.debug("Could not delete legacy retry row {}: {}", legacy_id, exc)

        logger.info("Loaded {} jobs from {}", len(self._jobs), self.jobs_db_path)
        if self._interrupted_jobs:
            logger.info("Found {} interrupted/pending job(s) from previous run", len(self._interrupted_jobs))

    def _maybe_import_legacy_json(self) -> None:
        """One-shot import of legacy jobs.json into the SQLite store.

        Only runs when the DB is empty (so a manually restored jobs.json
        doesn't double-import on top of an existing DB). After import, the
        legacy file is renamed ``jobs.json.imported.bak`` so we never try
        again. Each record uses the same kwarg-filtering pattern the JSON
        loader had — one bad row never blocks the rest.
        """
        legacy = self.jobs_file
        if not os.path.exists(legacy):
            return
        if self._storage is None or self._storage.row_count() > 0:
            return

        try:
            with open(legacy) as f:
                data = json.load(f)
        except (OSError, json.JSONDecodeError) as e:
            logger.warning(
                "Could not import legacy {} ({}: {}). Starting with an empty jobs DB.",
                legacy,
                type(e).__name__,
                e,
            )
            return

        _job_field_names = {f.name for f in fields(Job)}
        imported = skipped = 0
        for job_data in data.get("jobs", []):
            try:
                filtered = {k: v for k, v in (job_data or {}).items() if k in _job_field_names}
                job = Job(**filtered)
                self._storage.upsert(job)
                imported += 1
            except (TypeError, KeyError, ValueError, AttributeError, sqlite3.Error) as exc:
                # AttributeError covers untrusted-data shapes like progress="str"
                # — Job.__post_init__ keeps it as a string, then to_dict() trips.
                # Per-record skip mirrors the legacy JSON loader's behaviour
                # — one bad row never blocks the rest.
                skipped += 1
                logger.warning(
                    "Skipping job {} during legacy import ({}: {}).",
                    (job_data or {}).get("id", "<no id>"),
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

    def _persist_job(self, job: "Job") -> None:
        """Upsert a single job's row to disk. No-op if storage couldn't open.

        Retry-chain rows AND their per-attempt child Jobs DO persist so
        that the Job Details modal's Attempts dropdown can show the
        full history of a chain across container restarts (the in-
        memory ``threading.Timer`` driving the chain is gone after a
        restart, so on boot ``_load_jobs`` marks any non-terminal
        chain/attempt row as FAILED with a 'Retry interrupted by
        restart' reason — see ``_load_jobs`` for the recovery path).

        Pre-PLAN-collapse this method skipped both ``is_retry_chain``
        and ``is_retry_attempt`` outright because the design then was
        "many visible rows per chain, all ephemeral, drop on restart."
        That accumulated thousands of dashboard rows during JellyTest
        backfill (~600/day) so the design flipped to "one chain row
        per file, attempts only visible inside the modal dropdown".
        With attempts hidden from the main list by default
        (``api_jobs.py`` opt-in flag) row count is bounded by the
        number of in-flight chains — typically tens, not thousands.
        """
        if self._storage is None:
            return
        previous_config = job.config
        reference = None
        if (
            job.status in (JobStatus.COMPLETED, JobStatus.FAILED, JobStatus.CANCELLED)
            and job.error != "Job was interrupted by server restart"
        ):
            reference = (job.config or {}).get("parked_checkpoint")
            job.config = {
                key: value
                for key, value in (job.config or {}).items()
                if key not in ("parked_checkpoint", "resource_wait")
            }
        try:
            self._storage.upsert(job)
            if reference:
                from ..jobs.checkpoints import delete_checkpoint

                try:
                    delete_checkpoint(self.config_dir, job.id, reference)
                except (OSError, ValueError):
                    logger.warning("Could not remove an ended job's checkpoint: {}", job.id)
        except sqlite3.Error as e:
            job.config = previous_config
            logger.error(
                "Could not persist job {} to {} ({}: {}). Job state will be lost on restart.",
                job.id,
                self.jobs_db_path,
                type(e).__name__,
                e,
            )

    def _persist_delete(self, job_id: str, *, input_reference: str | None = None) -> None:
        """Delete a single job's row from disk."""
        if self._storage is None:
            return
        try:
            self._storage.delete(job_id)
            if (
                input_reference
                and not any((job.config or {}).get("file_paths_ref") == input_reference for job in self._jobs.values())
                and not self._storage.references_file_input(input_reference)
            ):
                from ..audio_jobs.inputs import delete_file_paths

                try:
                    delete_file_paths(self.config_dir, input_reference)
                except (OSError, ValueError):
                    logger.warning("Could not remove a deleted job's loudness file selection: {}", job_id)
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
            logger.debug("Could not start the SocketIO sender thread for {}", event, exc_info=True)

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
                    logger.debug("SocketIO emit failed for {}", event, exc_info=True)
        finally:
            if not drained:
                # Ended some other way (an error that isn't an Exception). Left set, the flag would stop every later
                # event from being sent while the queue grows. Not after a normal end: a new sender may be running.
                with self._pending_events_lock:
                    self._event_sender_running = False

    def emit_processing_paused_changed(self, paused: bool) -> None:
        """Emit event when global processing pause state changes."""
        self._emit_event("processing_paused_changed", {"paused": paused})

    def _delete_job_log_file(self, job_id: str) -> None:
        """Remove the persisted log file for a job if it exists. Caller must hold _lock."""
        path = os.path.join(self._job_logs_dir, f"{job_id}.log")
        try:
            if os.path.isfile(path):
                os.remove(path)
        except OSError as e:
            logger.debug("Could not remove job log file {}: {}", path, e)

    def _get_job_history_days(self) -> int:
        """Read job_history_days from settings, defaulting to 30."""
        try:
            from .settings_manager import get_settings_manager

            sm = get_settings_manager()
            return int(sm.get("job_history_days", 30))
        except Exception:
            logger.debug("Could not read job_history_days from settings", exc_info=True)
            return 30

    def _enforce_log_retention(self) -> None:
        """Delete terminal jobs and their log files older than job_history_days.

        Also removes orphaned log files (no matching job entry).
        Caller must hold _lock.
        """
        days = self._get_job_history_days()
        cutoff = datetime.now(UTC) - timedelta(days=days)
        cutoff_iso = cutoff.isoformat()

        expired_ids = []
        for job_id, job in self._jobs.items():
            if job.status not in (
                JobStatus.COMPLETED,
                JobStatus.FAILED,
                JobStatus.CANCELLED,
            ):
                continue
            ref_time = job.completed_at or job.created_at
            if ref_time and ref_time < cutoff_iso:
                expired_ids.append(job_id)

        if expired_ids:
            for job_id in expired_ids:
                self._delete_job_log_file(job_id)
                self._delete_file_results(job_id)
                self._job_logs.pop(job_id, None)
                removed = self._jobs.pop(job_id)
                self._publishers_saved_at.pop(job_id, None)
                self._persist_delete(job_id, input_reference=(removed.config or {}).get("file_paths_ref"))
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

        self._sweep_loudness_ledgers()

        # Clean orphaned job log files
        if os.path.isdir(self._job_logs_dir):
            for name in os.listdir(self._job_logs_dir):
                if not name.endswith(".log"):
                    continue
                job_id = name[:-4]
                if job_id not in self._jobs:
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
                if job_id not in self._jobs:
                    path = os.path.join(self._job_file_results_dir, name)
                    try:
                        os.remove(path)
                        logger.debug("Removed orphaned file results: {}", path)
                    except OSError:
                        pass

    def _sweep_loudness_ledgers(self) -> None:
        """Remove loudness resume ledgers of jobs that can no longer resume. Caller must hold _lock.

        Only pending or running jobs resume, and so do the interrupted ones a restart may still revive.
        """
        from ..loudness.resume import delete_unneeded_ledgers

        needed = {job.id for job in self._jobs.values() if job.status in (JobStatus.PENDING, JobStatus.RUNNING)}
        needed.update(job.id for job in self._interrupted_jobs)
        needed.update(job.id for job in self._interrupted_retry_chains)
        removed = delete_unneeded_ledgers(self.config_dir, needed)
        if removed:
            logger.info("Retention: removed {} finished loudness resume ledger(s)", removed)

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
        try:
            with self._lock:
                if self._closed:  # a tick that fired just before close() still reaches here; cancel() can't stop it
                    return
                self._enforce_log_retention()
        except Exception as e:
            logger.debug("Retention tick error: {}", e)
        with self._lock:
            if not self._closed:
                self._start_retention_timer()

    def _liveness_path(self) -> str:
        return os.path.join(self.config_dir, LIVENESS_FILE)

    def _remove_stale_liveness_temps(self) -> None:
        """Delete ``last_alive.*.tmp`` files a crashed write left behind (older than a minute, so a live writer is safe)."""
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
                return _parse_utc(fh.read().strip())
        except (OSError, ValueError):
            return None

    def write_liveness(self) -> None:
        """Record that the app is alive now, so a restart can tell downtime from time the app was running."""
        path = self._liveness_path()
        # A name per writer: two managers on one folder (a reload) must not write the same temp file.
        tmp = f"{path}.{os.getpid()}.{threading.get_ident()}.tmp"
        try:
            with open(tmp, "w", encoding="utf-8") as fh:
                fh.write(_now().isoformat())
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
            when = _parse_utc(raw)
            if when is not None and (self._newest_saved_activity is None or when > self._newest_saved_activity):
                self._newest_saved_activity = when

    def age_reference_now(self) -> datetime:
        """The "now" that interrupted work is aged against: the moment the app stopped, if that was earlier.

        Time the app was stopped doesn't count toward a job's age, so a long outage doesn't make every job stale.
        A liveness file older than the newest saved job activity is stale (the app was running then), so the
        reference never falls before that activity.
        """
        now = _now()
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
        """Persist running-job liveness at most once per minute per job."""
        if self._closed:
            return
        # The file write (an fsync) stays outside the manager's lock, which progress updates share.
        self.write_liveness()
        with self._lock:
            if self._closed:
                return
            now = _now()
            for job_id in tuple(self._running_job_ids):
                job = self._jobs.get(job_id)
                if job is None or job.status != JobStatus.RUNNING:
                    continue
                last = _parse_utc(job.config.get(LAST_ACTIVE_AT))
                if last is not None and 0 <= (now - last).total_seconds() < ACTIVITY_HEARTBEAT_S:
                    continue
                job.config[LAST_ACTIVE_AT] = now.isoformat()
                self._persist_job(job)
            self._start_activity_timer()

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
            kind: Job kind — previews or intro_credits.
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

    def restore_capacity_waits(self) -> list[Job]:
        """Restore planned pending waits independently of crashed-work recovery.

        A committed resource park is an intentional queue state, not an
        interrupted run. Keep its checkpoint, counters, pause owners and
        dependent pending jobs unchanged, regardless of downtime or the
        user's preference for retrying interrupted work.
        """
        with self._lock:
            pending = {job.id: job for job in self._interrupted_jobs if job.status is JobStatus.PENDING}
            restored = {
                job.id: job
                for job in pending.values()
                if (job.config or {}).get("resource_wait") or (job.config or {}).get("parked_checkpoint")
            }
            followers: dict[str, list[Job]] = {}
            for job in pending.values():
                cfg = job.config or {}
                dependencies = cfg.get("follows_job_ids")
                dependencies = list(dependencies) if isinstance(dependencies, list) else []
                dependencies.append(cfg.get("follows_job_id"))
                for parent in dependencies:
                    if isinstance(parent, str) and parent in pending:
                        followers.setdefault(parent, []).append(job)
            queue = deque(restored)
            while queue:
                for follower in followers.get(queue.popleft(), []):
                    if follower.id not in restored:
                        restored[follower.id] = follower
                        queue.append(follower.id)
            self._interrupted_jobs = [job for job in self._interrupted_jobs if job.id not in restored]
            self._restored_capacity_chain_ids.update(
                parent
                for job in restored.values()
                if (job.config or {}).get("is_retry")
                and isinstance(parent := (job.config or {}).get("parent_job_id"), str)
            )
        for job in restored.values():
            self.add_log(job.id, "INFO - Restored intentional capacity wait after restart; existing holds still apply")
        return list(restored.values())

    def consume_restored_capacity_chain_ids(self) -> frozenset[str]:
        """Take restored retry-chain identities, even if their attempts changed.

        Retry-head reconciliation follows watcher startup. Keep this transient
        evidence until it can distinguish an intentional capacity or pause wait
        from an abandoned chain, without relying on mutable attempts or history retention.
        """
        with self._lock:
            restored = frozenset(self._restored_capacity_chain_ids)
            self._restored_capacity_chain_ids.clear()
            return restored

    def requeue_interrupted_jobs(self, max_age_minutes: int = 720, *, processing_paused: bool = False) -> list[Job]:
        """Revive jobs that were interrupted by the last restart.

        Each interrupted job is restored to ``PENDING`` in place (same
        job ID, same ``created_at``) so it can be restarted.  No new
        jobs are created.  The library will be re-scanned on start and
        items that already have previews are skipped automatically.

        Args:
            max_age_minutes: Only revive jobs whose last activity
                (``started_at``, falling back to ``created_at``, or to
                the due time of a job queued to wait when that is later)
                is within this many minutes of the current time.  Older
                jobs are considered stale and left as-is.
                Range: 5 – 1440 (1 day). Global and per-job holds exempt
                valid timestamps from this age limit; pausing is intentional.
            processing_paused: Whether a saved global pause currently holds
                processing. This method is only used when crash recovery is enabled.

        Returns:
            List of revived ``Job`` objects ready to be started.

        """
        if not self._interrupted_jobs:
            return []

        max_age_minutes = max(5, min(1440, max_age_minutes))
        cutoff = self.age_reference_now() - timedelta(minutes=max_age_minutes)
        revived: list[Job] = []
        not_revived: list[Job] = []

        for job in self._interrupted_jobs:
            # Check age — skip stale jobs.  Use started_at (when
            # available) so long-running jobs aren't wrongly considered
            # "too old" based on their creation timestamp.
            try:
                ref_str = job.started_at or job.created_at
                ref_time = datetime.fromisoformat(ref_str.replace("Z", "+00:00"))
                if ref_time.tzinfo is None:
                    ref_time = ref_time.replace(tzinfo=UTC)
                if not job.started_at:
                    # A job that never started is only as old as the moment it could first run: its due time (a
                    # TheIntroDB recheck waits for the next UTC day) or its preview job's end (a follow-up waits for
                    # that first).
                    ref_time = max(ref_time, _due_time(job.config) or ref_time, self._followed_job_end(job) or ref_time)
                # A job waiting for a gate slot is as old as the last time it was seen waiting (the runners refresh it
                # while they wait), so a job queued behind a long scan is aged by the downtime only.
                ref_time = max(ref_time, _parse_utc((job.config or {}).get(SLOT_WAIT_SINCE)) or ref_time)
                activity = _parse_utc((job.config or {}).get(LAST_ACTIVE_AT))
                if activity is not None and activity <= _now():
                    ref_time = max(ref_time, activity)
                held = processing_paused or bool(job_pause_reasons(job))
                if ref_time < cutoff and not held and not (job.config or {}).get("resource_wait"):
                    logger.debug("Skipping revive of job {}: too old (ref={})", job.id[:8], ref_str)
                    not_revived.append(job)
                    continue
            except (ValueError, AttributeError):
                # Can't parse date — skip to be safe
                not_revived.append(job)
                continue

            self._revive_interrupted(job)
            revived.append(job)

        if revived:
            with self._lock:
                for job in revived:
                    self._persist_job(job)
                    # Capture held-chain intent before watchers can finish/replace a retry child.
                    cfg = job.config or {}
                    parent = cfg.get("parent_job_id")
                    if (
                        (processing_paused or job_pause_reasons(job))
                        and cfg.get("is_retry")
                        and isinstance(parent, str)
                    ):
                        self._restored_capacity_chain_ids.add(parent)

        # Revived jobs leave the list; the ones left behind stay for fail_unrevived_interrupted_jobs.
        self._interrupted_jobs = not_revived
        return revived

    def _followed_job_end(self, job: Job) -> datetime | None:
        """When the preview job a follow-up belongs to (``follows_job_id``) finished, or None when it hasn't or is gone."""
        followed_id = (job.config or {}).get("follows_job_id")
        followed = self._jobs.get(followed_id) if isinstance(followed_id, str) else None
        return _parse_utc(followed.completed_at) if followed is not None else None

    def _revive_interrupted(self, job: Job) -> None:
        """Restore one interrupted job to PENDING in place (same ID, same ``created_at``); the caller persists it."""
        with self._lock:
            job.status = JobStatus.PENDING
            job.error = None
            job.completed_at = None
            self._set_pause_reasons(job, job_pause_reasons(job))
            if job.kind in LEDGER_KINDS:
                # Keep committed counters visible while the runner validates the
                # saved files against current source bytes and native Plex data.
                job.progress.current_files = []
                job.progress.current_file = ""
                job.progress.workers = []
                job.progress.speed = "0.0x"
                if job.progress.processed_items:
                    name = {JOB_KIND_VOICE: "voice activity", JOB_KIND_INTEGRITY: "file check"}.get(job.kind, job.kind)
                    pending = "" if job.kind == JOB_KIND_INTEGRITY else "; native validation pending"
                    job.progress.current_item = f"Saved {name} progress{pending}"
            elif not (job.config or {}).get("parked_checkpoint"):
                job.progress = JobProgress()

        self.add_log(
            job.id,
            "INFO - Job revived after server restart; processing will resume.",
        )
        logger.info("Revived interrupted job {} ({})", job.id[:8], job.library_name)

    def note_slot_wait(self, job_id: str) -> None:
        """Record that a job is waiting for a gate slot now (``SLOT_WAIT_SINCE``), at most once a
        ``SLOT_WAIT_HEARTBEAT_S``. Both runners call it as they start waiting and on every wait tick.

        Args:
            job_id: The waiting job.
        """
        job = self._jobs.get(job_id)
        if job is None:
            return
        now = _now()
        last = _parse_utc((job.config or {}).get(SLOT_WAIT_SINCE))
        if last is not None and 0 <= (now - last).total_seconds() < SLOT_WAIT_HEARTBEAT_S:
            return
        self.merge_job_config(job_id, {SLOT_WAIT_SINCE: now.isoformat()})

    def unrevived_interrupted_jobs(self) -> list[Job]:
        """The interrupted jobs no restart revived yet (:meth:`requeue_interrupted_jobs` leaves them behind)."""
        return list(self._interrupted_jobs)

    def requeue_interrupted_followers(self, kept_job_ids: set[str]) -> list[Job]:
        """Revive the interrupted jobs left behind by :meth:`requeue_interrupted_jobs` that follow a job the restart
        kept (``follows_job_id``: an Intro & Credits or loudness follow-up of that preview job), whatever their age.

        A follow-up is as old as its preview job (Intro & Credits waits for it; loudness doesn't): queued when it was first
        started, it can be older than the preview job's ``started_at`` (a long wait for a slot) or than a pause that
        holds the preview job across the restart. Failed as too old, its files would get previews and no markers.

        Args:
            kept_job_ids: The jobs the restart revived or holds PENDING.

        Returns:
            The revived followers, ready to be started.
        """
        followers = [
            job
            for job in self._interrupted_jobs
            if job.status in (JobStatus.PENDING, JobStatus.FAILED)
            and (job.config or {}).get("follows_job_id") in kept_job_ids
        ]
        if not followers:
            return []
        for job in followers:
            self._revive_interrupted(job)
        with self._lock:
            for job in followers:
                self._persist_job(job)
        self._interrupted_jobs = [job for job in self._interrupted_jobs if job not in followers]
        return followers

    def fail_unrevived_interrupted_jobs(self, kind: str) -> list[Job]:
        """Mark interrupted jobs of ``kind`` that no restart revived as failed.

        A PENDING job that no thread will ever run looks alive forever: an Intro & Credits schedule then never starts
        another job and webhook follow-ups count its files as already queued. Call after
        :meth:`requeue_interrupted_jobs` (or instead of it when auto-requeue is off).

        Args:
            kind: Job kind to settle (``intro_credits``).

        Returns:
            The jobs marked failed.
        """
        failed: list[Job] = []
        with self._lock:
            for job in self._interrupted_jobs:
                if job.kind != kind or job.status is not JobStatus.PENDING:
                    continue
                job.status = JobStatus.FAILED
                job.error = "Interrupted by a restart and not resumed"
                job.completed_at = datetime.now(UTC).isoformat()
                job.paused = False
                self._persist_job(job)
                self._emit_event("job_failed", job.to_dict())
                failed.append(job)
        for job in failed:
            self.add_log(job.id, "WARNING - Interrupted by a restart and not resumed")
            logger.info("Marked interrupted job {} ({}) failed: it was not resumed", job.id[:8], job.library_name)
        return failed

    def interrupted_retry_chains(self) -> list[Job]:
        """Return chain Jobs that were in PENDING/RUNNING at load time.

        The boot-phase reconciler walks this list and, for each chain,
        checks whether a living retry child Job exists (the generic
        requeue path revives the child if so). Chains without a living
        child are marked FAILED so the user knows to re-trigger. The
        accessor itself is read-only — the caller is responsible for
        clearing the list after consuming via
        :meth:`consume_interrupted_retry_chains`.
        """
        return list(self._interrupted_retry_chains)

    def consume_interrupted_retry_chains(self) -> list[Job]:
        """Pop the interrupted-chains list — idempotent across boots.

        Returns the chains, then clears the list so a second call
        returns nothing. The boot-phase resume code calls this once.
        """
        chains = list(self._interrupted_retry_chains)
        self._interrupted_retry_chains = []
        return chains

    def get_job(self, job_id: str) -> Job | None:
        """Get a job by ID."""
        return self._jobs.get(job_id)

    def get_all_jobs(self) -> list[Job]:
        """Get all jobs."""
        return list(self._jobs.values())

    def _find_live_retry(self, parent_id: str, attempt: int) -> Job | None:
        """The pending or running retry of ``parent_id`` for ``attempt``, if one exists."""
        with self._lock:
            for job in self._jobs.values():
                config = job.config or {}
                if (
                    job.status in (JobStatus.PENDING, JobStatus.RUNNING)
                    and config.get("is_retry")
                    and config.get("parent_job_id") == parent_id
                    and config.get("retry_attempt") == attempt
                ):
                    return job
        return None

    @contextmanager
    def retry_slot(self, parent_id: str, attempt: int) -> Iterator[Job | None]:
        """Hold the right to create the retry of ``parent_id`` for ``attempt``.

        Yields the live retry when one exists, otherwise ``None``; in that case create the retry inside the
        ``with`` block, and start it after the block (the job gate's lock must never be taken under the manager's).
        A second retry for the same parent and attempt would run the same files twice, so every
        retry creator wraps its check and its create in this, and two threads can't both pass the check.
        """
        with self._lock:
            yield self._find_live_retry(parent_id, attempt)

    def leave_for_revive(self, job_id: str) -> None:
        """Keep a job pending or running while the app stops, so the next start revives it.

        A runner calls this instead of finishing a job whose retry a stop cut short. It saves the job and logs why;
        a retry chain's head is left alone, and the revived job settles it.
        """
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.status not in (JobStatus.PENDING, JobStatus.RUNNING):
                return
            self._persist_job(job)
        self.add_log(job_id, "INFO - The app is stopping. This job continues when the app starts again.")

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

    def upsert_retry_chain_job(
        self,
        *,
        canonical_path: str,
        basename: str,
        attempt: int,
        max_attempts: int,
        next_run_at: str | None,
        wait_seconds: int | None,
        outcome: str,  # "scheduled" | "queued_for_slot" | "running" | "completed" | "exhausted"
        server_id: str | None = None,
        server_name: str | None = None,
        server_type: str | None = None,
        reason: str | None = None,
        source: str | None = None,
        originating_job_id: str,
        publishers: list[dict] | None = None,
        wait_active: int | None = None,
        successes: int = 0,
    ) -> Job | None:
        """Mutate the originating dispatch Job to ADD or UPDATE retry-chain state.

        **The chain head IS the originating dispatch Job.** Its UUID is
        the chain identity. Retry firings are real child Jobs
        (``is_retry=True``, ``parent_job_id=<chain.id>``) spawned by
        ``job_runner._spawn_retry_job``; they're hidden from the Jobs
        panel via the ``/api/jobs`` filter and surface in the parent's
        modal Attempts dropdown. The user sees ONE row per dispatch
        across the entire lifecycle (initial run + every retry), with
        the retry chip + countdown + status reflecting the whole
        journey.

        Pre-rewrite there was a synthetic ``retry-<sha256(path)[:16]>``
        row separate from the originating dispatch, which created the
        "two rows for one file" UX bug: the user saw both the
        completed dispatch (Plex+Emby published) AND a pending chain
        row counting down, and read them as separate jobs. The rewrite
        collapses them: the originating Job is mutated in place when
        a publisher needs a retry chain.

        State machine driven by ``outcome``:
          * ``"scheduled"``       → status=PENDING, retry_eta + retry_wait_total set,
                                    completed_at cleared, error cleared
          * ``"queued_for_slot"`` → status=PENDING, current_item shows
                                    "Queued: waiting to start (X of 3 jobs starting up)";
                                    fired by JobGate's on_wait callback while a retry
                                    callback is blocked waiting for a start-up slot.
                                    Takes the ``wait_active`` kwarg.
          * ``"running"``         → status=RUNNING, retry_eta cleared (countdown stops)
          * ``"completed"``       → status=COMPLETED, completed_at set, ``error`` cleared (or set to
                                    ``reason``, a warning about files no retry covered; then
                                    status=FAILED when ``successes`` is 0)
          * ``"exhausted"``       → ``reason`` written to ``error``; status=FAILED when ``successes``
                                    is 0, else COMPLETED (a partial result, the amber badge)

        Args:
            canonical_path: Source media path (stored on the Job's
                config as ``retry_chain_for`` so the retry queue can
                find this Job from a Timer callback that only knows
                the path).
            basename: Cleaned title for the Job's ``library_name`` slot.
                Only applied on first chain mutation OR when the
                incoming title is cleaner than the existing one (see
                the extension-aware heuristic below) — the originating
                dispatch already set a sensible title; we only swap
                if we have a better one.
            attempt: Current attempt number (1-indexed).
            max_attempts: Backoff schedule's max attempts.
            next_run_at: ISO timestamp when the next attempt fires.
            wait_seconds: Seconds until ``next_run_at`` (drives the bar).
            outcome: State transition (see state machine above).
            server_id / server_name / server_type: Late-arriving server
                attribution. Only applied if the originating Job didn't
                already have it set.
            reason: Exhaustion reason (written to ``error`` on outcome="exhausted"), or on
                outcome="completed" a warning to keep on the row (None for a clean finish).
            successes: On outcome="exhausted", and on outcome="completed" with a ``reason``, how many of
                the chain's files ended with their preview in place. Red "Failed" is only for a chain
                where nothing succeeded.
            source: Trigger pill ("sonarr"/"radarr"/"plex"/…); set if
                not already on the Job.
            originating_job_id: **Required.** UUID of the originating
                dispatch Job to mutate. If the Job doesn't exist (CLI
                smoke test, deleted by retention before chain fired),
                this method is a no-op and returns ``None``.

        Returns:
            The mutated Job, or ``None`` if no originating Job exists.
        """
        now_iso = datetime.now(UTC).isoformat()

        with self._lock:
            job = self._jobs.get(originating_job_id)
            if job is None:
                # No originating Job to mutate — happens in CLI smoke
                # tests, or if the dispatch's Job was deleted between
                # the retry child spawning and the chain-state hook
                # firing. Silently no-op so the spawner doesn't crash.
                logger.debug(
                    "upsert_retry_chain_job: no Job {} to mutate (CLI / deleted)",
                    originating_job_id,
                )
                return None

            # CANCELLED is the user's explicit terminal state — never
            # let a late retry-child upsert flip it back to
            # RUNNING/COMPLETED/PENDING. Without this guard a TOCTOU
            # race between ``cancel_job`` and a retry child's terminal
            # state hook produces a "ghost resurrection": the cascade
            # marks the Job CANCELLED, then the mid-flight retry
            # child's post-process upsert silently overwrites it.
            if job.status == JobStatus.CANCELLED:
                self._persist_job(job)
                return job

            # Late-arriving server attribution wins over an empty one
            # (originating dispatch may have had no server pin set if
            # this was a multi-server fan-out).
            if not job.server_id and server_id:
                job.server_id = server_id
                job.server_name = server_name
                job.server_type = server_type
            if source and not job.config.get("source"):
                job.config["source"] = source

            # Title cleanup heuristic: only swap library_name when the
            # incoming basename is CLEANER than what's there. Originating
            # dispatch's library_name is already the cleaned Sonarr/Radarr
            # title in the typical case; we don't want to clobber it with
            # a raw ``os.path.basename`` like ``Foo.mkv``. Rule: titles
            # ending in a media extension lose to non-extension titles,
            # regardless of length. Same as pre-rewrite.
            #
            # Guard: the per-job retry caller passes ``canonical_path=""``
            # since the chain represents the whole batch, not one file.
            # Skip the heuristic in that case — there's no per-file
            # basename to compare against, and the parent's title (e.g.
            # "333 files") is already what we want.
            _MEDIA_EXTS = (".mkv", ".mp4", ".m4v", ".avi", ".mov", ".wmv", ".ts")
            if canonical_path and basename and basename != job.library_name:
                cur = job.library_name or ""
                new_dirty = basename.lower().endswith(_MEDIA_EXTS)
                cur_dirty = cur.lower().endswith(_MEDIA_EXTS)
                prefer_new = False
                if cur_dirty and not new_dirty:
                    prefer_new = True
                elif not new_dirty and not cur_dirty and len(basename) < len(cur):
                    prefer_new = True
                elif new_dirty and cur_dirty and len(basename) < len(cur):
                    prefer_new = True
                if prefer_new:
                    job.library_name = basename
                    job.config["retry_basename"] = basename

            # First mutation: stamp the chain-init bits onto the Job's
            # config so it's recognised as a chain everywhere downstream
            # (status badge, retry chip, modal dropdown). Subsequent
            # upserts skip this block.
            #
            # ``retry_chain_for`` is only set when the caller supplies a
            # non-empty canonical_path. The job-level caller passes
            # ``canonical_path=""`` (the chain represents the whole
            # batch, not one file), and writing the empty string would
            # mislead any downstream reader. Legacy callers that pass a
            # real path keep the field. Subsequent upserts never
            # overwrite — the field is initialised at most once.
            if not job.config.get("is_retry_chain"):
                job.config["is_retry_chain"] = True
                if canonical_path:
                    job.config["retry_chain_for"] = canonical_path
                job.config["retry_started_at"] = now_iso
                if not job.config.get("retry_basename"):
                    job.config["retry_basename"] = job.library_name or basename

            job.config["retry_attempt"] = int(attempt)
            job.config["retry_max_attempts"] = int(max_attempts)
            job.config["last_outcome"] = outcome
            job.config.pop("resource_wait", None)
            # Aliases the existing app.js retry badge reads (chip
            # renders on ``is_retry: true && max_retries > 0``).
            job.config["is_retry"] = True
            job.config["max_retries"] = int(max_attempts)

            # State transitions. ``completed_at`` is cleared on
            # re-armed PENDING (chain restart after an attempt) so the
            # Job doesn't look "completed in the past" while it's
            # actually counting down to the next firing.
            if outcome == "scheduled":
                job.status = JobStatus.PENDING
                job.progress.retry_eta = next_run_at
                job.progress.retry_wait_total = wait_seconds
                job.completed_at = None
                job.error = None
                # Clear the worker's last-firing status text so a stale
                # "Queued: waiting to start" or per-file progress
                # line from a prior firing doesn't linger on the row
                # while it's actually counting down to the next retry.
                # The Queue/countdown surface (retry_eta + retry_wait_total
                # above) owns the visual state for PENDING chain rows.
                job.progress.current_item = ""
            elif outcome == "queued_for_slot":
                # Retry callback fired (backoff is over) but waiting for a JobGate
                # slot. Renders through the same ``job_gate.format_wait_message``
                # the dispatch call sites use, so the dashboard never shows two
                # phrasings for one state.
                job.status = JobStatus.PENDING
                job.progress.retry_eta = None
                job.progress.retry_wait_total = None
                job.progress.current_item = format_wait_message(wait_active if wait_active is not None else 0)
                job.error = None
            elif outcome == "running":
                job.status = JobStatus.RUNNING
                job.started_at = job.started_at or now_iso
                job.progress.retry_eta = None
                job.progress.retry_wait_total = None
                # Defensive: if a callback lands directly on
                # outcome="running" as the FIRST chain mutation on an
                # already-COMPLETED originating Job (no prior "scheduled"
                # leg cleared it), ``completed_at`` would still be set
                # — leaving a Job in status=RUNNING with a non-null
                # completed_at, which downstream readers
                # (sort/filter/duration) don't expect. Clear it.
                job.completed_at = None
                job.error = None
            elif outcome == "completed":
                # A leftover warning with no success in the chain is a total failure, as an exhausted chain's is.
                job.status = JobStatus.FAILED if reason and successes == 0 else JobStatus.COMPLETED
                job.completed_at = now_iso
                # A pause (a stop time's included) ends with the chain, as complete_job ends it.
                self.clear_pause_flag(job.id)
                job.progress.retry_eta = None
                job.progress.retry_wait_total = None
                job.error = reason
                # Refresh the chain's publishers snapshot from the
                # successful firing's result so the modal's per-server
                # tiles don't keep rendering the originating dispatch's
                # stale ``published_pending_registration`` after the
                # chain has actually completed. The originating dispatch's
                # snapshot is captured the instant the publishers return —
                # at that moment Jellyfin/Emby may not have indexed the
                # file yet, so the snapshot records pending_registration.
                # By the time a retry attempt actually registers the
                # trickplay (item id resolved, Bridge plugin call wrote
                # the DB row), the chain has moved on. Without this
                # refresh the user sees a green-completed status next to
                # a publisher tile that still claims auto-retry.
                # See ``test_completed_outcome_refreshes_publishers_from_attempt``
                # for the pinned contract.
                if publishers is not None:
                    job.publishers = list(publishers)
            elif outcome == "exhausted":
                job.status = JobStatus.COMPLETED if successes > 0 else JobStatus.FAILED
                job.completed_at = now_iso
                self.clear_pause_flag(job.id)
                job.progress.retry_eta = None
                job.progress.retry_wait_total = None
                job.error = reason or f"Retry chain exhausted after {attempt} attempts"
                # Stale per-firing status doesn't belong on a terminal row.
                job.progress.current_item = ""
                # Same publishers refresh as the completed path — between
                # attempts a publisher may have transitioned (e.g. Plex
                # ``skipped_not_indexed`` → ``skipped_output_exists``).
                # The last firing's snapshot is the most accurate
                # diagnostic of where each server ended up.
                if publishers is not None:
                    job.publishers = list(publishers)

            self._persist_job(job)
            self._emit_event("job_updated", job.to_dict())
        return job

    def update_job_config(self, job_id: str, config: dict[str, Any]) -> None:
        """Update stored config for a job (e.g. when start is deferred due to pause)."""
        with self._lock:
            job = self._jobs.get(job_id)
            if job:
                job.config = dict(config)
                self._persist_job(job)
                self._emit_event("job_updated", job.to_dict())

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

    def update_job_config_if_pending(self, job_id: str, config: dict[str, Any]) -> bool:
        """Update stored config for a job only while it is still PENDING.

        The status check and the write happen under one hold of the manager's lock, so a cancel (or a start) can't
        land between them: files joining a waiting job are never written into a job that will no longer run them.

        Args:
            job_id: Job identifier.
            config: The job's new config.

        Returns:
            True when the config was written; False when the job is missing or no longer pending.
        """
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None or job.status != JobStatus.PENDING:
                return False
            job.config = dict(config)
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
                job.config[LAST_ACTIVE_AT] = _now().isoformat()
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

    def append_publishers(self, job_id: str, publisher_rows: list[dict]) -> None:
        """Append per-publisher outcome rows to a job.

        Called by the multi-server dispatcher after each ``process_canonical_path``
        run so the Jobs UI can show "this file published to Plex (ok), Emby
        (failed)" without users having to grep the log stream.
        """
        if not publisher_rows:
            return
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return
            existing = list(job.publishers or [])
            existing.extend(publisher_rows)
            job.publishers = existing
            self._persist_job(job)
            self._emit_event("job_updated", job.to_dict())

    def set_publishers(self, job_id: str, publisher_rows: list[dict]) -> None:
        """Replace the per-server publisher aggregate on a job.

        Distinct from :meth:`append_publishers` — the dispatcher rebuilds
        a fixed-size per-server summary (one entry per server_id) on
        every task and overwrites the field, so this needs replace
        semantics rather than append. Keeps job.publishers bounded by
        the number of registered media servers, not by file count.
        Saved and announced at most once per ``PUBLISHERS_SAVE_INTERVAL_S``
        per job; the in-memory rows are always the latest.
        """
        with self._lock:
            job = self._jobs.get(job_id)
            if job is None:
                return
            job.publishers = list(publisher_rows or [])
            now = time.monotonic()
            saved_at = self._publishers_saved_at.get(job_id)
            # A job that already ended (a check finishing after a cancel) isn't saved again by anything else.
            ended = job.status in (JobStatus.COMPLETED, JobStatus.FAILED, JobStatus.CANCELLED)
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
        """Store how many of a job's files needed a full decode, and the thumbnail interval they ran with.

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
        error = redact_secrets(error) if error else error
        warning = redact_secrets(warning) if warning else warning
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
                    and job.config.get("last_outcome") in _CHAIN_LIVE_OUTCOMES
                ):
                    # Chain has taken over this Job's lifecycle. The
                    # original dispatch ran successfully but a publisher
                    # returned PUBLISHED_PENDING_REGISTRATION, so the
                    # retry queue mutated this Job to is_retry_chain=true
                    # with PENDING status + retry_eta. The worker's
                    # ``complete_job`` call (job_runner.py post-dispatch)
                    # would otherwise overwrite the chain state back to
                    # COMPLETED, hiding the active retry cadence from
                    # the dashboard. Skip the status transition — chain's
                    # own state machine (driven by ``upsert_retry_chain_job``)
                    # will land the terminal state when the chain finishes
                    # or exhausts.
                    #
                    # Defensive guard (issue #242): the ``last_outcome in
                    # _CHAIN_LIVE_OUTCOMES`` check ensures we only skip
                    # the transition when a chain firing is actually
                    # pending/running. Without it, ANY config-clone path
                    # that leaks ``is_retry_chain=True`` onto a fresh
                    # dispatch (manual reprocess pre-fix, future schedule
                    # clone, settings import) would strand the job in
                    # RUNNING forever because no chain ever fires to
                    # finalize it. The source-side strip in
                    # ``reprocess_job`` is the primary fix; this is
                    # belt-and-braces against the next leak path.
                    #
                    # BUT: still clear the worker-pool bookkeeping. The
                    # dispatch IS done — the worker pool has released
                    # this slot, the cancellation/pause flags were
                    # specific to that worker thread, and leaving them
                    # set would (a) leak job_id in ``_running_job_ids``
                    # (used for live job count), and (b) trip a future
                    # ``is_cancellation_requested`` check inside a
                    # retry firing's per-attempt sub-process. Architecture
                    # review caught this — the chain's own COMPLETED /
                    # EXHAUSTED upsert paths don't clear these either,
                    # so without doing it here the bookkeeping leaks
                    # until restart.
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
        if job is not None and job.status == JobStatus.COMPLETED and (job.config or {}).get("results_versions_redo"):
            try:
                from ..results_versions.actions import mark_redone_if_clean

                mark_redone_if_clean(job)
            except Exception as exc:
                logger.warning("Couldn't record that the redo of older results finished: {}", exc)
        return job

    def cancel_job(self, job_id: str) -> Job | None:
        """Cancel a job.

        Leaves the cancellation flag in place whenever there's a live
        ``run_job`` thread for this id. ``run_job``'s ``finally`` block
        clears the flag as the thread unwinds — that's the single
        source of truth for the flag's lifetime. Clearing it here on a
        PENDING job was a pre-J-pendinglongtail-era shortcut: back
        when PENDING implied "no thread yet", the clear was free.
        Now PENDING can also mean "thread running, waiting for the
        dispatcher to hand us a worker" (see job_runner.py's removal
        of the premature ``start_job`` call). If we cleared the flag
        in that case, the orchestrator's ``cancel_check`` lambda would
        flip back to False mid-loop and the job would finish its
        enumeration before actually stopping — the exact
        "cancel-button-does-nothing" UX we're trying to avoid.

        For jobs that truly have no in-flight thread (cancelled before
        any worker spawned) the stale flag is harmless: IDs are UUIDs
        so nothing else will ever poll it.
        """
        job, _reason = self._cancel_job(job_id, active_only=False)
        return job

    def cancel_job_if_active(self, job_id: str) -> tuple[Job | None, str | None]:
        """Cancel a job only if it is still PENDING or RUNNING, deciding under the manager lock.

        Used by the bulk-cancel route so a job that finished after the caller
        looked at it gets no cancellation flag or "Cancellation requested by
        user" log line. Otherwise it behaves like the row Cancel button,
        including cancelling a retry-chain head's pending or running retries.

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
                job.status = JobStatus.CANCELLED
                job.paused = False
                job.completed_at = datetime.now(UTC).isoformat()
                job.progress.retry_eta = None
                job.progress.retry_wait_total = None
                job.progress.current_item = ""
                self._running_job_ids.discard(job_id)
                self.clear_pause_flag(job_id)
                self.clear_active_worker_pool(job_id)
                self._persist_job(job)
                self._emit_event("job_cancelled", job.to_dict())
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
                    if child.status not in (JobStatus.PENDING, JobStatus.RUNNING):
                        continue
                    child.status = JobStatus.CANCELLED
                    child.error = "Parent retry chain was cancelled."
                    child.completed_at = datetime.now(UTC).isoformat()
                    child.progress.retry_eta = None
                    child.progress.retry_wait_total = None
                    child.progress.current_item = ""
                    self._running_job_ids.discard(child.id)
                    self.clear_pause_flag(child.id)
                    self._persist_job(child)
                    self._emit_event("job_cancelled", child.to_dict())
        if cancelled:
            logger.info("Cancelled job {}", job_id)
        return job, None

    def delete_job(self, job_id: str) -> bool:
        """Delete a job and any retry children that point at it.

        Retry children (``is_retry`` + ``parent_job_id``, or legacy
        ``is_retry_attempt`` + ``parent_chain_id``) are hidden from the queue
        UI but still counted by ``get_stats``. Without this cascade, deleting
        a chain head from the queue leaves orphan children that keep the
        Failed KPI inflated — see discussion #239.

        Refuses (returns False) if the head OR any descendant is currently
        running; the caller should cancel first.
        """
        deleted_ids: list[str] = []
        with self._lock:
            if job_id not in self._jobs:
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
            for jid in child_ids:
                # A retry still counting down to its run stops instead of running for a deleted chain.
                if self._jobs[jid].status is JobStatus.PENDING:
                    self.request_cancellation(jid)
            for jid in (job_id, *child_ids):
                self._delete_job_log_file(jid)
                self._delete_file_results(jid)
                self._job_logs.pop(jid, None)
                removed = self._jobs.pop(jid)
                self._publishers_saved_at.pop(jid, None)
                self._persist_delete(jid, input_reference=(removed.config or {}).get("file_paths_ref"))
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
        valid_terminal = {JobStatus.COMPLETED, JobStatus.FAILED, JobStatus.CANCELLED}
        if statuses:
            target = {JobStatus(s) for s in statuses if s in {e.value for e in valid_terminal}}
        else:
            target = valid_terminal
        return len(self._clear_terminal_jobs(target))

    def clear_finished_jobs_by_id(self, job_ids: list[str]) -> list[str]:
        """Remove only the listed jobs, and only if they are finished.

        Args:
            job_ids: Jobs the user selected. Running, queued and unknown ids are left alone.

        Returns:
            Ids actually removed (a cleared chain head also takes its finished retry rows).

        """
        terminal = {JobStatus.COMPLETED, JobStatus.FAILED, JobStatus.CANCELLED}
        return self._clear_terminal_jobs(terminal, only_ids=set(job_ids))

    def _clear_terminal_jobs(self, target: set[JobStatus], only_ids: set[str] | None = None) -> list[str]:
        valid_terminal = {JobStatus.COMPLETED, JobStatus.FAILED, JobStatus.CANCELLED}
        with self._lock:
            children_by_parent: dict[str, list[str]] = {}
            for job_id, job in self._jobs.items():
                parent_id = _retry_parent_id_of(job)
                if parent_id:
                    children_by_parent.setdefault(parent_id, []).append(job_id)

            to_delete: list[str] = []
            queued: set[str] = set()
            for job_id, job in self._jobs.items():
                if job.status not in target or (only_ids is not None and job_id not in only_ids):
                    continue
                head = self._jobs.get(_retry_parent_id_of(job) or "")
                # Finished retry rows are the history of a chain that is still going; keep them.
                if head is not None and head.status not in valid_terminal:
                    continue
                to_delete.append(job_id)
                queued.add(job_id)
            # A cleared chain head takes its finished retry rows with it, as delete_job does.
            for job_id in list(to_delete):
                for child_id in children_by_parent.get(job_id, []):
                    if child_id not in queued and self._jobs[child_id].status in valid_terminal:
                        to_delete.append(child_id)
                        queued.add(child_id)
            for job_id in to_delete:
                self._delete_job_log_file(job_id)
                self._delete_file_results(job_id)
                self._job_logs.pop(job_id, None)
                removed = self._jobs.pop(job_id)
                self._publishers_saved_at.pop(job_id, None)
                self._persist_delete(job_id, input_reference=(removed.config or {}).get("file_paths_ref"))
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

    # ========================================================================
    # Job Logs Management
    # ========================================================================

    def add_log(self, job_id: str, message: str) -> None:
        """Add a log message for a job (in-memory and append to file), secrets masked (``utils.redact_secrets``)."""
        # The job's logged lines queued before this one come first. Not while this thread holds the manager's lock (a
        # cancel's line): the sink's own appends need that lock, so waiting would deadlock.
        if not self._lock._is_owned():  # type: ignore[attr-defined]
            wait_for_job_log(job_id)
        message = redact_secrets(message)
        line = f"[{log_clock()}] {message}"
        log_path = os.path.join(self._job_logs_dir, f"{job_id}.log")
        with self._lock:
            if job_id not in self._job_logs:
                self._job_logs[job_id] = deque(maxlen=self._max_log_lines)
            self._job_logs[job_id].append(line)
        # The file append takes its own lock, not the manager's, which progress updates share. It never takes the
        # manager's lock inside it, so a caller already holding that one (a cancel) can't deadlock with it.
        with self._log_write_lock:
            try:
                with open(log_path, "a") as f:
                    f.write(line + "\n")
            except OSError as e:
                logger.debug("Could not append to job log {}: {}", log_path, e)

    def _read_log_file(self, job_id: str) -> list[str] | None:
        """Read a job's log file without holding the manager lock; ``None`` when it can't be read.

        Reading a large file under the lock would stall every progress update and log append.
        """
        log_path = os.path.join(self._job_logs_dir, f"{job_id}.log")
        if not os.path.isfile(log_path):
            return None
        try:
            with open(log_path) as f:
                return [line.rstrip("\n") for line in f if line]
        except OSError:
            return None

    def get_logs(self, job_id: str, last_n: int | None = None) -> list[str]:
        """Get logs for a job (file-first; falls back to in-memory deque).

        The in-memory deque is capped at ``_max_log_lines``, so a long scan's first lines age out of it;
        the file has every line because ``add_log`` writes to both. The deque is the fallback for
        when the file write failed.
        """
        file_lines = self._read_log_file(job_id)
        if file_lines is not None:
            return file_lines[-last_n:] if last_n else file_lines
        with self._lock:
            if job_id in self._job_logs:
                logs = list(self._job_logs[job_id])
                if last_n:
                    return logs[-last_n:]
                return logs
            job = self._jobs.get(job_id)
            if job and job.config.get("is_retry_chain"):
                # Retry-chain rows are EPHEMERAL UI state — they never write
                # a per-attempt log file, so pre-fix the retention-fallback
                # branch below misled users into thinking real logs had
                # been pruned. Synthesize a chain-status summary instead.
                logs = _synthesize_retry_chain_log_lines(job)
                if last_n:
                    return logs[-last_n:]
                return logs
            if job and job.status in (
                JobStatus.COMPLETED,
                JobStatus.FAILED,
                JobStatus.CANCELLED,
            ):
                return [LOG_RETENTION_CLEARED_MESSAGE]
            return []

    def get_logs_paginated(self, job_id: str, offset: int = 0, limit: int | None = None) -> dict[str, Any]:
        """Get a slice of log lines with total count for pagination.

        Same file-first preference as :meth:`get_logs` so paged
        readers can scroll back to the actual start of the job, not the
        deque-cap-truncated version.
        """
        all_lines = self._read_log_file(job_id)
        if all_lines is not None:
            total = len(all_lines)
            end = offset + limit if limit is not None else total
            return {"lines": all_lines[offset:end], "total_lines": total, "offset": offset}

        with self._lock:
            if job_id in self._job_logs:
                logs = list(self._job_logs[job_id])
                total = len(logs)
                sliced = logs[offset : offset + limit] if limit is not None else logs[offset:]
                return {"lines": sliced, "total_lines": total, "offset": offset}

            job = self._jobs.get(job_id)
            if job and job.config.get("is_retry_chain"):
                logs = _synthesize_retry_chain_log_lines(job)
                total = len(logs)
                sliced = logs[offset : offset + limit] if limit is not None else logs[offset:]
                return {"lines": sliced, "total_lines": total, "offset": offset}
            if job and job.status in (
                JobStatus.COMPLETED,
                JobStatus.FAILED,
                JobStatus.CANCELLED,
            ):
                return {
                    "lines": [LOG_RETENTION_CLEARED_MESSAGE],
                    "total_lines": 1,
                    "offset": 0,
                }
            return {"lines": [], "total_lines": 0, "offset": 0}

    # ========================================================================
    # Per-File Result Tracking
    # ========================================================================

    def _file_results_path(self, job_id: str) -> str:
        """Return the JSONL file path for per-file results of a job."""
        return os.path.join(self._job_file_results_dir, f"{job_id}.jsonl")

    # Per-outcome soft cap on the JSONL file. A full-library scan can
    # iterate 100k+ items; persisting every one would bloat the config
    # volume and kill the GET /api/jobs/<id>/files endpoint's response
    # time. The cap is applied at append time per-outcome — once a
    # given outcome's bucket fills, further rows for THAT outcome are
    # dropped (a one-shot per-outcome truncation marker is written so
    # the UI can surface "+N more not shown" for that bucket
    # specifically). Other outcomes keep accepting rows.
    #
    # Per-outcome (not a single shared cap) so a 95k-row flood of
    # ``generated`` can't push out the user's 47 ``failed`` rows. With
    # outcome buckets of 5000 each, JSONL stays bounded; in
    # practice rare outcomes (failed, unresolved_vendor, etc.) sit at
    # double-digit row counts while only the noisy happy-path outcomes
    # (generated, skipped_bif_exists) ever hit cap.
    _FILE_RESULTS_PER_OUTCOME_CAP = 5000

    @staticmethod
    def _file_result_bucket(outcome: str, servers: list[dict] | None) -> str:
        """Keep incomplete chapter rows independently of routine scrubber successes."""
        if any(
            isinstance(server, dict)
            and server.get("status") in {"published_pending_chapters", "published_chapters_failed"}
            for server in servers or []
        ):
            return "chapter_incomplete"
        # A file whose scrubber already existed keeps a routine top-level outcome while its chapters failed or wait.
        statuses = chapter_artifact_statuses(servers)
        if statuses & {"failed", "waiting", "pending"}:
            return "chapter_incomplete"
        if "skipped" in statuses:
            return "chapter_skipped"
        return outcome

    def record_file_result(
        self,
        job_id: str,
        file_path: str,
        outcome: str,
        reason: str = "",
        worker: str = "",
        servers: list[dict] | None = None,
        server_messages: bool = False,
        uncapped: bool = False,
    ) -> None:
        """Append a per-file processing result to the job's JSONL file.

        Args:
            job_id: Job identifier.
            file_path: Absolute path of the media file processed.
            outcome: Outcome key string: a ProcessingResult value (e.g. "generated", "failed") or a job kind's
                outcome key (e.g. "markers_published").
            reason: Human-readable detail (skip/failure reason).
            worker: Worker display name (e.g. "GPU Worker 1 (NVIDIA RTX 4090)").
            servers: Per-publisher attribution list. Each entry is the
                flat dict shape Worker._capture_publishers builds. The Jobs
                UI uses this to show per-server pills on each file row
                so the user can see which servers received each preview
                (single-server installs always get one pill; multi-server
                fan-out gets one per target).
            server_messages: Keep each server's own message on its entry when the row's reason doesn't already say
                it (Intro & Credits: "Keeping Plex's credits"). Preview rows leave it out: their per-server
                "Published" never matches the "Published to N servers" reason and would grow every row.
            uncapped: Write the row even when its outcome's bucket is full. For a retry's rows on its chain head:
                they replace a file's earlier row, and a dropped one leaves the stale row as the file's latest
                result, which the retry scan then retries until the chain runs out.
        """
        path = self._file_results_path(job_id)
        bucket = self._file_result_bucket(outcome, servers)

        # Soft-cap check is O(1) via an in-memory per-job, per-outcome
        # counter, lazily seeded from disk on the first call. The naive
        # approach (re-scanning the JSONL each call) is O(n) per call
        # and turns a 100k-item scan past the cap into ~475M file reads.
        #
        # Per-outcome (not a single shared count) so a 95k flood of
        # ``generated`` rows can't crowd out the rare-but-interesting
        # ``failed`` / ``unresolved_vendor`` rows the user actually
        # filters to in the Files panel.
        # Incomplete chapters get their own bounded bucket even though
        # their successful scrubber makes the file's outcome ``generated``.
        with self._file_result_counts_lock:
            if job_id not in self._file_result_counts:
                seeded: dict[str, int] = {}
                if os.path.isfile(path):
                    try:
                        with open(path) as f:
                            for line in f:
                                line = line.strip()
                                if not line:
                                    continue
                                try:
                                    rec = json.loads(line)
                                except json.JSONDecodeError:
                                    continue
                                # Truncation markers don't count toward
                                # any outcome's cap: they are counted under
                                # their own ``truncated:<outcome>`` key,
                                # which says the marker is already written.
                                rec_outcome = rec.get("outcome", "")
                                if not rec_outcome:
                                    continue
                                rec_bucket = self._file_result_bucket(rec_outcome, rec.get("servers"))
                                seeded[rec_bucket] = seeded.get(rec_bucket, 0) + 1
                    except OSError as e:
                        logger.debug("Could not seed file-results counter for {}: {}", path, e)
                self._file_result_counts[job_id] = seeded

            counts = self._file_result_counts[job_id]
            current = counts.get(bucket, 0)
            if current >= self._FILE_RESULTS_PER_OUTCOME_CAP and not uncapped:
                # One-shot per-outcome truncation marker on the first
                # dropped record only; subsequent calls for the same
                # outcome are silent O(1) returns. Other outcomes keep
                # accepting rows independently. Its own key, not the row
                # count, says it is written: uncapped rows take the count
                # past the cap without dropping anything.
                marker_key = f"truncated:{bucket}"
                if not counts.get(marker_key):
                    marker = {
                        "file": "",
                        "outcome": marker_key,
                        "reason": (
                            f"Only the first {self._FILE_RESULTS_PER_OUTCOME_CAP} files with the outcome "
                            f"{bucket!r} are listed. All files were processed, and the job summary "
                            "counts are complete."
                        ),
                        "worker": "",
                        "ts": log_clock(),
                    }
                    try:
                        with open(path, "a") as f:
                            f.write(json.dumps(marker, separators=(",", ":")) + "\n")
                        counts[marker_key] = 1
                    except OSError as e:
                        logger.debug("Could not append truncation marker to {}: {}", path, e)
                return

        # when no explicit reason was supplied (the worker's
        # success/skip path), synthesise one from the publisher messages
        # so the UI doesn't show a column of "(no reason)" rows. Picks
        # the first non-empty message; on multi-server fan-out the
        # full per-server list is in the `servers` field below.
        derived_reason = reason
        if not derived_reason and servers:
            for s in servers:
                msg = (s or {}).get("message") or ""
                if msg:
                    derived_reason = msg
                    break
        # Served by the Files panel: a publisher's or worker's exception text can carry a server URL with its token.
        derived_reason = redact_secrets(derived_reason)

        record: dict[str, Any] = {
            "file": file_path,
            "outcome": outcome,
            "reason": derived_reason,
            "worker": worker,
            "ts": log_clock(),
        }
        # Slim per-server attribution — keep the JSONL compact (no
        # canonical_path duplication, no frame_source unless it differs
        # from the boring "extracted" default). One entry per
        # (server, adapter) the file fanned out to.
        bif_path = ""
        if servers:
            slim = []
            for s in servers:
                if not isinstance(s, dict):
                    continue
                entry = {
                    "id": s.get("server_id") or "",
                    "name": s.get("server_name") or "",
                    "type": (s.get("server_type") or "").lower(),
                    "status": s.get("status") or "",
                }
                fs = s.get("frame_source") or ""
                if fs and fs != "extracted":
                    entry["frame_source"] = fs
                if isinstance(s.get("artifacts"), dict) and s["artifacts"]:
                    entry["artifacts"] = s["artifacts"]
                # Why a row is waiting (e.g. the server hasn't indexed the file yet); preview rows carry none.
                if s.get("reason_code"):
                    entry["reason_code"] = s["reason_code"]
                # An Intro & Credits row published after its file was replaced (markers.outcomes.VERIFY_LATER): a job
                # revived after a restart reads it back to still queue that file's later check.
                if s.get("verify_later"):
                    entry["verify_later"] = True
                # One loudness stream may fail permanently while another still needs a later attempt.
                if s.get("retryable") is True:
                    entry["retryable"] = True
                message = redact_secrets(s.get("message") or "")
                if server_messages and message and message != derived_reason:
                    entry["message"] = message
                slim.append(entry)
                # First publisher with a .bif output wins. We surface this
                # at the top level (not on each server entry) because the
                # Files-panel inspector button is per-file, not per-server,
                # and the BIF viewer only needs one valid path. Plex bundle
                # outputs are always single-file `index-sd.bif`; Jellyfin
                # trickplay manifests have a sidecar that's not openable
                # here so we filter to .bif explicitly.
                if not bif_path:
                    for op in s.get("output_paths") or []:
                        if isinstance(op, str) and op.endswith(".bif"):
                            bif_path = op
                            break
            if slim:
                record["servers"] = slim
        if bif_path:
            # Surfaced as a top-level field so the Files panel's inspector
            # link can open /inspector?bif=<path> for a row whose file isn't
            # a full path (a full path opens /inspector?path=<file>).
            record["bif_path"] = bif_path

        try:
            with open(path, "a") as f:
                f.write(json.dumps(record, separators=(",", ":")) + "\n")
            with self._file_result_counts_lock:
                # Counter dict is guaranteed to exist after the
                # cap-check block above seeded it under the same lock.
                counts = self._file_result_counts.setdefault(job_id, {})
                counts[bucket] = counts.get(bucket, 0) + 1
        except OSError as e:
            logger.debug("Could not append file result to {}: {}", path, e)

    def get_file_results(
        self,
        job_id: str,
        outcome_filter: str = "",
        search: str = "",
        dedup_by_path: bool = True,
    ) -> list[dict]:
        """Read per-file results for a job from its JSONL file.

        Args:
            job_id: Job identifier.
            outcome_filter: If set, only return records matching this outcome.
            search: If set, only return records whose file path contains this substring (case-insensitive).
            dedup_by_path: When True (default), the JSONL is collapsed to one
                record per file path — the LAST row written wins. Retry
                attempts append a new row per re-attempted path, so without
                dedup the Files panel would show duplicate entries for the
                same file. Existing callers that need the raw append-only
                stream (e.g. audit-log style consumers) can opt out with
                ``dedup_by_path=False``.

        Returns:
            List of result dicts, each with keys: file, outcome, reason, worker, ts.
        """
        path = self._file_results_path(job_id)
        if not os.path.isfile(path):
            return []
        results: list[dict] = []
        search_lower = search.lower() if search else ""
        try:
            with open(path) as f:
                for line in f:
                    line = line.strip()
                    if not line:
                        continue
                    try:
                        record = json.loads(line)
                    except json.JSONDecodeError:
                        continue
                    if outcome_filter and record.get("outcome") != outcome_filter:
                        continue
                    if search_lower and search_lower not in record.get("file", "").lower():
                        continue
                    results.append(record)
        except OSError as e:
            logger.debug("Could not read file results from {}: {}", path, e)

        if not dedup_by_path:
            return results

        # Collapse to last-write-wins per file path so retry-attempt rows
        # (appended on top of the initial dispatch's rows) supersede the
        # earlier state in the Files panel. Truncation markers (empty
        # ``file``) are preserved as-is.
        seen_by_path: dict[str, int] = {}
        for idx, record in enumerate(results):
            file_path = record.get("file") or ""
            if not file_path:
                continue
            seen_by_path[file_path] = idx
        keep_indices = set(seen_by_path.values())
        deduped: list[dict] = []
        for idx, record in enumerate(results):
            file_path = record.get("file") or ""
            if not file_path or idx in keep_indices:
                deduped.append(record)
        return deduped

    def _delete_file_results(self, job_id: str) -> None:
        """Remove file results and durable loudness continuation. Caller must hold _lock."""
        from ..loudness.resume import delete_ledger

        try:
            delete_ledger(self.config_dir, job_id)
        except OSError as exc:
            logger.warning("Could not remove loudness continuation for {}: {}", job_id, exc)
        path = self._file_results_path(job_id)
        try:
            if os.path.isfile(path):
                os.remove(path)
        except OSError as e:
            logger.debug("Could not remove file results {}: {}", path, e)
        # Drop the in-memory counter so a future job that reuses this id
        # (or a fresh fixture) doesn't inherit a stale "saturated" state.
        with self._file_result_counts_lock:
            self._file_result_counts.pop(job_id, None)

    # ========================================================================
    # Worker Status Management
    # ========================================================================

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

    # ========================================================================
    # Cancellation Management
    # ========================================================================

    def request_cancellation(self, job_id: str) -> bool:
        """Request cancellation of a job."""
        with self._lock:
            if job_id in self._jobs:
                self._cancellation_flags[job_id] = True
                return True
            return False

    def is_cancellation_requested(self, job_id: str) -> bool:
        """Check if cancellation has been requested for a job."""
        # No lock: one dict lookup is atomic, and every check thread asks this several times a file, so waiting for
        # the manager's lock (held by progress updates and log appends) slowed every check.
        return self._cancellation_flags.get(job_id, False)

    def clear_cancellation_flag(self, job_id: str) -> None:
        """Clear the cancellation flag for a job."""
        with self._lock:
            if job_id in self._cancellation_flags:
                del self._cancellation_flags[job_id]

    # ========================================================================
    # Pause / Resume Management
    # ========================================================================

    def _set_pause_reasons(self, job: Job, reasons: set[str]) -> None:
        """Update persisted compatibility fields and the in-memory wake event under the manager lock."""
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
        event = self._pause_events.setdefault(job.id, threading.Event())
        event.clear() if job.paused else event.set()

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
        """Remove only this caller's pause cause; a remaining owner keeps the job held."""
        with self._lock:
            job = self._jobs.get(job_id)
            if not job or job.status not in (JobStatus.PENDING, JobStatus.RUNNING):
                return False
            reasons = job_pause_reasons(job)
            reason = "schedule" if only_paused_by_schedule else "manual"
            if reason not in reasons:
                return False
            reasons.remove(reason)
            self._set_pause_reasons(job, reasons)
            self._persist_job(job)
            self._emit_event("job_paused" if job.paused else "job_resumed", {"job_id": job_id, "paused": job.paused})
        self.add_log(job_id, f"INFO - {reason.title()} pause cleared.")
        self._log_pause_change(job, f"resumed ({reason} pause cleared)")
        return True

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
            self._pause_events.pop(job_id, None)
            job = self._jobs.get(job_id)
            if job and job.status in (JobStatus.COMPLETED, JobStatus.FAILED, JobStatus.CANCELLED):
                job.paused = False
                job.config = {
                    key: value
                    for key, value in (job.config or {}).items()
                    if key not in (PAUSED_BY_SCHEDULE, JOB_PAUSE_REASONS)
                }

    # ========================================================================
    # Active Worker Pool Management
    # ========================================================================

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


# Global job manager instance
_job_manager: JobManager | None = None
_job_lock = threading.Lock()


def _resolve_default_config_dir() -> str:
    """Return ``CONFIG_DIR`` from the environment, read on every call.

    Read lazily rather than at import so a test that sets ``CONFIG_DIR`` after this module loads still takes effect.
    """
    return os.environ.get("CONFIG_DIR", "/config")


# Each running job's log sink by job id (JobLogSink registers itself, stop() takes it off).
_job_log_sinks: dict[str, "JobLogSink"] = {}


def wait_for_job_log(job_id: str) -> None:
    """Return once every line the job's ``JobLogSink`` has queued so far is in its log (no sink: at once).

    Args:
        job_id: The job.
    """
    sink = _job_log_sinks.get(job_id)
    if sink is not None:
        sink.wait_for_queued()


class JobLogSink:
    """A job's own log handler sink (``logger.add(JobLogSink(...), ...)``, without ``enqueue``).

    The logging thread only queues the line; one thread of the sink's own hands lines to ``JobManager.add_log`` in
    order. Loguru's ``enqueue`` did the same through a cross-process pipe, pickling every record: about a tenth of a
    done file's check. A line added to the job's log directly (``add_log`` from any other thread) first waits for the
    lines queued before it, and ``logger.remove`` calls :meth:`stop`, which returns once every queued line is in.
    """

    def __init__(self, manager: JobManager, job_id: str) -> None:
        """Start the sink's thread and register it for the job's direct log lines.

        Args:
            manager: The job manager whose log gets the lines.
            job_id: The job.
        """
        self._manager = manager
        self._job_id = job_id
        self._lines: queue.SimpleQueue[str | threading.Event | None] = queue.SimpleQueue()
        self._stopping = False
        self._stop_lock = threading.Lock()
        self._thread = threading.Thread(target=self._drain, name=f"job-log-{job_id[:8]}", daemon=True)
        self._thread.start()
        _job_log_sinks[job_id] = self

    def write(self, message: Any) -> None:
        """Queue one record's line (loguru's sink call)."""
        record = message.record
        self._lines.put(f"{record['level'].name} - {record['message']}")

    def wait_for_queued(self) -> None:
        """Return once every line queued so far is in the job's log."""
        if threading.current_thread() is self._thread:
            return
        done = threading.Event()
        with self._stop_lock:
            # Queued before stop()'s end marker, or not at all (stop() itself waits for every line).
            if self._stopping or not self._thread.is_alive():
                return
            self._lines.put(done)
        done.wait(timeout=30)

    def stop(self) -> None:
        """Wait until every queued line is in the job's log, then end the thread (loguru calls it on remove)."""
        with self._stop_lock:
            self._stopping = True
            self._lines.put(None)
        self._thread.join(timeout=30)
        # Kept registered until the lines are in, so another thread's direct line still lands after them.
        if _job_log_sinks.get(self._job_id) is self:
            _job_log_sinks.pop(self._job_id, None)

    def _drain(self) -> None:
        while (line := self._lines.get()) is not None:
            if isinstance(line, threading.Event):
                line.set()
                continue
            try:
                self._manager.add_log(self._job_id, line)
            except Exception as exc:
                logger.debug("Could not add a line to job {}'s log: {}", self._job_id, exc)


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
    global _job_manager
    with _job_lock:
        if _job_manager is None:
            _job_manager = JobManager(config_dir=config_dir or _resolve_default_config_dir(), socketio=socketio)
        else:
            if config_dir and _job_manager.config_dir != config_dir:
                _job_manager.close()
                _job_manager = JobManager(config_dir=config_dir, socketio=socketio)
            elif socketio and _job_manager.socketio is None:
                _job_manager.set_socketio(socketio)
        return _job_manager
