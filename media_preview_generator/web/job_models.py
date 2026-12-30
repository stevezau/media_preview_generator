"""What a job is: its statuses, priority, progress and worker rows, and the rules read off a job alone."""

from collections.abc import Iterable
from dataclasses import asdict, dataclass, field, fields
from datetime import UTC, datetime
from enum import Enum
from typing import Any

from ..job_kinds import (
    JOB_KIND_PREVIEWS,
    PRIORITY_HIGH,
    PRIORITY_LOW,
    PRIORITY_NORMAL,
    parse_job_kind,
)
from ..jobs.sources import source_label
from ..utils import parse_utc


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


def due_time(config: dict | None) -> datetime | None:
    """When a job that waits may start.

    That is ``retry_not_before`` (every kind but previews), ``scheduled_at`` (a preview retry) or, when a pause stopped
    its countdown, the later ``RETRY_HELD_UNTIL``.

    Returns:
        That time (UTC), or None when the job has none that can be read.
    """
    cfg = config or {}
    times = [
        when for key in ("retry_not_before", "scheduled_at", RETRY_HELD_UNTIL) if (when := parse_utc(cfg.get(key)))
    ]
    return max(times, default=None)


def job_pause_reasons(job: "Job") -> set[str]:
    """Who holds the job paused: its ``pause_reasons``."""
    raw = (job.config or {}).get(JOB_PAUSE_REASONS)
    if isinstance(raw, list):
        return {reason for reason in raw if isinstance(reason, str) and reason in {"manual", "schedule"}}
    return set()


# A waiting job's config keys for a countdown that Pause all or quiet hours stopped: the seconds it had left, saved when
# the pause starts, and the moment they run out, saved when it ends (a preview retry's is its ``scheduled_at``).
RETRY_WAIT_LEFT = "retry_wait_left_s"
RETRY_HELD_UNTIL = "retry_held_until"

# The config keys a running job writes about its own holds and saved progress. A start call's overrides are a snapshot
# of the config, so every runner leaves these as they are now.
RUNNER_STATE_CONFIG_KEYS: tuple[str, ...] = (
    "pause_reasons",
    "paused_by_schedule",
    "resource_wait",
    "parked_checkpoint",
    RETRY_WAIT_LEFT,
    RETRY_HELD_UNTIL,
)

# The config keys that record what a job's own run did (its retry chain, waits, holds and saved progress), as
# opposed to what it was asked to do. ``reprocess_job`` strips them, so a Re-run starts fresh: a copied
# ``is_retry_chain`` once left the new job RUNNING for good (issue #242). A new per-run key goes here.
RETRY_STATE_CONFIG_KEYS: tuple[str, ...] = (
    "is_retry",
    "is_retry_chain",
    "retry_started_at",
    "retry_basename",
    "retry_delay",
    "retry_attempt",
    "retry_not_before",
    "retry_baseline",
    "retry_baseline_in_input",
    "retry_sender_paths",
    "retry_head_paths",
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
    *RUNNER_STATE_CONFIG_KEYS,
    "file_counts_from_retry",
    "retry_owed",
    # Stored by retries that earlier versions queued.
    "regenerated_paths",
    "files_sealed",
    "force_fire_now",
    "slot_wait_since",
    "last_active_at",
    "chapter_warning_dismissed",
    "webhook_debounce_pending",
    "webhook_delay_mode",
    "webhook_fire_at",
    "webhook_server_id",
    "webhook_batch_opened_at",
    "webhook_batch_max_wait",
)

# ``last_outcome`` values that mean a retry chain is actively firing
# (a child dispatch is mid-flight, waiting for a slot, or scheduled
# to fire). Used by ``complete_job``'s chain-active guard to skip
# the terminal transition ONLY when the chain truly owns the
# lifecycle. Terminal outcomes (``completed`` / ``exhausted``) and
# absence (config-clone leakage) fall through to the normal
# transition so the dispatch can land in COMPLETED / FAILED.
CHAIN_LIVE_OUTCOMES: frozenset[str] = frozenset({"scheduled", "queued_for_slot", "running"})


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
    return bool(cfg.get("is_retry_chain")) and cfg.get("last_outcome") in CHAIN_LIVE_OUTCOMES


def holdable_schedule_jobs(jobs: Iterable["Job"], schedule_id: str) -> list[tuple["Job", "Job"]]:
    """The unfinished jobs of a schedule that its stop time can hold and its start tick can resume.

    A live retry chain's head does no work and refuses a pause, so its pending or running retry stands for it.

    Args:
        jobs: Every job (``JobManager.get_all_jobs``).
        schedule_id: The schedule's id.

    Returns:
        ``(owner, held)`` pairs: the job carrying the schedule's id, and the job to pause or resume for it.
    """
    jobs = list(jobs)
    active = (JobStatus.PENDING, JobStatus.RUNNING)
    pairs: list[tuple[Job, Job]] = []
    for owner in jobs:
        if owner.parent_schedule_id != schedule_id or owner.status not in active:
            continue
        if not is_live_retry_chain(owner.config):
            pairs.append((owner, owner))
            continue
        pairs.extend(
            (owner, job)
            for job in jobs
            if job.status in active
            and (job.config or {}).get("is_retry")
            and (job.config or {}).get("parent_job_id") == owner.id
        )
    return pairs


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
        due = parse_utc(eta)
        remaining = int((due - datetime.now(UTC)).total_seconds()) if due else 0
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
DEFAULT_JOB_HISTORY_DAYS = 30


def utc_now() -> datetime:
    return datetime.now(UTC)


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


# The statuses a job ends in.
TERMINAL_STATUSES: frozenset[JobStatus] = frozenset({JobStatus.COMPLETED, JobStatus.FAILED, JobStatus.CANCELLED})


def is_user_visible_job(job: "Job") -> bool:
    """Whether a Job should appear in user-facing surfaces (queue, KPI tile).

    Retry children are bookkeeping rows — the queue collapses them under the
    chain head (one row per file). Stats must agree, otherwise discussion #239
    repeats: deleting the visible failed row leaves a stale failed count
    backed by hidden children. Single source of truth for the predicate;
    ``routes/api_jobs.get_jobs`` and ``JobManager.get_stats`` both import it.
    """
    cfg = job.config or {}
    if cfg.get("is_retry") and not cfg.get("is_retry_chain"):
        return False
    return True


def retry_parent_id_of(job: "Job") -> str | None:
    """Chain head ID a retry child points at, or None for non-retry rows."""
    cfg = job.config or {}
    return cfg.get("parent_job_id") if cfg.get("is_retry") else None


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
    #: The GPU it runs on (``cuda:0``); None for a CPU worker.
    device: str | None = None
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
    # worker is busy with — e.g. "Looking up the file on EmbyTest…"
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
    # Files that needed a slow decode because their snapshot frames were further apart than the thumbnail interval
    # (JobTracker.slow_path_files), and that interval in seconds.
    slow_path_files: int = 0
    slow_path_interval: int = 0

    def to_dict(self) -> dict:
        """Serialize to dictionary."""
        return asdict(self)


def _waiting_server_types(publishers: list[dict]) -> list[str]:
    """The server types with files still waiting for a retry, so the Dashboard can explain the wait for each."""
    # Imported here: the processing package imports the vendor processors, which this module must not pull in.
    from ..processing.retry_queue import publisher_retry_count

    types = {
        str(publisher.get("server_type") or "").lower()
        for publisher in publishers
        if isinstance(publisher, dict) and publisher_retry_count(publisher) > 0
    }
    return sorted(types - {""})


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
    # See ``_spawn_retry_job`` in ``jobs/preview_retry.py`` for the
    # source-vs-pin discrimination logic — getting this wrong has shipped
    # before.
    server_id: str | None = None
    server_name: str | None = None
    server_type: str | None = None  # plex / emby / jellyfin
    # Per-publisher outcomes from the multi-server dispatcher. Each entry:
    # {server_id, server_name, server_type, adapter_name, status, message,
    #  canonical_path}. Persists in jobs.db so historical jobs keep their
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
            "waiting_server_types": _waiting_server_types(self.publishers or []),
            # A schedule's Previews job saves no source (the scheduler reads one as "not a whole-library scan").
            "source_label": source_label(
                (self.config or {}).get("source") or ("schedule" if self.parent_schedule_id else "")
            ),
            "progress": chain_waiting_progress(self) or self.progress.to_dict(),
            "error": self.error,
            "config": self.config,
            "paused": self.paused,
            "priority": self.priority,
            "parent_schedule_id": self.parent_schedule_id,
            "kind": self.kind,
        }
