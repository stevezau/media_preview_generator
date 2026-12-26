"""The preview job runner: one job on its own thread, from its start to its end."""

from collections.abc import Callable
from contextlib import ExitStack
from enum import Enum, auto
from functools import partial
from typing import cast

from loguru import logger

from ..job_kinds import JOB_KIND_PREVIEWS
from ..web.job_gate import release_slot
from ..web.job_models import RUNNER_STATE_CONFIG_KEYS, TERMINAL_STATUSES, Job, JobStatus
from ..web.jobs import JobManager, get_job_manager
from .admission import start_job_thread
from .job_messages import derived_file_name_fields
from .lifecycle import (
    RETRY_WITHOUT_FILES,
    SlotWait,
    add_job_log,
    remove_job_log,
    restart_if_resume_was_missed,
    take_start_slot,
)
from .parking import JobParked
from .preview_config import fail_invalid_config
from .preview_outcome import finish_preview_run
from .preview_retry import settle_ended_retry_chain
from .preview_run import load_job_config, process_files, use_working_folder
from .preview_wait import slot_wait_reporter, wait_before_retry


class _RunEnd(Enum):
    """How one pass of the runner ended."""

    DONE = auto()
    PARKED = auto()
    STOPPED_FOR_PAUSE = auto()


def start_preview_job_async(job_id: str, config_overrides: dict | None = None) -> None:
    """Start a preview job on a background thread. A job that is already in flight is left alone.

    A webhook's job whose files are still being collected is left to its batch timer.

    Args:
        job_id: The job to start.
        config_overrides: Keys merged into the job's config before it runs.
    """
    if config_overrides:
        config_overrides = {
            key: value for key, value in config_overrides.items() if key not in RUNNER_STATE_CONFIG_KEYS
        }
    queued = get_job_manager().get_job(job_id)
    if queued is None:
        return
    # A retry head summarizes its children; its original scope must never run again.
    # Check identity, not last_outcome, which changes while a child finishes.
    if (queued.config or {}).get("is_retry_chain"):
        return
    from ..web.webhook_batching import ensure_pending_webhook

    if ensure_pending_webhook(job_id):
        return
    if (config_overrides or {}).get("webhook_debounce_pending") is True:
        # A timer can close the batch while restart/resume holds an earlier snapshot.
        # Use the final paths; never reinstall that snapshot's obsolete deadline.
        current = get_job_manager().get_job(job_id)
        if current is None or current.status != JobStatus.PENDING:
            return
        config_overrides = dict(current.config)

    start_job_thread(
        get_job_manager(),
        job_id,
        partial(_run_until_settled, job_id, config_overrides),
        name=f"run_job_previews_{job_id}",
        last_seen=queued,
    )


def _run_until_settled(job_id: str, config_overrides: dict | None) -> Callable[[], None] | None:
    """The job thread: run the job, again each time it comes back from being parked.

    Returns:
        What to do once the in-flight claim is given up, or None.
    """
    while (end := _run_once(job_id, config_overrides)) is _RunEnd.PARKED:
        current = get_job_manager().get_job(job_id)
        if current is None or current.status != JobStatus.PENDING:
            break
        config_overrides = {
            key: value for key, value in (current.config or {}).items() if key not in RUNNER_STATE_CONFIG_KEYS
        }
    if end is _RunEnd.STOPPED_FOR_PAUSE:
        return partial(restart_if_resume_was_missed, job_id, start_preview_job_async)
    return None


def _run_once(job_id: str, config_overrides: dict | None) -> _RunEnd:
    """One pass over the job: wait, take a start-up slot, run, record the outcome. Every failure ends the job."""
    log_handler_id = None
    job_manager = None
    # ``slot["held"]`` tracks whether this thread holds a JobGate start-up slot. It is given back once the
    # files are submitted (the run's dispatch start) or, failing that, by the outer finally. Release-without-hold
    # would let an extra job through the gate — the early-exception branches all run BEFORE the gate is
    # acquired, so ``held`` stays False for those paths.
    slot = {"held": False}
    try:
        from ..web.settings_manager import get_settings_manager
        from .worker import register_job_thread

        # Register THIS job's main thread under THIS job's id so the
        # per-job log handler captures only this job's messages, not a
        # concurrently-running sibling job's.
        register_job_thread(job_id)

        job_manager = get_job_manager()
        job = job_manager.get_job(job_id)
        if not job or (job.config or {}).get("is_retry_chain"):
            return _RunEnd.DONE
        parked_reference = (job.config or {}).get("parked_checkpoint")

        if get_settings_manager().processing_paused:
            merged = {**(job.config or {}), **(config_overrides or {})}
            updates = {**(config_overrides or {}), **derived_file_name_fields(merged)}
            # Only these keys: a read-then-replace could put back a key another thread changed meanwhile.
            job_manager.merge_job_config(job_id, updates)
            job_manager.stop_countdown(job_id)
            logger.info("Job {} not started: processing is paused; job remains pending", job_id)
            return _RunEnd.STOPPED_FOR_PAUSE

        sm = get_settings_manager()
        log_handler_id = add_job_log(job_manager, job_id, sm.get("log_level", "INFO"))
        job = _prepare_job(job_manager, job_id, config_overrides, parked_reference)
        _wait_and_run(job_manager, job_id, job, config_overrides, parked_reference, slot)
    except JobParked:
        return _RunEnd.PARKED
    except Exception as e:
        logger.exception(
            "Job {} failed with an unexpected error. "
            "The job is marked failed on the Dashboard; you can re-run it from there once the cause "
            "is fixed. The app log has the traceback; if the cause isn't obvious, please open "
            "a GitHub issue with these lines.",
            job_id,
        )
        if job_manager is None:
            job_manager = get_job_manager()
        job_manager.add_log(job_id, f"ERROR - Job failed: {e}")
        job_manager.complete_job(job_id, error=str(e))
    finally:
        _end_job_thread(job_manager, job_id, slot, log_handler_id)
    return _RunEnd.DONE


def _prepare_job(
    job_manager: JobManager, job_id: str, config_overrides: dict | None, parked_reference: str | None
) -> Job:
    """Store what this start adds to the job's config and show it as starting.

    Returns:
        The job's row, read again.
    """
    job = job_manager.get_job(job_id)
    if job and config_overrides:
        # Only the override keys: a read-then-replace could put back a key another thread changed meanwhile.
        job_manager.merge_job_config(job_id, config_overrides)

    # Ensure webhook_basenames is populated for UI file display.
    # Some code paths (resume from pause, requeue after restart)
    # pass config_overrides without basenames, so derive them from
    # webhook_paths when missing.
    job = job_manager.get_job(job_id)
    if job and (derived := derived_file_name_fields(job.config or {})):
        job_manager.merge_job_config(job_id, derived)

    # The job stays PENDING until it holds a start-up slot, so a burst of queued jobs doesn't all read as
    # running. The dashboard shows current_item whatever the status.
    if not parked_reference:
        job_manager.update_progress(
            job_id,
            percent=0,
            processed_items=0,
            total_items=0,
            current_item="Starting...",
        )
    # Deleted meanwhile, this is None and the slot wait's first use of it ends the pass.
    return cast(Job, job)


def _wait_and_run(
    job_manager: JobManager,
    job_id: str,
    job: Job,
    config_overrides: dict | None,
    parked_reference: str | None,
    slot: dict,
) -> None:
    """Sit out a retry's backoff, then run the job under its own failure scope and clean up after it."""
    from ..processing.failures import clear_failures, failure_scope

    row = job_manager.get_job(job_id)
    is_retry = row is not None and row.config.get("is_retry")
    # A retry job is hidden: what the user sees is its chain's head, which has to follow this wait.
    retry_head_id = row.config.get("parent_job_id") if row and is_retry else None
    cancelled = False
    # Saved without its paths it has no limit, and would scan every library of every server.
    if row and is_retry and not parked_reference and not row.config.get("webhook_paths"):
        job_manager.add_log(job_id, f"ERROR - {RETRY_WITHOUT_FILES}")
        job_manager.complete_job(job_id, error=RETRY_WITHOUT_FILES)
        return
    if row and is_retry and not parked_reference:
        cancelled = wait_before_retry(job_manager, job_id, row, retry_head_id)

    # Per-job failure scope — isolates this job's failure records
    # from any concurrent job in the same process.  Workers running
    # on behalf of this job re-enter the same scope on their own
    # threads (see worker._process_item) so record_failure() calls
    # deep inside the FFmpeg path land in this job's bucket.
    job_scope = ExitStack()
    job_scope.enter_context(failure_scope(job_id))
    try:
        if cancelled:
            job_manager.add_log(job_id, "WARNING - Retry cancelled by user during wait")
            job_manager.cancel_job(job_id)
            return
        _run_in_slot(job_manager, job_id, job, config_overrides, parked_reference, retry_head_id, slot, job_scope)
    finally:
        # Release the per-job failure bucket before the scope exits
        # so the dict entry doesn't linger after the job ends.
        clear_failures()
        job_scope.close()
        settled_job = job_manager.get_job(job_id)
        if settled_job and settled_job.status in TERMINAL_STATUSES:
            job_manager.clear_pause_flag(job_id)
            job_manager.clear_cancellation_flag(job_id)
        job_manager.clear_active_worker_pool(job_id)
        if not job_manager.get_running_jobs():
            job_manager.clear_worker_statuses()


def _run_in_slot(
    job_manager: JobManager,
    job_id: str,
    job: Job,
    config_overrides: dict | None,
    parked_reference: str | None,
    retry_head_id: str | None,
    slot: dict,
    job_scope: ExitStack,
) -> None:
    """Take a start-up slot, load the config and run the job's files."""
    from ..config import ConfigValidationError, load_config

    # A job that can't run says so now, not once a worker is free (there may be none). The config
    # it runs with is loaded again after the wait.
    try:
        load_config(server_id=(config_overrides or {}).get("server_id") or None)
    except ConfigValidationError as exc:
        fail_invalid_config(job_manager, job_id, exc)
        return

    if not _take_preview_slot(job_manager, job, retry_head_id, slot):
        return

    continuation = None
    if parked_reference:
        from .checkpoints import read_checkpoint

        continuation = read_checkpoint(job_manager.config_dir, job_id, parked_reference)
    # Loaded only now: settings saved while the job waited are the ones it runs with.
    config = load_job_config(job_manager, job_id, job, config_overrides)
    if config is None:
        return
    use_working_folder(config, job_scope)

    run = process_files(
        job_manager,
        job_id,
        job,
        config,
        parked_reference=parked_reference,
        continuation=continuation,
        give_back_slot=partial(_give_back_slot, slot),
    )
    finish_preview_run(job_manager, job_id, run, start_retry=start_preview_job_async)


def _take_preview_slot(job_manager: JobManager, job: Job, retry_head_id: str | None, slot: dict) -> bool:
    """Wait at the start-up gate: after a retry's backoff, so a long one doesn't idle-hold a slot, and before
    the run, so enumeration and API calls are bounded.

    Returns:
        False when the job was cancelled while waiting.
    """
    from ..web.settings_manager import get_settings_manager

    taken = take_start_slot(
        job_manager,
        job.id,
        JOB_KIND_PREVIEWS,
        slot,
        priority=lambda: job.priority,
        cancel_check=lambda: job_manager.is_cancellation_requested(job.id),
        held_by_pause=lambda: job_manager.is_pause_requested(job.id) or get_settings_manager().processing_paused,
        on_wait=slot_wait_reporter(job_manager, job, retry_head_id),
    )
    if taken is SlotWait.CANCELLED_AT_GATE:
        job_manager.add_log(job.id, "WARNING - Job cancelled while waiting to start")
        job_manager.cancel_job(job.id)
    return taken is SlotWait.TAKEN


def _give_back_slot(slot: dict) -> None:
    """End the job's start-up. Does nothing when the slot is already back or was never taken."""
    from ..web.job_gate import get_job_gate

    release_slot(slot, get_job_gate())


def _end_job_thread(job_manager: JobManager | None, job_id: str, slot: dict, log_handler_id: int | None) -> None:
    """Give back what a pass of the runner may still hold, however it ended."""
    from .file_results import set_file_result_callback
    from .worker import unregister_job_thread

    # A run that never reached the dispatcher (early failure, nothing to dispatch) still holds its start-up slot.
    _give_back_slot(slot)
    if job_manager is not None:
        settle_ended_retry_chain(job_manager, job_id)
    set_file_result_callback(None, job_id=job_id)
    unregister_job_thread()
    if log_handler_id is not None:
        remove_job_log(log_handler_id, lambda: logger.opt(exception=True).debug("Could not remove job log handler"))
