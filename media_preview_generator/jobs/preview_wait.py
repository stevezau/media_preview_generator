"""What a preview job does before it runs: a retry's backoff, and what its retry chain shows while it waits."""

import math
import time
from collections.abc import Callable
from datetime import UTC, datetime, timedelta

from loguru import logger

from ..utils import parse_utc
from ..web.job_gate import format_wait_message
from ..web.job_models import Job
from ..web.jobs import JobManager
from .job_messages import format_retry_wait_server_label, retry_wait_reasons
from .lifecycle import DUE_SAVE_STEP, is_force_fire_now_set


def _preview_retry_deadline(config: dict, now: datetime) -> datetime:
    """Return the saved retry deadline so a restart does not renew the backoff.

    Args:
        config: Persisted retry configuration, including its scheduled time.
        now: Current UTC time, used for legacy retries without a valid deadline.

    Returns:
        The retry deadline as an aware UTC datetime.
    """
    due = parse_utc(config.get("scheduled_at"))
    if due is not None:
        return due
    return now + timedelta(seconds=max(1, int(config.get("retry_delay", 30))))


# Not ``lifecycle.wait_for_retry_time``: this one logs why it waits and gives a retry without a due time its full delay;
# that one follows a due time that joining files move, and words its countdown per kind of wait.
def wait_before_retry(job_manager: JobManager, job_id: str, retry_job: Job, retry_head_id: str | None) -> bool:
    """Count down a retry job's backoff. It holds no start-up slot meanwhile.

    The countdown stands still while processing is paused, and "Retry now" ends it.

    Args:
        job_manager: The job manager.
        job_id: The retry job.
        retry_job: Its row, as read before the wait.
        retry_head_id: The chain's head, which has to follow a moved due time.

    Returns:
        True when the job was cancelled during the wait.
    """
    from ..web.settings_manager import get_settings_manager

    retry_now = datetime.now(UTC)
    retry_due = _preview_retry_deadline(retry_job.config, retry_now)
    delay_sec = max(0, math.ceil((retry_due - retry_now).total_seconds()))
    if delay_sec:
        from ..web.job_gate import get_job_gate

        get_job_gate().defer_preflight(job_id)
    _show_retry_wait_start(job_manager, job_id, retry_job, retry_due, delay_sec)

    cancelled = False
    elapsed = 0
    was_paused = False
    saved_due = retry_due
    while elapsed < delay_sec:
        if job_manager.is_cancellation_requested(job_id):
            cancelled = True
            break
        # "Retry now" signal: the api_jobs.retry_now endpoint
        # sets force_fire_now on this Job's config when the
        # operator clicks the modal button. Break out of the
        # backoff loop immediately so the gate-acquire + run
        # happens without waiting out the remaining countdown.
        if is_force_fire_now_set(job_manager, job_id):
            job_manager.add_log(
                job_id,
                "INFO - Retry started now, as you asked",
            )
            break
        if get_settings_manager().processing_paused:
            was_paused = True
            paused_from = datetime.now(UTC)
            time.sleep(0.5)
            retry_due += datetime.now(UTC) - paused_from
            if retry_due - saved_due >= DUE_SAVE_STEP:
                saved_due = retry_due
                job_manager.merge_job_config(job_id, {"scheduled_at": retry_due.isoformat()})
            continue
        if was_paused:
            # The countdown stood still, so the due time moved: show it, and keep it over a restart.
            was_paused = False
            saved_due = retry_due
            retry_eta = retry_due.isoformat()
            job_manager.merge_job_config(job_id, {"scheduled_at": retry_eta})
            job_manager.update_progress(job_id, retry_eta=retry_eta)
            if retry_head_id:
                job_manager.update_progress(retry_head_id, retry_eta=retry_eta)
        sleep_chunk = min(2, delay_sec - elapsed)
        time.sleep(sleep_chunk)
        elapsed += sleep_chunk
        remaining = max(0, int(delay_sec - elapsed))
        job_manager.update_progress(
            job_id,
            percent=0,
            processed_items=0,
            total_items=0,
            current_item=f"Retry starting in {remaining}s...",
        )
    # Wait done — clear the countdown so the UI flips back
    # to a normal progress card the moment work begins.
    job_manager.update_progress(
        job_id,
        current_item="",
        retry_eta=None,
        retry_wait_total=None,
    )
    return cancelled


def _show_retry_wait_start(
    job_manager: JobManager, job_id: str, retry_job: Job, retry_due: datetime, delay_sec: int
) -> None:
    """Say in the job's log why it waits, and start the countdown on its card."""
    retry_eta = retry_due.isoformat()
    # Seal legacy deadlines too: restarting during their first wait must not reset it.
    job_manager.merge_job_config(job_id, {"scheduled_at": retry_eta})
    parent_job_id = (retry_job.config or {}).get("parent_job_id")
    parent_job = job_manager.get_job(parent_job_id) if parent_job_id else None
    server_label = format_retry_wait_server_label(parent_job, retry_job)
    if parent_job is not None and server_label == "the media server":
        logger.debug(
            "retry-wait label fell through to generic: parent {} publishers had no pending counts",
            parent_job_id,
        )
    why = retry_wait_reasons(retry_job.config)
    job_manager.add_log(
        job_id,
        f"INFO - Waiting {delay_sec}s before retry ({server_label} needs another attempt"
        + (f"; {why})" if why else ")"),
    )
    job_manager.update_progress(
        job_id,
        percent=0,
        processed_items=0,
        total_items=0,
        current_item=f"Retry starting in {delay_sec}s...",
        retry_eta=retry_eta,
        retry_wait_total=delay_sec,
    )


def slot_wait_reporter(job_manager: JobManager, job: Job, retry_head_id: str | None) -> Callable[[int], None]:
    """The start-up gate's ``on_wait`` for a preview job.

    Args:
        job_manager: The job manager.
        job: The job waiting.
        retry_head_id: The head of the job's retry chain, or None.

    Returns:
        Shows the wait on the job, and on a retry chain's head.
    """
    head_shows: int | None = None

    def on_wait(active: int) -> None:
        nonlocal head_shows
        # Fires on every 1s poll tick while waiting.
        # Safe to take job_manager._lock here — the gate
        # releases its Condition during wait(), and no
        # job_manager codepath acquires the gate's lock.
        job_manager.update_progress(job.id, current_item=format_wait_message(active))
        # A restart ages a job waiting here by the downtime only (JobManager.requeue_interrupted_jobs).
        job_manager.note_slot_wait(job.id)
        # Each chain state is saved and announced, so only a changed count is worth one.
        if retry_head_id and head_shows != active:
            head_shows = active
            try:
                job_manager.upsert_retry_chain_job(
                    attempt=int(job.config.get("retry_attempt") or 0),
                    max_attempts=int(job.config.get("max_retries") or 0),
                    next_run_at=None,
                    wait_seconds=None,
                    outcome="queued_for_slot",
                    originating_job_id=retry_head_id,
                    wait_active=active,
                )
            except Exception as exc:
                # As the other chain states: the retry still runs, its row just doesn't show this.
                logger.warning(
                    "upsert_retry_chain_job(queued_for_slot) failed for parent {}: {}: {}",
                    retry_head_id,
                    type(exc).__name__,
                    exc,
                )

    return on_wait


def mark_retry_chain_running(job_manager: JobManager, job_id: str) -> None:
    """Show a retry chain's head as running again. The retry job itself is hidden; the head is what the user sees.

    Args:
        job_manager: The job manager.
        job_id: The job that just started. Anything but a retry job is left alone.
    """
    job = job_manager.get_job(job_id)
    parent_id = (job.config or {}).get("parent_job_id") if job and job.config.get("is_retry") else None
    if job is None or not parent_id:
        return
    try:
        parent = job_manager.get_job(parent_id)
        job_manager.upsert_retry_chain_job(
            basename=(parent.library_name or "") if parent else "",
            attempt=int(job.config.get("retry_attempt", 0)),
            max_attempts=int(job.config.get("max_retries", 0)),
            next_run_at=None,
            wait_seconds=None,
            outcome="running",
            originating_job_id=parent_id,
            source=(parent.config or {}).get("source") if parent else None,
        )
    except Exception as exc:
        # WARNING (not DEBUG): operator-visible. A
        # regression here silently leaves the parent's
        # chip stuck on the previous attempt's state.
        logger.warning(
            "upsert_retry_chain_job(running) failed for parent {}: {}: {}",
            parent_id,
            type(exc).__name__,
            exc,
        )
