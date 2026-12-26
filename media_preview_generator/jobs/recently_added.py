"""Creates the job of a scheduled "Recently added" scan."""

import threading
from datetime import UTC, datetime, timedelta

from loguru import logger

from ..job_kinds import JOB_KIND_PREVIEWS
from ..web.job_models import Job, incoming_job_priority, parse_priority
from ..web.job_start import failed_unless_started
from ..web.jobs import JobManager, get_job_manager
from .preview_config import RECENTLY_ADDED_JOB_SOURCE, recently_added_since
from .start import start_job_async

_recently_added_creation_lock = threading.RLock()


def start_recently_added_job_async(
    *,
    schedule_id: str,
    server_id: str | None,
    library_ids: list[str] | None,
    lookback_hours: float,
    library_name: str,
    priority: int | None = None,
    follow_up_kinds: list[str] | None = None,
    make_previews: bool = True,
) -> str:
    """Create the Job for a scheduled "Recently Added" scan and start it through the preview runner.

    The scan is a preview job like any other (``start_job_async``): it waits for a JobGate slot, shows in the
    Jobs UI, can be paused and cancelled, writes a Files-panel row per file, retries the files a server hasn't indexed
    yet, and is revived after a restart. ``run_processing`` runs it as a Recently Added scan
    (:func:`~media_preview_generator.jobs.orchestrator._run_recently_added_multi_server`) because its config carries
    ``lookback_hours``; the Intro & Credits follow-ups for its files are queued from there.

    A tick while the schedule's last scan hasn't started yet queues nothing: that scan lists up to when it starts, so it
    already covers this tick's window (widened to it when this tick looks further back).

    ``follow_up_kinds`` limits the Intro & Credits / loudness jobs queued for its files (None = both, as for webhooks).
    ``make_previews=False`` makes it a list-only scan: it queues those follow-ups and generates no previews.

    Returns the new Job's UUID, or the waiting one's.

    One lock covers the lookup through the start, so two ticks can't both queue a scan.
    """
    with _recently_added_creation_lock:
        job_manager = get_job_manager()
        resolved_priority = parse_priority(priority) if priority is not None else incoming_job_priority()
        waiting = _waiting_recently_added_job(
            job_manager,
            schedule_id,
            server_id=server_id,
            library_ids=library_ids,
            priority=resolved_priority,
            follow_up_kinds=follow_up_kinds,
            make_previews=make_previews,
        )
        if waiting is not None:
            _widen_recently_added_window(job_manager, waiting, lookback_hours)
            logger.info(
                "Schedule {}: its Recently Added scan {} hasn't started yet and covers this tick; not queueing another",
                schedule_id,
                waiting.id[:8],
            )
            return waiting.id
        # An explicit High/Low pin on the schedule wins; an unset one falls back
        # to the global "Incoming job priority" setting (issue #285) so Recently
        # Added sweeps overtake full scans by default, same as webhooks. Either
        # way the value reaches the gate, which admits at job.priority.
        scan_config: dict[str, object] = {
            "source": RECENTLY_ADDED_JOB_SOURCE,
            "parent_schedule_id": schedule_id,
            # The publish pin as well as the servers scanned: a scan pinned to one Plex server must not fan out to
            # every server owning the file (issue #259).
            "server_id": server_id,
            "library_ids": library_ids,
            "lookback_hours": lookback_hours,
        }
        if follow_up_kinds is not None:
            scan_config["follow_up_kinds"] = list(follow_up_kinds)
        if not make_previews:
            scan_config["make_previews"] = False
        job = job_manager.create_job(
            library_name=library_name,
            config=scan_config,
            server_id=server_id,
            parent_schedule_id=schedule_id,
            priority=resolved_priority,
        )
        # Left Pending, a scan that couldn't start would "cover" every later tick.
        with failed_unless_started(job.id):
            start_job_async(job.id, dict(job.config))
        return job.id


def _waiting_recently_added_job(
    job_manager: JobManager,
    schedule_id: str,
    *,
    server_id: str | None = None,
    library_ids: list[str] | None = None,
    priority: int | None = None,
    follow_up_kinds: list[str] | None = None,
    make_previews: bool = True,
) -> Job | None:
    """The schedule's Recently Added scan that is queued and hasn't started (a revived one that had started isn't)."""
    for job in job_manager.get_pending_jobs():
        cfg = job.config or {}
        if (
            not job.started_at
            and job.kind == JOB_KIND_PREVIEWS
            and not cfg.get("parked_checkpoint")
            and cfg.get("source") == RECENTLY_ADDED_JOB_SOURCE
            and cfg.get("parent_schedule_id") == schedule_id
            and (priority is None or job.priority == priority)
            and cfg.get("follow_up_kinds") == (list(follow_up_kinds) if follow_up_kinds is not None else None)
            and cfg.get("make_previews", True) == make_previews
            and (cfg.get("server_id") or None) == (server_id or None)
            and sorted(str(value) for value in (cfg.get("library_ids") or []))
            == sorted(str(value) for value in (library_ids or []))
        ):
            return job
    return None


def _widen_recently_added_window(job_manager: JobManager, job: Job, lookback_hours: float) -> None:
    """Make a waiting scan's window start no later than ``lookback_hours`` before now (``recently_added_since``)."""
    since = recently_added_since(job, (job.config or {}).get("lookback_hours"))
    wanted = datetime.now(UTC) - timedelta(hours=float(lookback_hours))
    if since is None or wanted >= since:
        return
    created = since + timedelta(hours=float(job.config["lookback_hours"]))
    job_manager.merge_job_config(job.id, {"lookback_hours": (created - wanted).total_seconds() / 3600})
