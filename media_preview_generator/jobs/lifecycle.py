"""What the preview, Intro & Credits and audio job runners do the same way around their own work: the job's log,
waiting to start (due time, pause, worker capacity, start-up slot), freezing, worker cards and restarting."""

import threading
import time
from collections.abc import Callable
from datetime import datetime, timedelta
from enum import Enum, auto
from typing import Any

from loguru import logger

from ..utils import JOB_LOG_SKIP, log_swallowed, parse_utc, redact_secrets
from ..utils import utcnow as _utcnow
from ..web.job_gate import get_job_gate, release_slot
from ..web.job_logs import JobLogSink
from ..web.job_models import (
    PAUSED_BY_SCHEDULE,
    RETRY_HELD_UNTIL,
    RETRY_WAIT_LEFT,
    TERMINAL_STATUSES,
    Job,
    JobStatus,
    WorkerStatus,
    due_time,
)
from ..web.jobs import JobManager, get_job_manager
from ..web.settings_manager import get_settings_manager
from .file_results import set_file_result_callback
from .group_runtime import admission_options, runtime_capacity, wait_for_capacity
from .job_messages import format_eta
from .job_tracker import JobTracker
from .worker import is_job_thread_for

# How often a waiting job looks again.
POLL_S = 1.0

# A follow-up's config key once its runner has read its files: nothing joins it after that.
FILES_SEALED = "files_sealed"
# A webhook's job's config key: files that later webhooks report join it until it seals its files. Those are the files
# of the same sender and pin, and episodes of a season it already covers (with the same pin).
WEBHOOK_FILES = "webhook_files"


def server_pin(config: object) -> str | None:
    """The one server a job publishes to (its config's ``server_id``), or None for every server with markers on.

    Args:
        config: The job's config.

    Returns:
        The pinned server's id; None when the job isn't pinned.
    """
    pin = config.get("server_id") if isinstance(config, dict) else None
    return pin if isinstance(pin, str) and pin else None


def has_ended(job: Job) -> bool:
    """Whether a job is over, so a thread about to run it must not.

    Args:
        job: The job manager's job object.

    Returns:
        True for a completed, failed or cancelled job (one cancelled while it was parking among them: the gate would
        never admit it, and its thread would wait for good).
    """
    return job.status in TERMINAL_STATUSES


def add_job_log(jm: JobManager, job_id: str, level: str) -> int:
    """Send this job's threads' log lines to the job's own log.

    Args:
        jm: The job manager.
        job_id: The job.
        level: The lowest level to keep.

    Returns:
        The handler to remove.
    """
    sink = JobLogSink(jm, job_id)
    try:
        return logger.add(
            sink,
            level=level.upper(),
            format="{message}",
            filter=lambda record: (
                not record["extra"].get(JOB_LOG_SKIP) and is_job_thread_for(record["thread"].id, job_id)
            ),
        )
    except Exception:
        sink.stop()  # loguru stops only a sink it took
        raise


def remove_job_log(handler_id: int, on_failure: Callable[[], None]) -> None:
    """Drop a job's log handler once its queued lines are written.

    Args:
        handler_id: What ``add_job_log`` returned.
        on_failure: Called when the handler is already gone.
    """
    try:
        logger.complete()
        logger.remove(handler_id)
    except (ValueError, TypeError):
        on_failure()


# What a retry fails with when nothing says which files it is for: running it would mean running every file.
RETRY_WITHOUT_FILES = "This retry was saved without its files, so it wasn't run. Start the job again to do them."


def start_created_job(jm: JobManager, job_id: str, start: Callable[[str], None]) -> bool:
    """Start a job just created for another job's files; one that can't be started is failed, not left pending with
    nothing to run it.

    Args:
        jm: The job manager.
        job_id: The created job.
        start: Starts it (``start_intro_credits_job_async``, or another kind's).

    Returns:
        Whether it started.
    """
    try:
        start(job_id)
    except Exception as exc:
        logger.exception("Couldn't start job {}", job_id)
        jm.complete_job(job_id, error=f"Couldn't start this job: {type(exc).__name__}: {exc}")
        return False
    return True


class RetryStart(Enum):
    """What ``start_one_retry`` came to."""

    ALREADY_QUEUED = auto()
    STARTED = auto()
    NOT_STARTED = auto()


def start_one_retry(
    jm: JobManager, head_id: str, attempt: int, *, create: Callable[[], Job], start: Callable[[str], None]
) -> tuple[Job, RetryStart]:
    """Create and start the one retry job of a chain head's attempt. The caller marks the chain.

    Args:
        jm: The job manager.
        head_id: The job the retry chain belongs to.
        attempt: Which retry this is.
        create: Creates the job without starting it; runs inside the attempt's slot.
        start: Starts it (``start_created_job``).

    Returns:
        The live retry and ``ALREADY_QUEUED``, or the new job and whether it started.
    """
    # One live retry per parent and attempt: a second one would run the same files twice.
    with jm.retry_slot(head_id, attempt) as existing:
        if existing is not None:
            return existing, RetryStart.ALREADY_QUEUED
        retry = create()
    # Started outside the slot: starting takes the job gate's lock, and the gate calls back into the manager.
    started = start_created_job(jm, retry.id, start)
    return retry, RetryStart.STARTED if started else RetryStart.NOT_STARTED


def job_or_chain_cancelled(jm: JobManager, job_id: str, head_id: str | None) -> bool:
    """Whether a job has to stop: it was cancelled, or the job it retries (``head_id``) was cancelled or deleted."""
    if jm.is_cancellation_requested(job_id):
        return True
    if not head_id:
        return False
    head = jm.get_job(head_id)
    return head is None or head.status is JobStatus.CANCELLED or jm.is_cancellation_requested(head_id)


def another_retry_is_live(jm: JobManager, head_id: str, job_id: str) -> bool:
    """Whether the chain has a retry left to run after its retry ``job_id``.

    An earlier attempt that still shows Running doesn't count: it queued this one and is only finishing.
    """

    def attempt(retry: Job | None) -> int:
        return int((retry.config or {}).get("retry_attempt") or 0) if retry else 0

    own_attempt = attempt(jm.get_job(job_id))
    return any(
        other.id != job_id
        and (other.config or {}).get("parent_job_id") == head_id
        and other.status in (JobStatus.PENDING, JobStatus.RUNNING)
        and attempt(other) >= own_attempt
        for other in jm.get_all_jobs()
    )


def attempt_of(cfg: dict) -> dict[str, int]:
    """Which retry a job is and how many there can be, as :func:`set_chain_state` takes them."""
    return {"attempt": int(cfg.get("retry_attempt") or 0), "max_attempts": int(cfg.get("max_retries") or 0)}


def set_chain_state(
    jm: JobManager, head_id: str, outcome: str, *, attempt: int, max_attempts: int, **details: Any
) -> None:
    """Show what a job's retries are doing on its own row, the only one the user sees. Never raises: the retry runs
    either way, the row just doesn't show it.

    Args:
        jm: The job manager.
        head_id: The job the retries belong to.
        outcome: ``scheduled``, ``queued_for_slot``, ``running``, ``completed`` or ``exhausted``.
        attempt: The retry this state is about.
        max_attempts: The retry count in force.
        details: What only some states take (``JobManager.upsert_retry_chain_job``).
    """
    try:
        jm.upsert_retry_chain_job(
            originating_job_id=head_id, outcome=outcome, attempt=attempt, max_attempts=max_attempts, **details
        )
    except Exception as exc:
        log_swallowed(
            "WARNING",
            "Couldn't update the retry status ({}) of job {}: {}",
            outcome,
            head_id,
            redact_secrets(f"{type(exc).__name__}: {exc}"),
            exc=exc,
        )


def retry_chain_is_over(jm: JobManager, head_id: str, job_id: str) -> bool:
    """Whether a retry that has just completed was the last of its chain, so the head gets its final status.

    It isn't when a stop left the retry running for the next start (``JobManager.complete_job``), or when another
    retry is on its way.
    """
    retry = jm.get_job(job_id)
    left_running = retry is not None and retry.status is JobStatus.RUNNING
    return not left_running and not another_retry_is_live(jm, head_id, job_id)


def restart_if_resume_was_missed(job_id: str, start: Callable[[str, dict], None]) -> None:
    """Start a job that stopped for Pause all, when processing was resumed before its thread had ended.

    That resume found the job still in flight and skipped it, and nothing else would start it.

    Args:
        job_id: A job whose thread has just given up its in-flight claim.
        start: The start function of the job's runner.
    """
    jm = get_job_manager()
    job = jm.get_job(job_id)
    if job is None or job.status != JobStatus.PENDING or jm.is_pause_requested(job_id):
        return
    if not get_settings_manager().processing_paused:
        start(job_id, dict(job.config or {}))


def is_force_fire_now_set(job_manager: JobManager, job_id: str) -> bool:
    """Return True iff the Job's config carries ``force_fire_now: True``.

    Extracted from the retry backoff-wait loop so the writer
    (``api_jobs.retry_now``) and the reader (the wait loop's polling
    branch) are coupled to a single helper. Otherwise a typo on either
    side (``force_fire`` vs ``force_fire_now``) would silently disable
    the "Retry now" button without breaking any single-sided test.

    Returns False when the Job is missing (race with deletion); the
    caller treats that as "don't force-fire" and waits out the
    countdown normally.
    """
    job = job_manager.get_job(job_id)
    if job is None:
        return False
    return bool((job.config or {}).get("force_fire_now"))


class SlotWait(Enum):
    """How the wait for a start-up slot ended."""

    TAKEN = auto()
    CANCELLED_BEFORE_CAPACITY = auto()
    CANCELLED_AT_GATE = auto()


def take_start_slot(
    jm: JobManager,
    job_id: str,
    kind: str,
    slot: dict,
    *,
    priority: Callable[[], int],
    cancel_check: Callable[[], bool],
    held_by_pause: Callable[[], bool],
    on_wait: Callable[[int], None],
    before_gate: Callable[[], None] | None = None,
) -> SlotWait:
    """Wait for an open worker of the job's kind, then for a start-up slot.

    A slot given while the workers closed or a pause began meanwhile goes back, and the wait starts again.

    Args:
        jm: The job manager.
        job_id: The job waiting.
        kind: Its job kind.
        slot: The runner's ``{"held": bool}`` record; held when the result is ``TAKEN``.
        priority: The job's current priority.
        cancel_check: True once the job is cancelled.
        held_by_pause: True while the job or all processing is paused.
        on_wait: Called with the busy slot count while waiting at the gate.
        before_gate: Called each time there is worker capacity, before waiting at the gate.

    Returns:
        ``TAKEN``, or where the job was cancelled.
    """
    while True:
        if not wait_for_capacity(jm, job_id, kind, cancel_check, held_by_pause):
            return SlotWait.CANCELLED_BEFORE_CAPACITY
        jm.note_slot_wait(job_id)
        if before_gate:
            before_gate()
        if not get_job_gate().acquire(
            priority=priority(),
            cancel_check=cancel_check,
            on_wait=on_wait,
            **admission_options(jm, job_id, kind),
        ):
            return SlotWait.CANCELLED_AT_GATE
        slot["held"] = True
        if runtime_capacity(kind)["open"] and not held_by_pause():
            return SlotWait.TAKEN
        release_slot(slot, get_job_gate())


def give_back_slot_and_flags(jm: JobManager, job_id: str, slot: dict) -> None:
    """Give back a pass's start-up slot (a job that ended before submitting its files still holds one), then drop the
    job's file-result callback, pause and cancel flags and worker pool.

    Args:
        jm: The job manager.
        job_id: The job whose pass ended.
        slot: The runner's ``{"held": bool}`` record.
    """
    release_slot(slot, get_job_gate())
    set_file_result_callback(None, job_id=job_id)
    jm.clear_pause_flag(job_id)
    jm.clear_cancellation_flag(job_id)
    jm.clear_active_worker_pool(job_id)


def countdown_end(cfg: dict, now: datetime) -> datetime | None:
    """When a waiting job may start: its due time, or once what a pause left of its countdown has passed from ``now``.
    None when it has no due time that can be read."""
    due, left = due_time(cfg), cfg.get(RETRY_WAIT_LEFT)
    if due is None or not isinstance(left, int | float):
        return due
    return max(due, now + timedelta(seconds=left))


def seal_if_due(jm: JobManager, job_id: str, lock: threading.Lock) -> bool:
    """Seal a webhook job's files, so nothing more joins it, unless its start time is still to come.

    A file that joins while the job waits for its turn moves the start (``markers.triggers``), so the start time is
    read and the files sealed under the lock the joins take.

    Args:
        jm: The job manager.
        job_id: The job about to start.
        lock: The lock joins of this job's kind hold.

    Returns:
        False when the job has to wait again.
    """
    with lock:
        job = jm.get_job(job_id)
        due = due_time(job.config if job is not None else {})
        if due is not None and _utcnow() < due:
            return False
        jm.merge_job_config(job_id, {FILES_SEALED: True})
        return True


def wait_for_retry_time(
    job_id: str,
    cfg: dict,
    cancel_check: Callable[[], bool],
    *,
    mirror: Callable[..., None] | None = None,
) -> bool:
    """Hold a retry, a verify or a webhook's job until it is due. Runs before the gate, so waiting costs no slot.

    The due time is read from the job on every poll: a file that joins the job moves it (``markers.triggers``). The
    countdown stands still while everything is paused (Pause all, quiet hours), over any restart.

    Args:
        job_id: The job that waits.
        cfg: The job's config; ``retry_not_before`` says when it is due.
        cancel_check: Returns True once the wait should stop.
        mirror: Called with every progress write of the waiting job, to show the countdown elsewhere (a retry
            chain's head). It decides which of the keys it keeps.

    Returns:
        False if the job was cancelled while waiting.
    """
    jm = get_job_manager()

    def live_config() -> dict:
        job = jm.get_job(job_id)
        return (job.config or {}) if job is not None else cfg

    config = live_config()
    end = countdown_end(config, _utcnow())
    if end is None or _utcnow() >= end:
        if RETRY_WAIT_LEFT in config:
            jm.merge_job_config(job_id, {}, remove=(RETRY_WAIT_LEFT,))
        return True
    due, listed, stopped = end, parse_utc(config.get("retry_not_before")), RETRY_WAIT_LEFT in config

    def follow_a_move() -> bool:
        nonlocal listed, due
        moved = parse_utc(live_config().get("retry_not_before"))
        if moved is None or moved == listed:
            return False
        listed, due = moved, max(due, moved)
        return True

    def save_what_is_left() -> None:
        jm.merge_job_config(job_id, {RETRY_WAIT_LEFT: (due - _utcnow()).total_seconds()})

    get_job_gate().defer_preflight(job_id)

    def update_wait(**kwargs: Any) -> None:
        jm.update_progress(job_id, **kwargs)
        if mirror:
            mirror(**kwargs)

    def show_countdown() -> None:
        remaining = int((due - _utcnow()).total_seconds())
        if cfg.get("verify"):
            waiting_for = (
                f"Check starting in {remaining}s. Servers often rescan a replaced file after its markers are sent."
            )
        elif not cfg.get("retry_attempt"):
            waiting_for = f"Starting in {remaining}s to give the servers time to add these files"
        else:
            waiting_for = f"Retry starting in {remaining}s. Waiting for these files to appear on disk or on a server."
        update_wait(
            percent=0,
            processed_items=0,
            total_items=0,
            current_item=waiting_for,
            retry_eta=due.isoformat(),
            retry_wait_total=int(cfg.get("retry_delay") or remaining),
        )

    show_countdown()
    while _utcnow() < due:
        if cancel_check():
            return False
        # The chain head's "Retry now" (POST /api/jobs/<head>/retry-now) flags this retry, as for preview retries.
        if is_force_fire_now_set(jm, job_id):
            jm.add_log(job_id, "INFO - Retry started now, as you asked")
            jm.merge_job_config(job_id, {}, remove=(RETRY_WAIT_LEFT,))
            break
        slept_from = _utcnow()
        paused = get_settings_manager().processing_paused
        if paused and not stopped:
            save_what_is_left()
        elif stopped and not paused:
            jm.merge_job_config(job_id, {RETRY_HELD_UNTIL: due.isoformat()}, remove=(RETRY_WAIT_LEFT,))
            update_wait(retry_eta=due.isoformat())
        stopped = paused
        time.sleep(POLL_S)
        if stopped:
            due += _utcnow() - slept_from
        if follow_a_move():
            if stopped:
                save_what_is_left()
            show_countdown()
    update_wait(retry_eta=None)
    return True


def hold_pause_from_before_restart(job_id: str, cancel_check: Callable[[], bool]) -> bool:
    """Keep a job paused before a restart paused, holding no slot, until it is resumed.

    The pending job keeps its existing pause owners. A schedule's next start
    clears its own stop-time hold; any independent manual hold remains.

    Returns:
        False if the job was cancelled while paused.
    """
    jm = get_job_manager()
    job = jm.get_job(job_id)
    jm.request_pause(job_id, by_schedule=bool(job and (job.config or {}).get(PAUSED_BY_SCHEDULE)))
    jm.add_log(job_id, "INFO - Still paused from before the restart; resume the job to continue")
    jm.update_progress(job_id, current_item="Paused. Resume this job to continue.")
    while jm.is_pause_requested(job_id):
        if cancel_check():
            return False
        time.sleep(POLL_S)
    return not cancel_check()


def wait_for_tracker(
    tracker: JobTracker,
    *,
    cancel_check: Callable[[], bool],
    park_check: Callable[[], None] | None = None,
) -> None:
    """Wait for the tracker, giving the job a chance to park on each tick."""
    while not tracker.wait(timeout=POLL_S):
        if cancel_check():
            continue
        if park_check is not None:
            park_check()


def job_freeze_check(jm: JobManager, job_id: str) -> Callable[[], bool]:
    """The job's ``PipelineContext.freeze_check``: True while its running files' ffmpeg must stop where it is, as
    previews' does -- all processing paused (Pause all, quiet hours) or this job paused by its schedule's stop time
    (``PAUSED_BY_SCHEDULE``). A pause of this job by hand is not one: it lets the running file finish and only stops new
    files being picked.
    """

    def frozen() -> bool:
        if get_settings_manager().processing_paused:
            return True
        if not jm.is_pause_requested(job_id):
            return False
        job = jm.get_job(job_id)
        return bool(job is not None and (job.config or {}).get(PAUSED_BY_SCHEDULE))

    return frozen


def worker_cards(jm: JobManager) -> Callable[[list], None]:
    """The dispatcher's ``worker_callback`` for a kind's runner: keeps the dashboard's worker cards current."""

    def update(workers_list: list[dict]) -> None:
        keys = set()
        for w in workers_list:
            key = f"{w['worker_type']}_{w['worker_id']}"
            keys.add(key)
            remaining = w.get("remaining_time")
            jm.update_worker_status(
                key,
                WorkerStatus(
                    worker_id=w["worker_id"],
                    slot_number=w.get("slot_number", 0),
                    worker_type=w["worker_type"],
                    worker_name=w["worker_name"],
                    group_id=w.get("group_id"),
                    member_id=w.get("member_id"),
                    group_name=w.get("group_name"),
                    group_resource=w.get("group_resource"),
                    device=w.get("device"),
                    retiring=bool(w.get("retiring", False)),
                    status=w["status"],
                    job_id=w.get("job_id"),
                    current_file=w.get("current_file", ""),
                    current_title=w.get("current_title", ""),
                    progress_percent=w.get("progress_percent", 0),
                    speed=w.get("speed", "0.0x"),
                    eta=format_eta(float(remaining)) if isinstance(remaining, int | float) and remaining > 0 else "",
                    ffmpeg_started=bool(w.get("ffmpeg_started", False)),
                    current_phase=w.get("current_phase", "") or "",
                    chapter_progress=w.get("chapter_progress"),
                    fallback_active=bool(w.get("fallback_active", False)),
                    fallback_reason=w.get("fallback_reason"),
                    fallback_title=w.get("fallback_title", "") or "",
                    node=w.get("node"),
                    node_state=w.get("node_state"),
                    fallback_until=w.get("fallback_until"),
                ),
            )
        jm.prune_worker_statuses(keys)
        jm.emit_worker_statuses()

    return update
