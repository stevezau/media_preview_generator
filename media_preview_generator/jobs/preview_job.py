"""The preview job runner: one job on its own thread through ``jobs.orchestrator.run_processing``."""

import math
from collections.abc import Callable
from contextlib import ExitStack
from datetime import UTC, datetime, timedelta
from functools import partial
from types import SimpleNamespace

from loguru import logger

from ..job_kinds import JOB_KIND_PREVIEWS
from ..processing.retry_queue import scaled_backoff_delay
from ..results_versions.registry import HEAD_WARNING_KEY, REDO_MARKER
from ..shutdown import is_shutting_down
from ..utils import parse_utc
from ..web.job_gate import format_wait_message, release_slot
from ..web.job_models import (
    RUNNER_STATE_CONFIG_KEYS,
    TERMINAL_STATUSES,
    JobStatus,
    is_live_retry_chain,
)
from ..web.jobs import get_job_manager
from .admission import start_job_thread
from .group_runtime import build_selected_gpus, fit_pool_to_settings
from .job_messages import (
    chain_leftover_warning,
    chapter_completion_warning,
    classify_job_completion,
    derived_file_name_fields,
    file_name_fields,
    file_problem_clauses,
    format_retry_wait_server_label,
    gave_up_text,
    join_error_clauses,
    not_indexed_message,
    retry_completion_message,
    retry_job_label,
    retry_reason_text,
    retry_wait_reasons,
    server_wait_reason,
)
from .lifecycle import (
    SlotWait,
    add_job_log,
    is_force_fire_now_set,
    job_freeze_check,
    remove_job_log,
    restart_if_resume_was_missed,
    take_start_slot,
    worker_cards,
)
from .orchestrator import SUCCESS_OUTCOME_KEYS, count_successes
from .parking import JobParked
from .preview_config import LibrarySelectionError, apply_job_config, fail_invalid_config, working_folder


def _log_item_complete(display_name: str, title: str, success: bool) -> None:
    """Log one finished file of a preview job.

    The checking stage finishes every already-done file of a scan (4 INFO lines per such file were 92% of a 12 h log),
    so its successes are DEBUG: the job's "Processing complete: …" line counts them.

    Args:
        display_name: The worker that finished it, or the checking stage's ``CHECK_STAGE_WORKER_NAME``.
        title: The file's title.
        success: Whether it succeeded.
    """
    from .job_tracker import CHECK_STAGE_WORKER_NAME

    level = "DEBUG" if success and display_name == CHECK_STAGE_WORKER_NAME else "INFO"
    logger.log(level, "{} completed: {!r} ({})", display_name, title, "success" if success else "failed")


def _job_retry_budget(job_config: dict, settings) -> tuple[int, int]:
    """How many retries a preview job may make, and the base delay between them.

    Webhook and retry jobs carry both in their config. Scheduled, manual and Recently added jobs don't, and use the
    global retry policy, so a count of 0 in Settings turns retries off for every job.

    Args:
        job_config: The job's stored config.
        settings: The settings manager.

    Returns:
        ``(retry_count, retry_delay_seconds)``.
    """
    from ..processing.retry_queue import retry_policy

    def job_then_global(key: str, default: int):
        own = job_config.get(key)
        return settings.get(key, default) if own is None else own

    # One policy reads both, so a job's own values get the same limits as the global ones.
    return retry_policy(SimpleNamespace(get=job_then_global))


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


def settle_ended_retry_chain(job_manager, job_id: str) -> None:
    """Finish a retry chain's head row when its retry job failed outright, or cancel it with a cancelled retry.

    The head is normally settled from the retry's results. A retry that ends on an error or is cancelled has none,
    and the head would otherwise wait for an attempt that never comes, which also makes its schedule skip every
    later tick.

    Args:
        job_manager: The job manager.
        job_id: The job a runner has just finished with. Anything but a failed or cancelled retry of a live chain
            is left alone.
    """
    child = job_manager.get_job(job_id)
    if child is None or child.status not in (JobStatus.FAILED, JobStatus.CANCELLED) or is_shutting_down():
        return
    cfg = child.config or {}
    head = job_manager.get_job(cfg.get("parent_job_id") or "") if cfg.get("is_retry") else None
    if head is None or not is_live_retry_chain(head.config):
        return
    if any(
        other.id != job_id
        and (other.config or {}).get("parent_job_id") == head.id
        and other.status in (JobStatus.PENDING, JobStatus.RUNNING)
        for other in job_manager.get_all_jobs()
    ):
        return
    if child.status == JobStatus.CANCELLED:
        job_manager.cancel_job(head.id)
        return
    job_manager.upsert_retry_chain_job(
        basename=head.library_name or "",
        attempt=int(cfg.get("retry_attempt", 0)),
        max_attempts=int(cfg.get("max_retries", 0)),
        next_run_at=None,
        wait_seconds=None,
        outcome="exhausted",
        originating_job_id=head.id,
        reason=f"A retry of this job failed: {child.error}",
        successes=count_successes(head.progress.outcome),
    )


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

    skipped_for_pause = False

    def run_job_once():
        nonlocal skipped_for_pause
        log_handler_id = None
        job_manager = None
        # ``_slot["held"]`` tracks whether this thread holds a JobGate start-up slot. It is given back once the
        # files are submitted (``_on_dispatch_start``) or, failing that, by the outer finally. Release-without-hold
        # would let an extra job through the gate — the early-exception branches all run BEFORE the gate is
        # acquired, so ``held`` stays False for those paths.
        _slot = {"held": False}

        def _give_back_slot() -> None:
            from ..web.job_gate import get_job_gate

            release_slot(_slot, get_job_gate())

        try:
            from ..config import ConfigValidationError, load_config
            from ..processing.failures import clear_failures, failure_scope, get_failures
            from ..processing.ffmpeg_output import verify_tmp_folder_health
            from ..web.settings_manager import get_settings_manager
            from .file_results import set_file_result_callback
            from .orchestrator import run_processing
            from .worker import register_job_thread

            # Register THIS job's main thread under THIS job's id so the
            # per-job log handler captures only this job's messages, not a
            # concurrently-running sibling job's.
            register_job_thread(job_id)

            job_manager = get_job_manager()
            job = job_manager.get_job(job_id)
            if not job or (job.config or {}).get("is_retry_chain"):
                return
            parked_reference = (job.config or {}).get("parked_checkpoint")
            continuation = None

            if get_settings_manager().processing_paused:
                merged = {**(job.config or {}), **(config_overrides or {})}
                updates = {**(config_overrides or {}), **derived_file_name_fields(merged)}
                # Only these keys: a read-then-replace could put back a key another thread changed meanwhile.
                job_manager.merge_job_config(job_id, updates)
                logger.info("Job {} not started: processing is paused; job remains pending", job_id)
                skipped_for_pause = True
                return

            sm = get_settings_manager()
            log_handler_id = add_job_log(job_manager, job_id, sm.get("log_level", "INFO"))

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

            def progress_callback(
                current: int,
                total: int,
                message: str,
                percent_override: float | None = None,
            ):
                """Update job progress from processing."""
                if percent_override is not None:
                    percent = percent_override
                else:
                    percent = (current / total * 100) if total > 0 else 0
                job_manager.update_progress(
                    job_id,
                    percent=percent,
                    processed_items=current,
                    total_items=total,
                    current_item=message,
                )

            _retry_cancelled = False
            run_job_config = job_manager.get_job(job_id)
            # A retry job is hidden: what the user sees is its chain's head, which has to follow this wait.
            retry_head_id = (
                run_job_config.config.get("parent_job_id")
                if run_job_config and run_job_config.config.get("is_retry")
                else None
            )
            if run_job_config and run_job_config.config.get("is_retry") and not parked_reference:
                import time as _time

                retry_now = datetime.now(UTC)
                retry_due = _preview_retry_deadline(run_job_config.config, retry_now)
                delay_sec = max(0, math.ceil((retry_due - retry_now).total_seconds()))
                if delay_sec:
                    from ..web.job_gate import get_job_gate

                    get_job_gate().defer_preflight(job_id)
                retry_eta = retry_due.isoformat()
                # Seal legacy deadlines too: restarting during their first wait must not reset it.
                job_manager.merge_job_config(job_id, {"scheduled_at": retry_eta})
                _parent_job_id = (run_job_config.config or {}).get("parent_job_id")
                _parent_job = job_manager.get_job(_parent_job_id) if _parent_job_id else None
                _server_label = format_retry_wait_server_label(_parent_job, run_job_config)
                if _parent_job is not None and _server_label == "the media server":
                    logger.debug(
                        "retry-wait label fell through to generic: parent {} publishers had no pending counts",
                        _parent_job_id,
                    )
                _why = retry_wait_reasons(run_job_config.config)
                job_manager.add_log(
                    job_id,
                    f"INFO - Waiting {delay_sec}s before retry ({_server_label} needs another attempt"
                    + (f"; {_why})" if _why else ")"),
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
                elapsed = 0
                was_paused = False
                while elapsed < delay_sec:
                    if job_manager.is_cancellation_requested(job_id):
                        _retry_cancelled = True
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
                        _time.sleep(0.5)
                        retry_due += datetime.now(UTC) - paused_from
                        continue
                    if was_paused:
                        # The countdown stood still, so the due time moved: show it, and keep it over a restart.
                        was_paused = False
                        retry_eta = retry_due.isoformat()
                        job_manager.merge_job_config(job_id, {"scheduled_at": retry_eta})
                        job_manager.update_progress(job_id, retry_eta=retry_eta)
                        if retry_head_id:
                            job_manager.update_progress(retry_head_id, retry_eta=retry_eta)
                    sleep_chunk = min(2, delay_sec - elapsed)
                    _time.sleep(sleep_chunk)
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

            # Per-job failure scope — isolates this job's failure records
            # from any concurrent job in the same process.  Workers running
            # on behalf of this job re-enter the same scope on their own
            # threads (see worker._process_item) so record_failure() calls
            # deep inside the FFmpeg path land in this job's bucket.
            _job_scope = ExitStack()
            _job_scope.enter_context(failure_scope(job_id))
            try:
                if _retry_cancelled:
                    job_manager.add_log(job_id, "WARNING - Retry cancelled by user during wait")
                    job_manager.cancel_job(job_id)
                else:
                    # --- Start-up gate ------------------------------------
                    # Acquire AFTER the retry-backoff wait so a 60-minute
                    # backoff doesn't idle-hold a slot and BEFORE
                    # run_processing so enumeration/API calls are bounded.
                    # The slot goes back as soon as the files are submitted
                    # (``_on_dispatch_start``).
                    # Cancel-while-waiting is handled by acquire() polling
                    # cancel_check; returns False so we transition the
                    # job to CANCELLED without ever consuming a slot.
                    from ..web.job_gate import get_job_gate

                    head_shows: int | None = None

                    def _on_wait(active: int) -> None:
                        nonlocal head_shows
                        # Fires on every 1s poll tick while waiting.
                        # Safe to take job_manager._lock here — the gate
                        # releases its Condition during wait(), and no
                        # job_manager codepath acquires the gate's lock.
                        job_manager.update_progress(job_id, current_item=format_wait_message(active))
                        # A restart ages a job waiting here by the downtime only (JobManager.requeue_interrupted_jobs).
                        job_manager.note_slot_wait(job_id)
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

                    def held_by_pause():
                        return job_manager.is_pause_requested(job_id) or get_settings_manager().processing_paused

                    # A job that can't run says so now, not once a worker is free (there may be none). The config
                    # it runs with is loaded again after the wait.
                    try:
                        load_config(server_id=(config_overrides or {}).get("server_id") or None)
                    except ConfigValidationError as exc:
                        fail_invalid_config(job_manager, job_id, exc)
                        return

                    taken = take_start_slot(
                        job_manager,
                        job_id,
                        JOB_KIND_PREVIEWS,
                        _slot,
                        priority=lambda: job.priority,
                        cancel_check=lambda: job_manager.is_cancellation_requested(job_id),
                        held_by_pause=held_by_pause,
                        on_wait=_on_wait,
                    )
                    if taken is SlotWait.CANCELLED_BEFORE_CAPACITY:
                        return
                    if taken is SlotWait.CANCELLED_AT_GATE:
                        # The outer finally skips release() because _slot["held"] is still False.
                        job_manager.add_log(
                            job_id,
                            "WARNING - Job cancelled while waiting to start",
                        )
                        job_manager.cancel_job(job_id)
                        return
                    if parked_reference:
                        from .checkpoints import read_checkpoint

                        continuation = read_checkpoint(job_manager.config_dir, job_id, parked_reference)
                    # Loaded only now: settings saved while the job waited are the ones it runs with.
                    try:
                        config = load_config(server_id=(config_overrides or {}).get("server_id") or None)
                        settings = get_settings_manager()
                        apply_job_config(config, job_manager.get_job(job_id) or job, config_overrides, settings)
                    except ConfigValidationError as exc:
                        fail_invalid_config(job_manager, job_id, exc)
                        return
                    except LibrarySelectionError as exc:
                        job_manager.add_log(job_id, f"ERROR - {exc}")
                        job_manager.complete_job(job_id, error=str(exc))
                        return

                    config.working_tmp_folder = _job_scope.enter_context(working_folder(config.tmp_folder))
                    tmp_ok, tmp_messages = verify_tmp_folder_health(config.working_tmp_folder)
                    for message in tmp_messages:
                        logger.warning(
                            "Working temp folder health check on {}: {}. Free up disk space or fix the folder's "
                            "permissions, or later jobs may fail.",
                            config.working_tmp_folder,
                            message,
                        )
                    if not tmp_ok:
                        raise RuntimeError(f"Working temp folder is not healthy: {config.working_tmp_folder}")

                    selected_gpus = build_selected_gpus(settings)

                    # Flip to RUNNING the moment the slot is acquired —
                    # library enumeration / webhook resolution IS
                    # active work (real API calls that can take a while) and
                    # the user should see that reflected in the status.
                    # PENDING is now reserved for jobs truly idle
                    # (queued at the gate, waiting retry backoff, or
                    # blocked by global pause). _on_dispatch_start is
                    # still called later when items start flowing, but
                    # it becomes a no-op after this first transition
                    # because start_job is idempotent.
                    if parked_reference or (job.config or {}).get("resource_wait"):
                        job_manager.resume_parked_job(job_id)
                    else:
                        job_manager.start_job(job_id)
                    # Retry Jobs: also flip the PARENT into chain RUNNING
                    # state so the user-visible row reflects "currently
                    # re-running" instead of "waiting in countdown". The
                    # retry Job itself is hidden via /api/jobs's is_retry
                    # filter; the parent is what the user sees.
                    _retry_parent_id = (
                        (job_manager.get_job(job_id).config or {}).get("parent_job_id")
                        if job_manager.get_job(job_id) and job_manager.get_job(job_id).config.get("is_retry")
                        else None
                    )
                    if _retry_parent_id:
                        try:
                            _parent_job = job_manager.get_job(_retry_parent_id)
                            _parent_library = (_parent_job.library_name or "") if _parent_job else ""
                            _retry_attempt_val = int(job_manager.get_job(job_id).config.get("retry_attempt", 0))
                            _max_attempts_val = int(job_manager.get_job(job_id).config.get("max_retries", 0))
                            job_manager.upsert_retry_chain_job(
                                basename=_parent_library,
                                attempt=_retry_attempt_val,
                                max_attempts=_max_attempts_val,
                                next_run_at=None,
                                wait_seconds=None,
                                outcome="running",
                                originating_job_id=_retry_parent_id,
                                source=(_parent_job.config or {}).get("source") if _parent_job else None,
                            )
                        except Exception as exc:
                            # WARNING (not DEBUG): operator-visible. A
                            # regression here silently leaves the parent's
                            # chip stuck on the previous attempt's state.
                            logger.warning(
                                "upsert_retry_chain_job(running) failed for parent {}: {}: {}",
                                _retry_parent_id,
                                type(exc).__name__,
                                exc,
                            )
                    job_manager.add_log(job_id, "INFO - Job started")
                    # Clear the "Queued:" message the moment we enter
                    # so the UI shows the regular startup progress as
                    # soon as the slot is acquired.
                    if not parked_reference:
                        job_manager.update_progress(
                            job_id,
                            percent=0,
                            processed_items=0,
                            total_items=0,
                            current_item="Starting: loading configuration...",
                        )
                    clear_failures()

                    # Retry Jobs (is_retry=True) write their per-file
                    # outcomes to the PARENT'S JSONL — the parent is the
                    # user-visible row, and the Files panel reads from the
                    # parent's job_id. Without this redirect a retry that
                    # successfully registers a previously-pending file would
                    # leave the parent's Files panel showing the stale
                    # ``pending_registration`` row forever.
                    _current_job_for_cfg = job_manager.get_job(job_id)
                    _file_results_target = (
                        (_current_job_for_cfg.config or {}).get("parent_job_id")
                        if _current_job_for_cfg and (_current_job_for_cfg.config or {}).get("is_retry")
                        else None
                    ) or job_id

                    # A retry's row replaces the file's earlier one, so the head's per-outcome cap must not drop it.
                    _is_retry_row = _file_results_target != job_id

                    def _file_result_cb(file_path, outcome_str, reason, worker, servers=None):
                        job_manager.record_file_result(
                            _file_results_target,
                            file_path,
                            outcome_str,
                            reason,
                            worker,
                            servers=servers,
                            uncapped=_is_retry_row,
                        )

                    # Keyed by job_id so concurrent jobs don't clobber each
                    # other's callbacks. Without this, a short job starting
                    # mid-run would overwrite the long-running job's
                    # callback, and its `finally: set_file_result_callback(None)`
                    # would silence every subsequent file result on the
                    # long-running job.
                    set_file_result_callback(_file_result_cb, job_id=job_id)

                    def _on_dispatch_start():
                        """Transition PENDING -> RUNNING when items are dispatched, and end start-up: the slot goes
                        back."""
                        try:
                            job_manager.start_job(job_id)
                        finally:
                            _give_back_slot()

                    def _on_pool_available(pool):
                        """Register the pool and fit it to the saved settings: the job's config can be older than
                        them."""
                        if pool is None:
                            job_manager.clear_active_worker_pool(job_id)
                            return
                        job_manager.set_active_worker_pool(job_id, pool)
                        fit_pool_to_settings(pool, get_settings_manager(), config)

                    def _tracker_wait(dispatcher, tracker):
                        from .parking import park_if_unavailable

                        previous_failures = (continuation or {}).get("bookkeeping", {}).get("failures", [])
                        park_if_unavailable(
                            dispatcher,
                            tracker,
                            job_manager,
                            job_id,
                            JOB_KIND_PREVIEWS,
                            lambda: {"failures": previous_failures + get_failures()},
                        )

                    result = run_processing(
                        config,
                        selected_gpus,
                        progress_callback=progress_callback,
                        worker_callback=worker_cards(job_manager),
                        item_complete_callback=_log_item_complete,
                        cancel_check=lambda: job_manager.is_cancellation_requested(job_id),
                        pause_check=lambda: (
                            job_manager.is_pause_requested(job_id) or get_settings_manager().processing_paused
                        ),
                        freeze_check=job_freeze_check(job_manager, job_id),
                        worker_pool_callback=_on_pool_available,
                        job_id=job_id,
                        on_dispatch_start=_on_dispatch_start,
                        priority=job.priority,
                        tracker_wait=_tracker_wait,
                        continuation=continuation,
                    )
                    set_file_result_callback(None, job_id=job_id)
                    # A run that dispatched nothing still holds its start-up slot; the outcome handling and any
                    # retry or follow-up job below run without one.
                    _give_back_slot()

                    if result.error:
                        # The run could not go ahead. The orchestrator has logged why, and its warning is the sentence
                        # for the user.
                        job_manager.complete_job(job_id, error=result.warning or result.error)
                        return
                    failures = (continuation or {}).get("bookkeeping", {}).get("failures", []) + get_failures()

                    outcome = result.outcome
                    if outcome:
                        job_manager.set_job_outcome(job_id, outcome)

                    current_job = job_manager.get_job(job_id)
                    status_value = getattr(current_job.status, "value", current_job.status) if current_job else None
                    job_config = (current_job.config or {}) if current_job else {}

                    resolution = result.webhook_resolution
                    unresolved_paths = resolution.get("unresolved_paths") or []
                    # Found and owned, but their processing failed or their node couldn't run them: their failed rows
                    # are already written with why, so they get no "not found" row or path-mapping hint, only a retry.
                    failed_paths: list[str] = resolution.get("failed_paths") or []
                    node_failed: dict[str, str] = resolution.get("node_failed") or {}
                    # Refused for where they are, so they get their row and never a retry.
                    outside_paths: list[str] = resolution.get("outside_media_root") or []
                    total_paths = resolution.get("total_paths", 0)
                    resolved_count = resolution.get("resolved_count", 0)
                    path_hints = resolution.get("path_hints") or []
                    # Path -> the hint that fits it.
                    path_hint_map: dict[str, str] = resolution.get("path_hint_map") or {}

                    if path_hints:
                        for hint in path_hints:
                            job_manager.add_log(job_id, f"INFO - {hint}")

                    # Anything left in ``unresolved_paths`` is owned by no enabled server.
                    generic_detail = "file may not be scanned yet, or the server's path mappings (Edit server, Path mappings tab) may need adjusting"
                    unresolved_outcome = "unresolved_vendor"
                    unresolved_label = "Not found on any configured media server"
                    # Retry Jobs append to the PARENT's JSONL (see
                    # _file_result_cb redirect above) so the user-visible
                    # Files panel reflects the latest outcome per path.
                    _unresolved_target = (
                        job_config.get("parent_job_id") if job_config.get("is_retry") else None
                    ) or job_id
                    for upath in (*unresolved_paths, *outside_paths):
                        # This path's own hint: paths in one webhook can have different mismatches.
                        per_path_detail = path_hint_map.get(upath) or generic_detail
                        job_manager.record_file_result(
                            _unresolved_target,
                            upath,
                            unresolved_outcome,
                            f"{unresolved_label}: {per_path_detail}",
                            uncapped=_is_retry_row,
                        )
                    is_retry = job_config.get("is_retry", False)
                    retry_attempt = int(job_config.get("retry_attempt", 0))
                    max_retries = int(job_config.get("max_retries", 0))
                    from ..web.settings_manager import get_settings_manager

                    retry_count, retry_delay_sec = _job_retry_budget(job_config, get_settings_manager())
                    effective_max = max_retries or retry_count

                    # Collect every path that needs a retry — across all three
                    # failure classes:
                    #   1. ``unresolved_paths`` — Plex didn't know the file
                    #      (came from the resolution layer).
                    #   2. ``not_found_on_disk`` — Plex returned a stale path
                    #      that doesn't exist (came from per-file JSONL).
                    #   3. ``pending_registration_paths`` — file was published
                    #      but the destination server (Jellyfin/Emby) hadn't
                    #      indexed it yet, so per-item registration didn't
                    #      fire. Source: per-publisher status on JSONL rows.
                    #
                    # All three go through one job-level retry, so a dispatch stays one row however many files wait.
                    not_found_on_disk: list[str] = []
                    pending_registration_paths: list[str] = []
                    # Per file with a result from any server, the servers that aren't finished with it.
                    owed_by_path: dict[str, dict[str, str]] = {}

                    # Chapters distinguish the attempt's outcome from retry eligibility. Older publisher rows
                    # retain their status-based policy through the same helper used by the attempts API.
                    from media_preview_generator.processing.retry_queue import (
                        CHAPTER_PUBLISHER_STATUSES,
                        publisher_needs_retry,
                    )

                    # Retry children write their per-file outcomes to the
                    # PARENT's JSONL (see _file_result_cb redirect above).
                    # When THIS run is a retry, the retry-decision scan must
                    # read the parent's JSONL too — otherwise we'd see an
                    # empty list and incorrectly mark the chain "completed"
                    # even when files are still pending.
                    _retry_scan_target = job_config.get("parent_job_id") if job_config.get("is_retry") else None
                    _retry_scan_target = _retry_scan_target or job_id
                    # While scanning for retry-eligible paths, also tally a
                    # per-server pending count. The reason-building blocks
                    # below use it to produce log lines like
                    # "Retry 1/3: JellyTest needs another attempt × 4, next retry in 120s"
                    # so the operator sees the actual blocker — and the
                    # frontend can derive the chain-summary subtitle from
                    # the /attempts response that mirrors this data.
                    pending_by_server: dict[str, int] = {}
                    # Subset of pending_by_server waiting on chapters rather than on the server indexing the file.
                    chapter_waits_by_server: dict[str, int] = {}
                    # Why each server's files wait, so the retry log can say it (#451).
                    wait_reasons_by_server: dict[str, dict[str, int]] = {}
                    # Each file's latest result across the chain, for how the chain head's row ends.
                    chain_successes = 0
                    chain_failed = 0
                    chain_partly = 0
                    for fr in job_manager.get_file_results(_retry_scan_target, dedup_by_path=True):
                        file_path = fr.get("file")
                        if not file_path:
                            continue
                        if fr.get("outcome") == "partly_failed":
                            chain_partly += 1
                        if servers := fr.get("servers"):
                            owed_by_path[file_path] = {
                                s["id"]: s["status"]
                                for s in servers
                                if s.get("id") and (publisher_needs_retry(s) or s.get("status") == "failed")
                            }
                        if fr.get("outcome") in SUCCESS_OUTCOME_KEYS:
                            chain_successes += 1
                        elif fr.get("outcome") == "failed":
                            chain_failed += 1
                        if fr.get("outcome") == "skipped_file_not_found":
                            not_found_on_disk.append(file_path)
                        else:
                            servers = fr.get("servers") or []
                            pending_servers = [s for s in servers if publisher_needs_retry(s)]
                            if pending_servers:
                                pending_registration_paths.append(file_path)
                                for _server in pending_servers:
                                    _name = _server.get("name") or "?"
                                    pending_by_server[_name] = pending_by_server.get(_name, 0) + 1
                                    if _server.get("status") in CHAPTER_PUBLISHER_STATUSES:
                                        chapter_waits_by_server[_name] = chapter_waits_by_server.get(_name, 0) + 1
                                    _reasons = wait_reasons_by_server.setdefault(_name, {})
                                    _why = server_wait_reason(_server)
                                    _reasons[_why] = _reasons.get(_why, 0) + 1

                    # For retries, start with unresolved webhook paths and add
                    # the webhook path of each file that wasn't found on disk
                    # (resubmitted as the webhook sent it, so it resolves again
                    # from scratch and keeps its item-id hint). Pending-registration
                    # paths are appended directly (already the canonical path
                    # on disk; the fast path in process_canonical_path skips
                    # files whose outputs+sidecars are fresh).
                    #
                    # A not-found file this job didn't dispatch has no webhook path and isn't resubmitted, so a retry
                    # reading the chain head's rows doesn't pick up a scan's own not-found files.
                    #
                    # webhook_paths is read from the job's config: a global setting of that name would be another
                    # job's paths.
                    input_by_canonical: dict[str, str] = resolution.get("input_by_canonical") or {}
                    webhook_inputs = job_config.get("webhook_paths") or []
                    stale_inputs: list[str] = []
                    for nf in not_found_on_disk:
                        wp = input_by_canonical.get(nf) or (nf if nf in webhook_inputs else None)
                        if wp and wp not in stale_inputs:
                            stale_inputs.append(wp)
                    retry_paths = list(unresolved_paths)
                    for wp in (*stale_inputs, *failed_paths, *node_failed):
                        if wp not in retry_paths:
                            retry_paths.append(wp)
                    # Pending paths are the canonical paths a retry's items carry; the others are webhook inputs. A file
                    # retried as its input already covers the servers it waits on, so it isn't listed a second time.
                    waiting_only = [
                        pp
                        for pp in pending_registration_paths
                        if pp not in retry_paths and input_by_canonical.get(pp, pp) not in retry_paths
                    ]
                    retry_paths.extend(waiting_only)

                    def _spawn_retry_job(paths, attempt, retry_reason=None):
                        """Create and start a retry job for unresolved webhook paths.

                        ``retry_reason`` is the structured ``{unresolved,
                        stale_paths, pending_by_server}`` dict captured at
                        spawn time and persisted on the child's config so
                        the modal's "Retried Nx because…" banner survives
                        chain success — the live ``publishers`` snapshot
                        gets refreshed by ``merge_chain_publishers_best_per_path``
                        once the chain succeeds, and no longer shows what was pending.
                        """
                        # A retry is named after its parent's title ("Retry: <title>"), or its file names when the
                        # parent has none. An existing "Retry: " is dropped first so it never stacks.
                        parent_id = job_config.get("parent_job_id") or job_id
                        name_fields = file_name_fields(paths)
                        basenames = name_fields["webhook_basenames"]
                        parent_library = (current_job.library_name or "") if current_job else ""
                        if parent_library.startswith("Retry: "):
                            parent_library = parent_library[len("Retry: ") :]
                        if not parent_library:
                            parent_library = basenames[0] if len(paths) == 1 else f"{len(paths)} files"
                        retry_library_name = retry_job_label(parent_library, paths)
                        # The slow backoff schedule, scaled by the retry delay setting: a server that hasn't scanned a
                        # file yet often takes minutes, so attempts must not be seconds apart.
                        backoff_delay = scaled_backoff_delay(attempt, retry_delay_sec)
                        scheduled_at = (datetime.now(UTC) + timedelta(seconds=backoff_delay)).isoformat()
                        parent_priority = current_job.priority if current_job else 2
                        # Preserve the originating server triple so retry
                        # jobs stay scoped to whichever server fired the
                        # webhook. The TOP-LEVEL server_id flows through to
                        # the retry Job's row so the dashboard renders the
                        # right source pill. CONFIG.server_id is the
                        # publish-pin (worker reads it as
                        # ``server_id_filter``) and is handled separately
                        # below (the explicit-pin discrimination).
                        parent_server_id = current_job.server_id if current_job else None
                        parent_server_name = current_job.server_name if current_job else None
                        parent_server_type = current_job.server_type if current_job else None
                        # The EXPLICIT publish-pin (vs source attribution).
                        # Webhooks set the top-level server_id for display
                        # but leave config.server_id unset when the dispatch
                        # should fan out to all owning servers (the Plex
                        # ``media.added`` cross-vendor publish path).
                        # Manual reprocess and multi-Plex pinned jobs DO
                        # set config.server_id — those should keep the pin
                        # on retry so the user-targeted server is the only
                        # one re-attempted. Inheriting the source server instead would pin an unpinned retry to it and
                        # never re-attempt the other servers.
                        parent_explicit_pin = (current_job.config or {}).get("server_id") if current_job else None
                        retry_child_config = {
                            "is_retry": True,
                            "parent_job_id": parent_id,
                            "retry_attempt": attempt,
                            "max_retries": effective_max,
                            "retry_delay": backoff_delay,
                            "scheduled_at": scheduled_at,
                            **name_fields,
                        }
                        if retry_reason is not None:
                            retry_child_config["retry_reason"] = retry_reason
                        # A retry of a results versions redo belongs to it: the chain's last job marks it done.
                        if job_config.get(REDO_MARKER):
                            retry_child_config[REDO_MARKER] = job_config[REDO_MARKER]
                        # One live retry per parent and attempt: a second one would run the same files twice.
                        with job_manager.retry_slot(parent_id, attempt) as existing:
                            if existing is not None:
                                return existing.id
                            rj = job_manager.create_job(
                                library_name=retry_library_name,
                                config=retry_child_config,
                                priority=parent_priority,
                                server_id=parent_server_id,
                                server_name=parent_server_name,
                                server_type=parent_server_type,
                            )
                        retry_async_config = {
                            "sort_by": "newest",
                            "webhook_paths": paths,
                            "webhook_retry_count": effective_max,
                            "webhook_retry_delay": retry_delay_sec,
                        }
                        if current_job and (current_job.config or {}).get("source"):
                            retry_async_config["source"] = current_job.config["source"]
                        # What the job asked for: a Regenerate job's retry regenerates too (bar what it already
                        # regenerated), and an upgrade's retry still removes the replaced release's previews.
                        for key in ("force_generate", "regenerate_thumbnails", "webhook_deleted_paths", "redo_older"):
                            if job_config.get(key):
                                retry_async_config[key] = job_config[key]
                        # A sent path can stand for several files (each server's folder for it): each is listed here.
                        owed = {
                            path: servers
                            for path, servers in owed_by_path.items()
                            if path in paths or input_by_canonical.get(path, path) in paths
                        }
                        if owed:
                            retry_async_config["retry_owed"] = owed
                        # Thread server_id through so the retry's worker
                        # builds Config from the right per-server view.
                        # CRITICAL: only inherit the publish-pin when the
                        # parent had an EXPLICIT pin in its config. The
                        # top-level ``parent_server_id`` reflects WHICH
                        # SERVER FIRED the webhook (source attribution);
                        # the parent's ``config.server_id`` reflects
                        # WHICH SERVER TO PUBLISH TO (explicit operator/
                        # multi-Plex pin). Plex ``media.added`` webhooks
                        # set top-level but leave config unpinned so the
                        # initial dispatch fans out — the retry must
                        # match that semantics, otherwise pending
                        # registrations on Jellyfin/Emby get
                        # un-retried while the retry uselessly re-runs
                        # against the already-done Plex.
                        if parent_explicit_pin:
                            retry_async_config["server_id"] = parent_explicit_pin
                        # A multi-server pick has no single pin; the retry keeps the picked servers as its allow-list
                        # so a file shared with an unpicked server isn't published there.
                        if job_config.get("libraries"):
                            retry_async_config["libraries"] = job_config["libraries"]
                        # Preserve vendor-webhook hints on the retry so the
                        # retry takes the orchestrator's hint short-circuit
                        # (skipping a slow Plex resolution roundtrip) instead
                        # of silently falling back to the legacy resolution
                        # path. Without this, retries
                        # of a Jellyfin-only webhook would 500 in plex_server()
                        # because Plex isn't configured.
                        parent_hints_raw = (current_job.config or {}).get("webhook_item_id_hints")
                        if parent_hints_raw:
                            retained = {p: parent_hints_raw[p] for p in paths if p in parent_hints_raw}
                            if retained:
                                retry_async_config["webhook_item_id_hints"] = retained
                        # Mutate the PARENT Job into chain mode so the user-
                        # visible row shows the "Retry N/M" chip + countdown.
                        # The retry Job itself (rj) is hidden via the /api/jobs
                        # is_retry filter — the parent is the single lifecycle
                        # row the user sees. The chain state machine:
                        #   scheduled → parent.status PENDING + retry_eta
                        #   running   → parent.status RUNNING (set when rj
                        #               acquires the gate, below)
                        #   completed → parent.status COMPLETED (set at end
                        #               of rj when no more pending)
                        #   exhausted → parent.status FAILED, or COMPLETED with a
                        #               warning when any file of the chain
                        #               succeeded (set at end of rj when max
                        #               attempts hit)
                        #
                        # ``source`` comes from the chain head (``parent_id``)
                        # not from ``current_job`` — when this spawner runs
                        # inside an already-active retry continuation,
                        # current_job is the retry child, which may not carry the trigger label.
                        _chain_head_for_source = job_manager.get_job(parent_id) if parent_id != job_id else current_job
                        _chain_head_source = (
                            (_chain_head_for_source.config or {}).get("source") if _chain_head_for_source else None
                        )
                        try:
                            job_manager.upsert_retry_chain_job(
                                basename=parent_library,
                                attempt=attempt,
                                max_attempts=effective_max,
                                next_run_at=scheduled_at,
                                wait_seconds=backoff_delay,
                                outcome="scheduled",
                                originating_job_id=parent_id,
                                server_id=parent_server_id,
                                server_name=parent_server_name,
                                server_type=parent_server_type,
                                source=_chain_head_source,
                            )
                        except Exception as exc:
                            # Best-effort: chain-state mutation failures must
                            # not block the retry from being scheduled. The
                            # retry Job still runs; the parent's chip just
                            # won't tick down. Log at WARNING so operators
                            # see a chain-state regression in normal logs —
                            # DEBUG would hide a silently-broken chip.
                            logger.warning(
                                "upsert_retry_chain_job(scheduled) failed for parent {}: {}: {}",
                                parent_id,
                                type(exc).__name__,
                                exc,
                            )
                        start_preview_job_async(rj.id, retry_async_config)
                        return rj.id

                    spawned_retry_id = None
                    # A stop kills this run's files, so no retry is queued from it and the job isn't finished:
                    # it stays RUNNING and the next start revives it, whether or not it has an error to report.
                    if retry_paths and status_value != "cancelled":
                        if is_shutting_down():
                            job_manager.leave_for_revive(job_id)
                            return None
                        # Single source of truth for the retry trigger
                        # data. Both the WARNING log line below AND the
                        # spawned child's persisted ``config["retry_reason"]``
                        # are derived from this dict — guarantees the two
                        # views can't drift, and lets the modal render
                        # "Retried Nx because…" off persisted data after
                        # the chain succeeds (when the live publishers
                        # snapshot has been refreshed away from
                        # ``published_pending_registration``).
                        retry_reason = {
                            "unresolved": len(unresolved_paths),
                            "stale_paths": len(stale_inputs),
                            "pending_by_server": dict(pending_by_server),
                            "chapter_waits_by_server": dict(chapter_waits_by_server),
                        }
                        if wait_reasons_by_server:
                            retry_reason["wait_reasons_by_server"] = wait_reasons_by_server
                        if failed_paths:
                            retry_reason["failed"] = len(failed_paths)
                        if node_failed:
                            retry_reason["node_failed"] = len(node_failed)
                        reason_inputs = {
                            "unresolved": len(unresolved_paths),
                            "failed": len(failed_paths),
                            "node_failed": node_failed,
                            "stale_paths": len(stale_inputs),
                            "pending_by_server": pending_by_server,
                            "wait_reasons_by_server": wait_reasons_by_server,
                        }

                        if is_retry and retry_attempt < effective_max:
                            next_attempt = retry_attempt + 1
                            spawned_retry_id = _spawn_retry_job(retry_paths, next_attempt, retry_reason=retry_reason)
                            next_delay = scaled_backoff_delay(next_attempt, retry_delay_sec)
                            reason = retry_reason_text(**reason_inputs)
                            # WARNING (not INFO): something on this run didn't resolve.
                            job_manager.add_log(
                                job_id,
                                f"WARNING - Retry {retry_attempt}/{effective_max}: {reason}, next retry in {next_delay}s",
                            )
                        elif not is_retry and effective_max > 0:
                            # Kept before the retry can end: the chain's own error replaces this run's.
                            if result.warning:
                                job_manager.merge_job_config(job_id, {HEAD_WARNING_KEY: result.warning})
                            spawned_retry_id = _spawn_retry_job(retry_paths, 1, retry_reason=retry_reason)
                            first_delay = scaled_backoff_delay(1, retry_delay_sec)
                            reason = retry_reason_text(**reason_inputs)
                            # WARNING (not INFO): same rationale as the
                            # is_retry branch above — the original dispatch
                            # didn't fully resolve and a retry is now
                            # scheduled. Operator-visible signal.
                            job_manager.add_log(
                                job_id,
                                f"WARNING - {reason}, retry scheduled in {first_delay}s (retry 1 of {effective_max})",
                            )

                    # Terminal chain transition: this is a retry Job, it
                    # didn't spawn another retry, and the parent Job is
                    # the user-visible chain row. Mark the parent terminal:
                    #   - retry_paths empty → chain finished → parent COMPLETED
                    #     (with a warning for files no retry covered; FAILED when
                    #     that warning is set and none of the chain's files succeeded)
                    #   - retry_paths non-empty but max attempts hit →
                    #     chain exhausted → parent FAILED when none of the
                    #     chain's files succeeded, else COMPLETED with a warning
                    # Cancellation is handled in the next block.
                    if is_retry and not spawned_retry_id and status_value != "cancelled":
                        _chain_parent_id = job_config.get("parent_job_id")
                        if _chain_parent_id:
                            _chain_parent = job_manager.get_job(_chain_parent_id)
                            if _chain_parent is not None:
                                if retry_paths:
                                    _chain_outcome = "exhausted"
                                    _chain_reason = (
                                        f"{gave_up_text(len(retry_paths), effective_max)} "
                                        "Check the Files panel for the affected paths."
                                    )
                                else:
                                    _chain_outcome = "completed"
                                    # Rows stop at the per-outcome cap; the head's own tally doesn't. A file past the
                                    # cap has no row, so no retry ran it: it is still as the head's run left it.
                                    _head_tally = _chain_parent.progress.outcome or {}
                                    _row_cap = job_manager._FILE_RESULTS_PER_OUTCOME_CAP
                                    _chain_reason = chain_leftover_warning(
                                        len(not_found_on_disk)
                                        + max(0, _head_tally.get("skipped_file_not_found", 0) - _row_cap),
                                        chain_failed + max(0, _head_tally.get("failed", 0) - _row_cap),
                                        chain_partly + max(0, _head_tally.get("partly_failed", 0) - _row_cap),
                                    )

                                # Refresh the chain head's publishers snapshot
                                # from the parent's JSONL. Walks every attempt
                                # (not just the latest) and picks the BEST
                                # status per (server, path), so a retry's "already existed" doesn't replace the
                                # "published" of the attempt that made the preview.
                                _chain_publishers = None
                                _chapter_rows_truncated = False
                                try:
                                    from .orchestrator import merge_chain_publishers_best_per_path

                                    _chain_file_results = list(
                                        job_manager.get_file_results(_chain_parent_id, dedup_by_path=False)
                                    )
                                    _chapter_rows_truncated = any(
                                        row.get("outcome") == "truncated:chapter_incomplete"
                                        for row in _chain_file_results
                                    )
                                    _chain_publishers = (
                                        merge_chain_publishers_best_per_path(_chain_file_results) or None
                                    )
                                except Exception as exc:
                                    logger.debug(
                                        "Could not aggregate publishers for chain {}: {}: {}",
                                        _chain_parent_id,
                                        type(exc).__name__,
                                        exc,
                                    )

                                chapter_warning = chapter_completion_warning(
                                    _chain_publishers,
                                    include_pending=not bool(retry_paths),
                                    truncated=_chapter_rows_truncated,
                                )
                                if chapter_warning:
                                    _chain_reason = " ".join(part for part in (_chain_reason, chapter_warning) if part)

                                try:
                                    job_manager.upsert_retry_chain_job(
                                        basename=(_chain_parent.library_name or ""),
                                        attempt=retry_attempt,
                                        max_attempts=effective_max,
                                        next_run_at=None,
                                        wait_seconds=None,
                                        outcome=_chain_outcome,
                                        originating_job_id=_chain_parent_id,
                                        reason=_chain_reason,
                                        source=(_chain_parent.config or {}).get("source"),
                                        publishers=_chain_publishers,
                                        successes=max(chain_successes, count_successes(_chain_parent.progress.outcome)),
                                    )
                                except Exception as exc:
                                    # WARNING (not DEBUG): a terminal-state
                                    # upsert failure leaves the chain head
                                    # stuck PENDING/RUNNING forever even
                                    # though no further retries will fire.
                                    logger.warning(
                                        "upsert_retry_chain_job({}) failed for parent {}: {}: {}",
                                        _chain_outcome,
                                        _chain_parent_id,
                                        type(exc).__name__,
                                        exc,
                                    )

                    if status_value == "cancelled":
                        job_manager.add_log(job_id, "WARNING - Job cancelled by user")
                        job_manager.cancel_job(job_id)
                    else:
                        error_parts = []

                        if failures:
                            job_manager.add_log(
                                job_id,
                                f"WARNING - {len(failures)} file(s) failed during processing",
                            )
                            for i, f in enumerate(failures, 1):
                                wt = f"[{f['worker_type']}] " if f.get("worker_type") else ""
                                job_manager.add_log(
                                    job_id,
                                    f"ERROR - {i}. {wt}exit={f['exit_code']} | {f['reason']} | {f['file']}",
                                )

                        # Not logged clause by clause: the joined summary below is the job log's one line for them.
                        error_parts.extend(
                            file_problem_clauses(
                                len(failures), outcome, retry_scheduled=bool(spawned_retry_id and stale_inputs)
                            )
                        )

                        if outside_paths:
                            error_parts.append(f"{len(outside_paths)} path(s) outside the media folder")

                        chapter_warning = chapter_completion_warning(
                            current_job.publishers if current_job else None,
                            include_pending=not bool(spawned_retry_id),
                        )
                        if chapter_warning:
                            error_parts.append(chapter_warning)

                        if spawned_retry_id:
                            error_parts.append(f"{len(retry_paths)} path(s) sent for retry")
                            # Only this key: replacing the config from the snapshot read above could put back a key
                            # another thread changed since.
                            job_manager.merge_job_config(
                                job_id,
                                {
                                    "resolution_summary": {
                                        "total": total_paths,
                                        "resolved": resolved_count,
                                        "unresolved": len(unresolved_paths),
                                        "not_found_on_disk": len(not_found_on_disk),
                                        "retry_job_ids": [spawned_retry_id],
                                    }
                                },
                            )
                        elif unresolved_paths:
                            if is_retry:
                                error_parts.append(f"Could not find on any server after {effective_max} attempt(s)")
                            else:
                                error_parts.append(f"{len(unresolved_paths)} item(s) not found on any server")

                        # A server a scan couldn't list is worth saying whatever else the job reports.
                        enumeration_warning = result.warning
                        if error_parts and enumeration_warning:
                            error_parts.append(enumeration_warning)

                        if error_parts:
                            if total_paths > 0 and resolved_count < total_paths:
                                error_msg = f"{resolved_count}/{total_paths} processed; " + join_error_clauses(
                                    error_parts
                                )
                            else:
                                error_msg = join_error_clauses(error_parts)
                            job_manager.add_log(job_id, f"WARNING - {error_msg}")
                            classification = classify_job_completion(
                                failures=failures,
                                outcome=outcome,
                                is_retry=is_retry,
                                retry_paths=retry_paths,
                                spawned_retry_id=spawned_retry_id,
                                total_paths=total_paths,
                                resolved_count=resolved_count,
                            )
                            if classification == "error":
                                job_manager.complete_job(job_id, error=error_msg)
                            else:
                                job_manager.complete_job(job_id, warning=error_msg)
                        else:
                            # files that ended in skipped_not_indexed get an
                            # amber badge, not a green "Completed". A job that
                            # queued a retry never gets here (its error_parts
                            # name the retry), so these files get no retry
                            # from this job: say so instead of promising one.
                            not_indexed_count = outcome.get("skipped_not_indexed", 0)
                            if not_indexed_count > 0:
                                msg = not_indexed_message(
                                    not_indexed_count,
                                    is_retry=is_retry,
                                    retry_attempt=retry_attempt,
                                    effective_max=effective_max,
                                )
                                if enumeration_warning:
                                    msg = join_error_clauses([msg, enumeration_warning])
                                job_manager.add_log(job_id, f"WARNING - {msg}")
                                job_manager.complete_job(job_id, warning=msg)
                            elif is_retry:
                                _level, _msg = retry_completion_message(
                                    retry_paths=retry_paths,
                                    spawned_retry_id=spawned_retry_id,
                                    pending_by_server=pending_by_server,
                                    effective_max=effective_max,
                                    wait_reasons_by_server=wait_reasons_by_server,
                                )
                                job_manager.add_log(job_id, f"{_level} - {_msg}")
                                if _level == "WARNING":
                                    job_manager.complete_job(job_id, warning=_msg)
                                else:
                                    job_manager.complete_job(job_id)
                            else:
                                # ``result.warning`` flows up from
                                # ``run_processing`` when the multi-server
                                # full-scan path collected enumeration
                                # warnings (e.g. Jellyfin /Items timed
                                # out and the library was skipped).
                                # Without this
                                # branch a failed enumeration ended as
                                # plain green "completed", misleading
                                # the user into thinking nothing went
                                # wrong despite zero items processed.
                                if enumeration_warning:
                                    job_manager.add_log(job_id, f"WARNING - {enumeration_warning}")
                                    job_manager.complete_job(job_id, warning=enumeration_warning)
                                else:
                                    job_manager.add_log(job_id, "INFO - Job completed successfully")
                                    job_manager.complete_job(job_id)
            finally:
                # Release the per-job failure bucket before the scope exits
                # so the dict entry doesn't linger after the job ends.
                clear_failures()
                _job_scope.close()
                settled_job = job_manager.get_job(job_id)
                if settled_job and settled_job.status in TERMINAL_STATUSES:
                    job_manager.clear_pause_flag(job_id)
                    job_manager.clear_cancellation_flag(job_id)
                job_manager.clear_active_worker_pool(job_id)
                if not job_manager.get_running_jobs():
                    job_manager.clear_worker_statuses()

        except JobParked:
            return True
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
            # A run that never reached the dispatcher (early failure, nothing to dispatch) still holds its start-up
            # slot; release_slot is a no-op once ``_on_dispatch_start`` has given it back.
            _give_back_slot()
            if job_manager is not None:
                settle_ended_retry_chain(job_manager, job_id)
            set_file_result_callback(None, job_id=job_id)
            from .worker import unregister_job_thread

            unregister_job_thread()
            if log_handler_id is not None:
                remove_job_log(
                    log_handler_id, lambda: logger.opt(exception=True).debug("Could not remove job log handler")
                )

    def run_job() -> Callable[[], None] | None:
        nonlocal config_overrides
        while run_job_once():
            current = get_job_manager().get_job(job_id)
            if current is None or current.status != JobStatus.PENDING:
                break
            config_overrides = {
                key: value for key, value in (current.config or {}).items() if key not in RUNNER_STATE_CONFIG_KEYS
            }
        return partial(restart_if_resume_was_missed, job_id, start_preview_job_async) if skipped_for_pause else None

    start_job_thread(get_job_manager(), job_id, run_job, name=f"run_job_previews_{job_id}", last_seen=queued)
