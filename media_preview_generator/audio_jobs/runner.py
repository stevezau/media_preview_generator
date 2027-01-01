"""The shared audio job runner: runs one job of an audio kind (``kind.AudioJobKind``) through the dispatcher, worker
pool, job gate, pause and cancel, and keeps its retry chain."""

from __future__ import annotations

import os
import threading
from collections import Counter
from collections.abc import Callable
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any, cast

from loguru import logger

from ..config import load_config
from ..job_kinds import PARTLY_FAILED, ItemOutcome, KindHandlers
from ..jobs.admission import start_job_thread
from ..jobs.dispatcher import get_or_create_dispatcher
from ..jobs.file_results import set_file_result_callback
from ..jobs.group_runtime import (
    build_selected_gpus,
    fit_pool_to_settings,
    runtime_capacity,
    wait_for_capacity,
)
from ..jobs.job_files import build_items
from ..jobs.ledger import delete_ledger
from ..jobs.lifecycle import (
    FILES_SEALED,
    RETRY_WITHOUT_FILES,
    WEBHOOK_FILES,
    RetryStart,
    SlotWait,
    add_job_log,
    attempt_of,
    give_back_slot_and_flags,
    has_ended,
    hold_pause_from_before_restart,
    job_freeze_check,
    job_or_chain_cancelled,
    remove_job_log,
    restart_if_resume_was_missed,
    retry_chain_is_over,
    seal_if_due,
    server_pin,
    set_chain_state,
    start_one_retry,
    take_start_slot,
    wait_for_retry_time,
    wait_for_tracker,
    worker_cards,
)
from ..jobs.orchestrator import build_multi_server_registry, fold_publisher_rows_into_aggregate
from ..jobs.parking import JobParked, park_if_unavailable
from ..jobs.sources import sent_by_a_sender
from ..jobs.worker import JOB_LOG_SKIP, register_job_thread, unregister_job_thread
from ..markers.job_log import display_name, titled, write_line
from ..markers.locks import KeyedLocks
from ..processing.failures import clear_failures, failure_scope
from ..processing.file_waits import another_job_wait, holder_paused, holding
from ..processing.retry_queue import retry_policy, scaled_backoff_delay
from ..processing.types import ProcessableItem
from ..results_versions import registry as results_registry
from ..scan_filters import pick_filter_config
from ..shutdown import is_shutting_down
from ..utils import redact_secrets, redacted_traceback
from ..web.job_gate import format_wait_message, get_job_gate, release_slot
from ..web.job_models import RUNNER_STATE_CONFIG_KEYS, TERMINAL_STATUSES, Job, JobStatus
from ..web.jobs import get_job_manager
from ..web.settings_manager import get_settings_manager
from . import chain
from .deleted_sources import confirmed_deleted_paths
from .follow_ups import WEBHOOK_JOIN_LOCK
from .inputs import load_file_input
from .kind import FAILED, FILE_NOT_FOUND, AudioJobKind, read_source, trusts_server_hash
from .ledger import CompletionLedger

# Jobs whose thread stopped for Pause all, until it has given up its in-flight claim.
_stopped_for_pause: set[str] = set()

# Read-only lookups share the dispatcher's checking threads with preview checks: half of them at most.
CHECK_SHARE = 0.5

# The files being analysed now, by (kind, path).
_ANALYSING = KeyedLocks()
# Files finished, by kind, across every job. A job that sees another job's count move reads Plex and this app's records
# again, so it never analyses a file on what it read before that job wrote.
_finished: Counter[str] = Counter()
_finished_lock = threading.Lock()


def _analysing_key(kind: str, path: str) -> tuple[str, str]:
    return kind, os.path.normpath(path)


def _held_by_another_job(kind: str, path: str) -> bool:
    """Whether a job of ``kind`` is analysing the file now, so it mustn't be checked: that job is part way through it,
    and a check of what it has written so far can take its new values for Plex's own (a Redo job would then drop that
    job's record)."""
    return _ANALYSING.is_held(_analysing_key(kind, path))


# The progress fields a retry chain's head keeps from its own run.
HEAD_COUNT_KEYS = ("percent", "processed_items", "total_items")


class _JobError(Exception):
    """A known failure of a job, whose message is written for the user and shown as it is."""


class _RetryNotQueuedError(Exception):
    """A retry was due but couldn't be queued; the message says why."""


def _log_failure(what: str, exc: Exception) -> str:
    """Log that ``what`` failed, with the traceback in the app's log only.

    Returns:
        Why, for the job to show. Secrets are masked: exception text can carry a server URL with its token.
    """
    if isinstance(exc, _JobError):
        reason = redact_secrets(str(exc))
        logger.error("{}: {}", what, reason)
        return reason
    reason = redact_secrets(f"{type(exc).__name__}: {exc}")
    logger.error("{}: {}", what, reason)
    logger.bind(**{JOB_LOG_SKIP: True}).error("Traceback of: {}\n{}", what, redacted_traceback(exc))
    return reason


def audio_handlers(
    ctx: Any,
    spec: AudioJobKind,
    *,
    check: Callable[..., ItemOutcome | None],
    process: Callable[..., ItemOutcome],
    outcome_keys: tuple[str, ...],
    check_label: str,
    check_worker_label: str,
    active_files_callback: Callable[[str, bool], None] | None = None,
    completion_ledger: CompletionLedger | None = None,
) -> KindHandlers:
    """The dispatcher handlers of an audio kind: its check and process stages, each reporting the file as active and
    saving its outcome in the job's ledger.

    A file another job of this kind is analysing raises ``FileMustWait`` from the process stage, so no worker is
    held; once it is free, the check stage usually finds it ``up_to_date``. While that job is stopped where it is
    (``ctx.freeze_check``, which also stops its FFmpeg), either stage ends the file as ``spec.skipped`` instead: the
    wait could last until the schedule's next start.

    A job calls ``ctx.forget_cached_reads`` before the first file it checks or analyses, and again whenever another job
    of its kind has finished one since it last looked.
    """
    kind = spec.kind
    waited: set[str] = set()
    left: set[str] = set()
    own = 0
    # None: the first look always drops, as a resumed job's restore filled the caches before these handlers existed.
    others_seen: int | None = None
    # Held over the drop too, so no other thread of the job goes on with what is still being dropped.
    fresh_lock = threading.Lock()

    def read_fresh_after_other_jobs() -> None:
        nonlocal others_seen
        with fresh_lock:
            with _finished_lock:
                others = _finished[kind] - own
            if others != others_seen:
                others_seen = others
                ctx.forget_cached_reads()

    def say(path: str, text: str) -> None:
        write_line(titled(display_name(path), text))

    def call(item: ProcessableItem, fn: Callable, **kwargs) -> ItemOutcome | None:
        path = item.canonical_path
        if active_files_callback:
            active_files_callback(path, True)
        try:
            before = read_source(item.canonical_path) if completion_ledger is not None else None
            result = fn(item, ctx=ctx, **kwargs)
            if completion_ledger is not None and result is not None:
                completion_ledger.record(item, result, before)
            return result
        finally:
            if active_files_callback:
                active_files_callback(path, False)

    def leave_to_paused_job(item: ProcessableItem) -> ItemOutcome:
        path = item.canonical_path
        waited.discard(path)
        if path not in left:
            left.add(path)
            say(
                path,
                "another job is analysing this file and is paused. This job leaves the file to it. "
                "Run this job again later if the file still needs it",
            )
        result = ItemOutcome(spec.skipped, "Another job is analysing this file and is paused")
        # In the ledger so a retry's recount has this file's latest outcome; a resume still checks it again.
        if completion_ledger is not None:
            completion_ledger.record(item, result, read_source(path))
        return result

    def check_stage(item: ProcessableItem, *, cancel_check: Callable[[], bool] | None = None) -> ItemOutcome | None:
        path = item.canonical_path
        # Before the look at the file's lock: this can wait on another thread's drop, and a job can take the file then.
        read_fresh_after_other_jobs()
        if _held_by_another_job(kind, path):
            # A paused holder keeps its worker, so this file mustn't need one to be given up.
            if holder_paused(_analysing_key(kind, path)):
                return leave_to_paused_job(item)
            return None  # the file goes to a worker and waits there
        result = call(item, check)
        if path in waited and result is not None and result.outcome_key == spec.up_to_date:
            waited.discard(path)
            say(path, "the other job analysed it, so there is nothing left to do")
        return result

    def process_stage(item: ProcessableItem, **kwargs) -> ItemOutcome | None:
        nonlocal own
        path = item.canonical_path
        key = _analysing_key(kind, path)
        # Held around ``call``, so the ledger has the outcome before a waiting job looks again.
        with _ANALYSING.try_hold(key, 0) as free:
            if free:
                with holding(key, ctx.freeze_check):
                    read_fresh_after_other_jobs()
                    try:
                        return call(item, process, **kwargs)
                    finally:
                        with _finished_lock:
                            _finished[kind] += 1
                            own += 1
        if holder_paused(key):
            return leave_to_paused_job(item)
        if path not in waited:
            waited.add(path)
            say(
                path,
                "another job is analysing this file. This job checks it again when that one is done; "
                "the worker takes other files meanwhile",
            )
        raise another_job_wait(key, lambda: _ANALYSING.is_held(key))

    return KindHandlers(
        check_fn=check_stage,
        process_fn=cast(Callable[..., ItemOutcome], process_stage),
        outcome_keys=outcome_keys,
        check_label=check_label,
        check_worker_label=check_worker_label,
        check_share=CHECK_SHARE,
    )


def _seal_files(jm, job_id: str, cfg: dict) -> dict:
    """A webhook's job's files as of now: files later webhooks report join it until this seal (``markers.triggers``)."""
    with WEBHOOK_JOIN_LOCK:
        jm.merge_job_config(job_id, {FILES_SEALED: True})
        latest = jm.get_job(job_id)
        paths = ((latest.config if latest is not None else None) or {}).get("file_paths") or cfg.get("file_paths")
    return {**cfg, "file_paths": list(paths or []), FILES_SEALED: True}


def _cancel_before_start(jm, job_id: str, waiting: str) -> None:
    """End a job cancelled before it started, with what it was ``waiting`` for in its log."""
    jm.add_log(job_id, f"WARNING - Job cancelled while {waiting}")
    jm.cancel_job(job_id)


def _select_files(
    completion_ledger: CompletionLedger,
    cfg: dict,
    *,
    registry: Any,
    cancel_check: Callable[[], bool],
    progress_callback: Callable[..., None],
    spec: AudioJobKind,
) -> tuple[list[ProcessableItem], list[str], dict[str, str]]:
    """The job's files: the ones it listed before, else listed now and saved for a resume.

    Returns:
        The files, the listing's warnings, and canonical path -> the path the sender gave.
    """
    selection = completion_ledger.selection()
    if selection is not None:
        return selection
    items, warnings, sender_paths = build_items(
        cfg,
        registry=registry,
        cancel_check=cancel_check,
        progress_callback=progress_callback,
        enabled=spec.enabled,
        libraries=spec.libraries,
        label=spec.label,
        sort_by=cfg.get("sort_by"),
    )
    if not cancel_check():
        completion_ledger.save_selection(items, warnings, sender_paths)
    return items, warnings, sender_paths


def _restore_progress(
    jm,
    job_id: str,
    completion_ledger: CompletionLedger,
    items: list[ProcessableItem],
    *,
    ctx: Any,
    spec: AudioJobKind,
    slot: dict,
    cancel_check: Callable[[], bool],
    held_by_pause: Callable[[], bool],
) -> tuple[list[ProcessableItem], dict]:
    """Check which files the job had already finished.

    Returns:
        The files still to do, and the counts and publisher rows carried over.
    """
    noun = spec.noun.capitalize()
    capacity_lock = threading.Lock()

    def validate_saved(item: ProcessableItem) -> ItemOutcome | None:
        if cancel_check():
            raise InterruptedError(f"{noun} resume cancelled")
        # Called from several threads; one at a time releases the slot and waits, the rest queue behind it.
        with capacity_lock:
            if held_by_pause() or not runtime_capacity(spec.kind)["open"]:
                # A wait here can last hours (a pause, closed worker hours); holding a start-up slot
                # through it would stall every other job's start-up.
                release_slot(slot, get_job_gate())
                if not wait_for_capacity(jm, job_id, spec.kind, cancel_check, held_by_pause):
                    raise InterruptedError(f"{noun} resume cancelled")
        if _held_by_another_job(spec.kind, item.canonical_path):
            return None  # not carried over: the job checks it like any other file
        return spec.check_item(item, ctx=ctx)

    def report_restore_progress(restored: int, total: int) -> None:
        jm.update_progress(job_id, current_item=f"Validating saved {spec.noun} progress… {restored}/{total}")

    return completion_ledger.restore(
        items, check=validate_saved, cancel_check=cancel_check, progress=report_restore_progress
    )


@dataclass
class _Retries:
    """The files of a pass that need another attempt.

    Attributes:
        files: Their canonical paths.
        previous: Sender path -> how the file ended.
        waits: Sender path -> the servers it waited on, empty when it was missing on disk.
    """

    files: list[str] = field(default_factory=list)
    previous: dict[str, dict] = field(default_factory=dict)
    waits: dict[str, list[str]] = field(default_factory=dict)


def _file_result_recorder(
    jm,
    job_id: str,
    cfg: dict,
    sender_paths: dict[str, str],
    retries: _Retries,
    *,
    chain_head: str | None,
    retry_missing: bool,
    spec: AudioJobKind,
) -> Callable[..., None]:
    """The per-file result callback of a pass: writes the file's rows and notes it in ``retries`` if it needs one."""
    noun = spec.noun.capitalize()
    retry_lock = threading.Lock()

    def on_file_result(file_path, outcome, reason, worker, servers=None):
        if outcome in (FAILED, PARTLY_FAILED):
            logger.warning("{} of {} failed: {}", noun, display_name(file_path), reason)
        sender_key = sender_paths.get(file_path, file_path)
        original = cfg.get("retry_baseline", {}).get("files", {}).get(sender_key, {})
        waited_on = _servers_waited_on(servers, spec)
        if waited_on or outcome in (spec.not_in_library, spec.waiting) or (outcome == FILE_NOT_FOUND and retry_missing):
            retries.files.append(file_path)
            if not waited_on and outcome != FILE_NOT_FOUND:
                waited_on = ["Plex"]
            with retry_lock:
                retries.previous[sender_key] = chain.previous_result(original.get("file", file_path), outcome, servers)
                retries.waits[sender_key] = waited_on
        jm.record_file_result(
            chain_head or job_id,
            original.get("file", file_path),
            outcome,
            reason,
            worker,
            servers=servers,
            server_messages=True,
            uncapped=bool(chain_head),
        )
        if chain_head:
            jm.record_file_result(
                job_id,
                original.get("file", file_path),
                outcome,
                reason,
                worker,
                servers=servers,
                server_messages=True,
                uncapped=True,
            )

    return on_file_result


def _retry_and_finish(
    jm,
    job,
    cfg: dict,
    outcome: dict[str, int],
    warnings: list[str],
    retries: _Retries,
    *,
    chain_head: str | None,
    sender_paths: dict[str, str],
    retry_missing: bool,
    completion_ledger: CompletionLedger,
    spec: AudioJobKind,
) -> None:
    """Queue the retry a finished pass owes, then finish the job and, when nothing more is queued, its chain."""
    job_id = job.id
    retried = False
    gave_up_after = None
    if retries.files:
        try:
            retried = bool(
                _queue_retry(job, cfg, retries.files, sender_paths, retries.previous, spec=spec, waits=retries.waits)
            )
            if not retried:
                gave_up_after = int(cfg.get("retry_attempt") or 0) or None
        except _RetryNotQueuedError as exc:
            warnings = [*warnings, str(exc)]
    missing_not_queued = 0 if retry_missing else outcome.get(FILE_NOT_FOUND, 0)
    _finish(
        jm,
        job_id,
        outcome,
        warnings,
        retry_queued=retried,
        unretried=missing_not_queued,
        spec=spec,
        gave_up_after=gave_up_after,
    )
    if chain_head and not retried:
        _finish_chain(
            jm,
            chain_head,
            cfg,
            warnings,
            attempt_id=job_id,
            completion_ledger=completion_ledger,
            spec=spec,
            gave_up_after=gave_up_after,
        )


def _tear_down_kind_pass(
    jm,
    job,
    slot: dict,
    completion_ledger: CompletionLedger | None,
    *,
    chain_head: str | None,
    handler_id: int | None,
    spec: AudioJobKind,
) -> None:
    """Give back what a pass may still hold, however it ended."""
    job_id = job.id
    if completion_ledger is not None:
        completion_ledger.close()
        # Only a job that can still resume needs its ledger; a stop leaves the job RUNNING for revival.
        if job.status in TERMINAL_STATUSES:
            try:
                delete_ledger(jm.config_dir, job_id)
            except OSError as exc:
                logger.warning("Couldn't remove {} continuation for {}: {}", spec.noun, job_id, exc)
    if chain_head and job.status is JobStatus.CANCELLED:
        jm.cancel_job(chain_head)
    give_back_slot_and_flags(jm, job_id, slot)
    try:
        if not jm.get_running_jobs():
            jm.clear_worker_statuses()
    except Exception as exc:
        logger.debug("Couldn't clear worker statuses after {}: {}", job_id, exc)
    unregister_job_thread()
    if handler_id is not None:
        remove_job_log(handler_id, lambda: logger.debug("Couldn't remove the job log handler for {}", job_id))


def _submit_files(
    dispatcher: Any,
    job_id: str,
    items: list[ProcessableItem],
    *,
    config: Any,
    registry: Any,
    callbacks: dict[str, Callable[..., Any]],
    priority: Callable[[], int],
    spec: AudioJobKind,
    handlers: KindHandlers,
    carried_state: dict,
    slot: dict,
) -> Any:
    """Hand the files to the dispatcher, which ends the job's start-up: the slot goes back.

    Returns:
        The job's tracker.
    """
    tracker = dispatcher.submit_items(
        job_id=job_id,
        items=items,
        config=config,
        registry=registry,
        library_name="",
        callbacks=callbacks,
        priority=priority(),
        kind=spec.kind,
        handlers=handlers,
        carried_state=carried_state,
    )
    release_slot(slot, get_job_gate())
    # A priority changed before the tracker was registered found nothing to update.
    current = priority()
    if tracker.priority != current:
        dispatcher.update_job_priority(job_id, current)
    return tracker


def _fail_kind_job(
    jm,
    job_id: str,
    exc: Exception,
    *,
    dispatcher: Any,
    cfg: dict,
    chain_head: str | None,
    completion_ledger: CompletionLedger | None,
    spec: AudioJobKind,
) -> None:
    """Stop what is left of a job that raised, and mark it (and its chain) failed with why."""
    detail = _log_failure(f"{spec.noun.capitalize()} job {job_id} failed", exc)
    if dispatcher is not None:
        try:
            dispatcher.cancel_job(job_id)
        except Exception as cancel_exc:
            logger.warning("Couldn't stop the remaining files of {} job {}: {}", spec.noun, job_id, cancel_exc)
    try:
        jm.complete_job(job_id, error=detail)
        if chain_head:
            _finish_chain(
                jm, chain_head, cfg, [detail], attempt_id=job_id, completion_ledger=completion_ledger, spec=spec
            )
    except Exception as complete_exc:
        logger.warning("Couldn't mark {} job {} failed: {}", spec.noun, job_id, complete_exc)


def _wait_for_kind_slot(
    jm,
    job,
    cfg: dict,
    *,
    spec: AudioJobKind,
    slot: dict,
    cancel_check: Callable[[], bool],
    held_by_pause: Callable[[], bool],
    mirror: Callable[..., None] | None,
) -> bool:
    """Wait for the job's start-up slot, sealing a webhook's files once it may start.

    Returns:
        False when the job was cancelled while waiting.
    """
    job_id = job.id
    chain_head = cfg.get("parent_job_id")
    head_shows: int | None = None

    def on_wait(active: int) -> None:
        nonlocal head_shows
        jm.update_progress(job_id, current_item=format_wait_message(active))
        jm.note_slot_wait(job_id)
        # Called every second, and each chain state is saved and announced: only a changed count is worth one.
        if chain_head and head_shows != active:
            head_shows = active
            set_chain_state(jm, chain_head, "queued_for_slot", **attempt_of(cfg), wait_active=active)

    def forget_shown_head() -> None:
        nonlocal head_shows
        head_shows = None  # waiting for open workers may have put its own text on the visible job

    while True:
        taken = take_start_slot(
            jm,
            job_id,
            spec.kind,
            slot,
            priority=lambda: job.priority,
            cancel_check=cancel_check,
            held_by_pause=held_by_pause,
            on_wait=on_wait,
            before_gate=forget_shown_head,
        )
        if taken is not SlotWait.TAKEN:
            return False
        if not cfg.get(WEBHOOK_FILES) or seal_if_due(jm, job_id, WEBHOOK_JOIN_LOCK):
            return True
        # A file joined while this job waited for its slot and moved its start: give the slot back and wait.
        release_slot(slot, get_job_gate())
        if not wait_for_retry_time(job_id, cfg, cancel_check, mirror=mirror):
            return False


def run_kind_job(job_id: str, spec: AudioJobKind) -> None:
    """Run or resume one job of the kind, releasing each parked pass's queues and registry."""
    while _run_kind_pass(job_id, spec):
        pass


def _run_kind_pass(job_id: str, spec: AudioJobKind) -> bool | None:
    """Run one job of the kind to completion (on its own thread)."""
    noun = spec.noun.capitalize()
    jm = get_job_manager()
    job = jm.get_job(job_id)
    if job is None or has_ended(job) or (job.config or {}).get("is_retry_chain"):
        return None
    settings = get_settings_manager()
    if settings.processing_paused:
        logger.info("{} job {} not started: processing is paused; job stays pending", noun, job_id)
        jm.stop_countdown(job_id)
        _stopped_for_pause.add(job_id)
        return None
    handler_id: int | None = None
    # Held from the gate until the files are submitted to the dispatcher (or the job ends first).
    slot = {"held": False}
    cfg = dict(job.config or {})
    chain_head = cfg.get("parent_job_id")

    def cancel_check() -> bool:
        return job_or_chain_cancelled(jm, job_id, chain_head)

    def held_by_pause() -> bool:
        return jm.is_pause_requested(job_id) or get_settings_manager().processing_paused

    def write_head(**kwargs) -> None:
        # The head counted its own files before it could queue a retry, whose "1 of 1" would replace that total.
        if chain_head:
            own = {key: value for key, value in kwargs.items() if key not in HEAD_COUNT_KEYS}
            jm.update_progress(chain_head, **own)

    def progress_callback(current, total, message, percent_override=None):
        percent = percent_override if percent_override is not None else (current / total * 100 if total else 0)
        counts = {"percent": percent, "processed_items": current, "total_items": total, "current_item": message}
        jm.update_progress(job_id, **counts)
        if chain_head:
            write_head(**counts)

    def active_files_callback(path: str, started: bool) -> None:
        activity: dict[str, Any] = {"file_started" if started else "file_finished": path}
        jm.update_progress(job_id, **activity)
        if chain_head:
            jm.update_progress(chain_head, **activity)

    dispatcher = None
    completion_ledger = None
    register_job_thread(job_id)
    try:
        handler_id = add_job_log(jm, job_id, str(settings.get("log_level", "INFO")))
        jm.update_progress(job_id, current_files=[])
        if chain_head:
            jm.update_progress(chain_head, current_files=[])
        with failure_scope(job_id):
            try:
                cfg = load_file_input(jm.config_dir, cfg)
                # Saved without its files it would list every library.
                if cfg.get("is_retry") and not cfg.get("file_paths") and not cfg.get("parked_checkpoint"):
                    raise _JobError(RETRY_WITHOUT_FILES)
                if not wait_for_retry_time(job_id, cfg, cancel_check, mirror=write_head if chain_head else None):
                    _cancel_before_start(jm, job_id, "waiting to start")
                    return None
                if job.paused and not hold_pause_from_before_restart(job_id, cancel_check):
                    _cancel_before_start(jm, job_id, "paused")
                    return None
                if not _wait_for_kind_slot(
                    jm,
                    job,
                    cfg,
                    spec=spec,
                    slot=slot,
                    cancel_check=cancel_check,
                    held_by_pause=held_by_pause,
                    mirror=write_head if chain_head else None,
                ):
                    _cancel_before_start(jm, job_id, "waiting to start")
                    return None
                with logger.contextualize(**{JOB_LOG_SKIP: True}):
                    if cfg.get("parked_checkpoint") or (job.config or {}).get("resource_wait"):
                        jm.resume_parked_job(job_id)
                    else:
                        jm.start_job(job_id)
                if chain_head:
                    set_chain_state(jm, chain_head, "running", **attempt_of(cfg))
                if cfg.get(WEBHOOK_FILES):
                    cfg = _seal_files(jm, job_id, cfg)
                config = load_config()
                config.server_id_filter = server_pin(cfg)
                registry = build_multi_server_registry()
                if registry is None:
                    raise _JobError("Couldn't load the media servers configuration")
                completion_ledger = CompletionLedger(
                    jm.config_dir, job_id, success=spec.success_keys, up_to_date=spec.up_to_date
                )
                items, warnings, sender_paths = _select_files(
                    completion_ledger,
                    cfg,
                    registry=registry,
                    cancel_check=cancel_check,
                    progress_callback=progress_callback,
                    spec=spec,
                )
                cfg["retry_sender_paths"] = {**cfg.get("retry_sender_paths", {}), **sender_paths}
                if cancel_check():
                    jm.cancel_job(job_id)
                    return None
                logger.info("{}: {} files to check", spec.label, len(items))
                if not items:
                    _finish(jm, job_id, {}, ["No files to check.", *warnings], spec=spec)
                    if chain_head:
                        _finish_chain(jm, chain_head, cfg, warnings, attempt_id=job_id, spec=spec)
                    return None
                kind_ffmpeg = spec.pick_ffmpeg(config.ffmpeg_path)
                logger.info("{}: using {}", spec.label, kind_ffmpeg)
                ctx = spec.make_context(
                    registry=registry,
                    ffmpeg=kind_ffmpeg,
                    freeze_check=job_freeze_check(jm, job_id),
                    server_id=server_pin(cfg),
                    trust_server_hash=trusts_server_hash(cfg),
                    redo_older=bool(cfg.get("redo_older")),
                    deleted_paths=confirmed_deleted_paths(jm.get_all_jobs(), registry, server_pin(cfg)),
                )

                items, carried_state = _restore_progress(
                    jm,
                    job_id,
                    completion_ledger,
                    items,
                    ctx=ctx,
                    spec=spec,
                    slot=slot,
                    cancel_check=cancel_check,
                    held_by_pause=held_by_pause,
                )
                if cancel_check():
                    jm.cancel_job(job_id)
                    return None
                _restore_file_history(jm, job_id, chain_head, cfg, completion_ledger)
                jm.set_publishers(job_id, list(carried_state["publishers_aggregate"].values()))
                jm.set_job_outcome(job_id, carried_state["outcome_counts"])
                restored = carried_state["successful"]
                total = len(items) + restored
                progress_callback(restored, total, f"Resuming {spec.noun}: {restored}/{total} already completed")
                if restored:
                    logger.info("{}: resumed with {} done and {} left", spec.label, restored, len(items))
                if not items:
                    _finish(jm, job_id, carried_state["outcome_counts"], warnings, spec=spec)
                    if chain_head:
                        _finish_chain(
                            jm,
                            chain_head,
                            cfg,
                            warnings,
                            attempt_id=job_id,
                            completion_ledger=completion_ledger,
                            spec=spec,
                        )
                    return None
                # A sender's files (a webhook, its retries) can reach the disk after the job starts; a listing's won't.
                retry_missing = bool(cfg.get("file_paths")) and sent_by_a_sender(cfg.get("source"))
                retries = _Retries()
                on_file_result = _file_result_recorder(
                    jm,
                    job_id,
                    cfg,
                    sender_paths,
                    retries,
                    chain_head=chain_head,
                    retry_missing=retry_missing,
                    spec=spec,
                )

                set_file_result_callback(on_file_result, job_id=job_id)
                dispatcher = get_or_create_dispatcher(config, build_selected_gpus(settings))
                jm.set_active_worker_pool(job_id, dispatcher.worker_pool)
                # A count saved, or a GPU found, while no pool was registered had nothing to resize.
                fit_pool_to_settings(dispatcher.worker_pool, settings, config)
                tracker = _submit_files(
                    dispatcher,
                    job_id,
                    items,
                    config=config,
                    registry=registry,
                    callbacks={
                        "progress_callback": progress_callback,
                        "worker_callback": worker_cards(jm),
                        "cancel_check": cancel_check,
                        "pause_check": held_by_pause,
                    },
                    priority=lambda: job.priority,
                    spec=spec,
                    handlers=spec.handlers(
                        ctx, active_files_callback=active_files_callback, completion_ledger=completion_ledger
                    ),
                    carried_state=carried_state,
                    slot=slot,
                )

                def park_check() -> None:
                    # The completion ledger restores a parked job; its checkpoint only marks it as parked.
                    park_if_unavailable(dispatcher, tracker, jm, job_id, spec.kind, dict)

                wait_for_tracker(tracker, cancel_check=cancel_check, park_check=park_check)
                result = tracker.get_result()
                if completion_ledger.error:
                    raise _JobError(completion_ledger.error)
                outcome = dict(result["outcome"])
                jm.set_job_outcome(job_id, outcome)
                if result["cancelled"] or cancel_check():
                    jm.cancel_job(job_id)
                    return None
                if chain_head:
                    _recount_chain(jm, chain_head, cfg, job_id, completion_ledger=completion_ledger)
                # A stop kills this run's files: no retry is queued and nothing is finished. The attempt stays
                # RUNNING and the next start revives it and settles the chain.
                # A failed file counts too: the stop's own kill makes FFmpeg fail, so it is unfinished work.
                if is_shutting_down() and (retries.files or outcome.get(FAILED, 0) or outcome.get(PARTLY_FAILED, 0)):
                    jm.leave_for_revive(job_id)
                    return None
                _retry_and_finish(
                    jm,
                    job,
                    cfg,
                    outcome,
                    warnings,
                    retries,
                    chain_head=chain_head,
                    sender_paths=sender_paths,
                    retry_missing=retry_missing,
                    completion_ledger=completion_ledger,
                    spec=spec,
                )
            finally:
                clear_failures()
    except JobParked:
        return True
    except InterruptedError:
        jm.cancel_job(job_id)
    except Exception as exc:
        _fail_kind_job(
            jm,
            job_id,
            exc,
            dispatcher=dispatcher,
            cfg=cfg,
            chain_head=chain_head,
            completion_ledger=completion_ledger,
            spec=spec,
        )
    finally:
        _tear_down_kind_pass(jm, job, slot, completion_ledger, chain_head=chain_head, handler_id=handler_id, spec=spec)
    return None


def _merge_start_overrides(job_id: str, config_overrides: dict) -> None:
    """Merge a resume's config snapshot into the job, keeping the files that joined it since and when they made
    it due."""
    jm = get_job_manager()
    # Only a start with overrides takes the lock: a webhook creates and starts its job while holding it.
    with WEBHOOK_JOIN_LOCK:
        job = jm.get_job(job_id)
        if job is None:
            return
        live = job.config or {}
        updates = {
            key: value
            for key, value in config_overrides.items()
            if key not in RUNNER_STATE_CONFIG_KEYS
            and not (key in ("file_paths", "retry_not_before", FILES_SEALED) and key in live)
            and live.get(key) != value
        }
        if updates:
            jm.merge_job_config(job_id, updates)


def start_kind_job_async(job_id: str, spec: AudioJobKind, config_overrides: dict | None = None) -> None:
    """Start the job on a daemon thread. A job that has finished, or is already in flight, is left alone."""
    queued = get_job_manager().get_job(job_id)
    if queued is None or (queued.config or {}).get("is_retry_chain"):
        return
    if config_overrides:
        _merge_start_overrides(job_id, config_overrides)

    def run() -> Callable[[], None] | None:
        spec.run(job_id)
        if job_id not in _stopped_for_pause:
            return None
        _stopped_for_pause.discard(job_id)
        return partial(
            restart_if_resume_was_missed, job_id, lambda paused, config: start_kind_job_async(paused, spec, config)
        )

    start_job_thread(get_job_manager(), job_id, run, name=f"run_job_{spec.kind}_{job_id}", last_seen=queued)


def create_kind_job(
    spec: AudioJobKind,
    *,
    library_name: str,
    priority: int,
    source: str,
    libraries: list[dict] | None = None,
    file_paths: list[str] | None = None,
    follows_job_id: str | None = None,
    server_id: str | None = None,
    retry_attempt: int = 0,
    retry_delay_s: int = 0,
    parent_job_id: str | None = None,
    max_retries: int = 0,
    retry_baseline: dict | None = None,
    retry_reason: dict | None = None,
    parent_schedule_id: str = "",
    scan_filters: dict | None = None,
    webhook_files: bool = False,
    sort_by: str | None = None,
    redo_older: bool = False,
    results_versions_redo: str | None = None,
    start: bool = True,
):
    """Create and start a job of the kind.

    Args:
        spec: The job kind.
        library_name: Job title shown in the queue.
        priority: 1 high, 2 normal, 3 low.
        source: What created it (``manual``, a webhook source).
        libraries: ``[{"server_id", "library_id"}]``; empty with no ``file_paths`` = every library loudness is on for.
        file_paths: Explicit files or folders instead of libraries.
        follows_job_id: The preview job a follow-up was queued for. Shown as its companion; never waited for.
        server_id: Only this server (the webhook's or the preview job's pin); None = every server with loudness on.
        retry_attempt: For a retry (``_queue_retry``): which retry (1-based).
        retry_delay_s: Seconds to wait before it takes a slot: a retry's delay, or a webhook's.
        parent_job_id: Original job whose row represents this hidden retry.
        max_retries: Global retry limit in force when this retry was queued.
        retry_baseline: Immutable aggregate and previous-file counts for this attempt.
        retry_reason: Why this attempt was queued (``_structured_retry_reason``); the job dialog explains the retry
            from it.
        parent_schedule_id: Schedule that created it (a stop time pauses and resumes the job by it).
        scan_filters: Scan-filter keys (``scan_filters.FILTER_CONFIG_KEYS``) limiting which library files are listed;
            other keys are ignored. Not used with ``file_paths``.
        webhook_files: A webhook's job: files later webhooks from the same sender report join it until it runs
            (``markers.triggers``).
        sort_by: Processing Order for a library listing: ``newest``, ``oldest`` or ``random``; None keeps the
            season-folder order. Not used with ``file_paths``.
        redo_older: Measure again only the streams this app measured with an earlier results version
            (``LoudnessContext.redo_older``).
        results_versions_redo: For a retry of a results versions redo: the feature key the job redoes, so the end of
            the chain marks it redone.
        start: False leaves the job pending for the caller to start (``spec.start``), so a caller holding the job
            manager's lock never takes the job gate's lock.

    Returns:
        The created job.
    """
    config: dict[str, Any] = {
        **pick_filter_config(scan_filters),
        "kind": spec.kind,
        "source": source,
        "libraries": list(libraries or []),
        "file_paths": list(file_paths or []),
        "follows_job_id": follows_job_id,
    }
    if server_id:
        config["server_id"] = server_id
    if sort_by:
        config["sort_by"] = sort_by
    if redo_older:
        config["redo_older"] = True
    if results_versions_redo:
        config[results_registry.REDO_MARKER] = results_versions_redo
    if retry_attempt:
        config["retry_attempt"] = int(retry_attempt)
    if retry_reason is not None:
        config["retry_reason"] = retry_reason
    if webhook_files:
        config[WEBHOOK_FILES] = True
    if retry_attempt or retry_delay_s:
        # The due time is stored so a job revived after a restart doesn't wait again in full.
        config["retry_not_before"] = (datetime.now(UTC) + timedelta(seconds=int(retry_delay_s))).isoformat()
        config["retry_delay"] = int(retry_delay_s)
    if parent_job_id:
        config.update(is_retry=True, parent_job_id=parent_job_id, max_retries=int(max_retries))
    if retry_baseline is not None:
        config["retry_baseline"] = retry_baseline
    job = get_job_manager().create_job(
        library_name=library_name,
        config=config,
        priority=priority,
        kind=spec.kind,
        parent_schedule_id=parent_schedule_id,
    )
    if start:
        spec.start(job.id)
    logger.info("Created {} job {} ({}, source={})", spec.noun, job.id[:8], library_name, source)
    return job


def _publisher_rows(row: dict) -> list[dict]:
    return [
        {
            "server_id": server["id"],
            "server_name": server["name"],
            "server_type": server["type"],
            "status": server["status"],
        }
        for server in row.get("servers", [])
    ]


def _restore_file_history(jm, job_id: str, head_id: str | None, cfg: dict, ledger: CompletionLedger) -> None:
    """Repair a crash between the durable completion and its display-only callback."""
    restored = ledger.current_results()
    if not restored:
        return
    for target_id in dict.fromkeys([job_id, *([head_id] if head_id else [])]):
        existing = {row["file"]: row for row in jm.get_file_results(target_id) if row.get("file")}
        for row in restored:
            sender = cfg.get("retry_sender_paths", {}).get(row["file"], row["file"])
            original = cfg.get("retry_baseline", {}).get("files", {}).get(sender, {})
            path = original.get("file", sender if head_id else row["file"])
            previous = existing.get(path)
            if previous and previous.get("outcome") == row["outcome"]:
                normalized = chain.previous_result(path, previous["outcome"], previous.get("servers"))
                if normalized["servers"] == row["servers"]:
                    continue
            jm.record_file_result(
                target_id,
                path,
                row["outcome"],
                row.get("reason", ""),
                "Resume",
                servers=_publisher_rows(row),
                server_messages=True,
                uncapped=bool(previous) or bool(head_id),
            )


def _recount_chain(
    jm,
    head_id: str,
    cfg: dict | None = None,
    attempt_id: str | None = None,
    *,
    completion_ledger: CompletionLedger | None = None,
) -> dict[str, int]:
    """Replace attempt counts with every file's latest result on the original job."""
    baseline = (cfg or {}).get("retry_baseline")
    if baseline is None and (cfg or {}).get("retry_baseline_in_input"):
        # Input validation failed before dispatch; a partial Files panel cannot
        # reconstruct the immutable accounting that was stored with that input.
        head = jm.get_job(head_id)
        return dict(head.progress.outcome or {})
    if baseline is not None and attempt_id:
        outcome, publishers = chain.replace_results(
            baseline,
            completion_ledger.current_results()
            if completion_ledger is not None
            else jm.get_file_results(attempt_id, dedup_by_path=True),
            cast(dict, cfg).get("retry_sender_paths", {}),
        )
        jm.set_job_outcome(head_id, outcome)
        jm.set_publishers(head_id, publishers)
        return outcome
    rows = jm.get_file_results(head_id, dedup_by_path=True)
    # Capped Files panels do not contain the entire job; never report their subset as the whole job.
    if any(not row.get("file") for row in rows):
        head = jm.get_job(head_id)
        return dict(head.progress.outcome or {})
    if completion_ledger is not None:
        latest = {row["file"]: row for row in rows}
        sender_paths = (cfg or {}).get("retry_sender_paths", {})
        for row in completion_ledger.current_results():
            path = sender_paths.get(row["file"], row["file"])
            latest[path] = {**row, "file": path}
        rows = list(latest.values())
    outcome = dict(Counter(row["outcome"] for row in rows))
    jm.set_job_outcome(head_id, outcome)
    if completion_ledger is not None:
        aggregate: dict[str, dict] = {}
        for row in rows:
            fold_publisher_rows_into_aggregate(aggregate, _publisher_rows(row))
        jm.set_publishers(head_id, list(aggregate.values()))
    return outcome


def _completion(
    outcome: dict[str, int], warnings: list[str], spec: AudioJobKind, gave_up_after: int | None = None
) -> tuple[int, str | None]:
    """Count verified successes; waiting and missing results can never produce a green completion.

    ``gave_up_after`` is the number of retries that ran out; the waiting and missing sentences then say so.
    """
    after = f" after {gave_up_after} {'retry' if gave_up_after == 1 else 'retries'}" if gave_up_after else ""
    partly = outcome.get(PARTLY_FAILED, 0)
    successes = outcome.get(spec.written, 0) + outcome.get(spec.up_to_date, 0) + partly
    failed = outcome.get(FAILED, 0)
    missing = outcome.get(FILE_NOT_FOUND, 0)
    waiting = outcome.get(spec.waiting, 0) + outcome.get(spec.not_in_library, 0)
    details = list(warnings)
    # Separate counts: a library job's missing files are usually deleted files Plex still lists, not failures.
    if missing:
        details.insert(0, f"{missing:,} file(s) aren't on disk{after}. Check the Files panel.")
    if partly:
        details.insert(0, f"{partly:,} file(s) partly failed. Check the Files panel.")
    if failed:
        details.insert(0, f"{failed:,} file(s) failed. Check the Files panel.")
    if waiting:
        details.insert(0, f"{waiting:,} file(s) still waiting for Plex or the disk{after}. Check the Files panel.")
    return successes, " ".join(details) or None


def _finish(
    jm,
    job_id: str,
    outcome: dict[str, int],
    warnings: list[str],
    *,
    retry_queued: bool = False,
    unretried: int = 0,
    spec: AudioJobKind,
    gave_up_after: int | None = None,
) -> None:
    """Settle one attempt, leaving a scheduled chain's lifecycle to the shared manager.

    Files still waiting for Plex or the disk with a retry queued for them are not a failure: the attempt completes with
    a warning. A file that truly failed, or one nothing will retry (``unretried``: unresolved files not queued, such as
    a missing file when missing files aren't retried), fails it.
    """
    successes, reason = _completion(outcome, warnings, spec, gave_up_after)
    unresolved = sum(outcome.get(key, 0) for key in (FAILED, FILE_NOT_FOUND, spec.waiting, spec.not_in_library))
    only_waiting = retry_queued and not outcome.get(FAILED, 0) and not unretried
    failed = bool(unresolved) and not successes and not only_waiting
    jm.complete_job(job_id, error=reason if failed else None, warning=None if failed else reason)


def _finish_chain(
    jm,
    head_id: str,
    cfg: dict,
    warnings: list[str],
    *,
    attempt_id: str,
    completion_ledger: CompletionLedger | None = None,
    spec: AudioJobKind,
    gave_up_after: int | None = None,
) -> None:
    """Finish from all files, preserving earlier failures outside this retry attempt, unless the chain goes on."""
    if not retry_chain_is_over(jm, head_id, attempt_id):
        return
    outcome = _recount_chain(jm, head_id, cfg, attempt_id, completion_ledger=completion_ledger)
    successes, reason = _completion(outcome, warnings, spec, gave_up_after)
    state = "exhausted" if reason else "completed"
    set_chain_state(jm, head_id, state, **attempt_of(cfg), successes=successes, reason=reason)


def _servers_waited_on(rows: list[dict] | None, spec: AudioJobKind) -> list[str]:
    """The names of the servers that still need another try at a file, from its per-server rows
    (``kind.server_row``)."""
    return [
        str(row.get("server_name") or "Plex")
        for row in rows or []
        if row.get("status") in (spec.not_in_library, spec.waiting) or row.get("retryable")
    ]


def _structured_retry_reason(paths: list[str], waits: dict[str, list[str]]) -> dict:
    """The structured reason of a retry, in the shape preview retries store (``jobs.preview_retry.queue_retry``)."""
    pending_by_server: dict[str, int] = {}
    stale_paths = 0
    for path in paths:
        servers = waits.get(path)
        if servers is None:
            continue
        if not servers:
            stale_paths += 1
        for name in dict.fromkeys(servers):
            pending_by_server[name] = pending_by_server.get(name, 0) + 1
    return {"unresolved": 0, "stale_paths": stale_paths, "pending_by_server": pending_by_server}


def _queue_retry(
    job,
    cfg: dict,
    paths: list[str],
    sender_paths: dict[str, str],
    previous: dict[str, dict] | None = None,
    *,
    spec: AudioJobKind,
    waits: dict[str, list[str]] | None = None,
) -> list[str]:
    """Queue a hidden attempt using the global policy and original sender paths, as other job kinds do.

    ``waits`` (sender path -> the servers the file waited on, empty when it was missing on disk) becomes the attempt's
    ``retry_reason``, which the job dialog's "Retried because ..." line reads.

    Returns:
        The files the attempt runs; empty when no retries are left.

    Raises:
        _RetryNotQueuedError: The attempt was due but couldn't be queued.
    """
    try:
        count, delay_setting = retry_policy(get_settings_manager())
        attempt = int(cfg.get("retry_attempt") or 0) + 1
        if not paths or attempt > count:
            return []
        paths = sorted({sender_paths.get(path, path) for path in paths})
        delay = scaled_backoff_delay(attempt, delay_setting)
        head_id = cfg.get("parent_job_id") or job.id
        jm = get_job_manager()
        baseline = chain.snapshot(jm.get_job(head_id), previous) if previous is not None else None
        redo_options: dict[str, Any] = {}
        if cfg.get("redo_older"):
            redo_options["redo_older"] = True
        if cfg.get(results_registry.REDO_MARKER):
            redo_options["results_versions_redo"] = cfg[results_registry.REDO_MARKER]

        def create() -> Job:
            return spec.create(
                library_name=f"Retry: {spec.label}: {len(paths)} file(s)",
                priority=job.priority,
                source=str(cfg.get("source") or "retry"),
                file_paths=paths,
                server_id=cfg.get("server_id"),
                retry_attempt=attempt,
                retry_delay_s=delay,
                parent_job_id=head_id,
                max_retries=count,
                retry_baseline=baseline,
                retry_reason=_structured_retry_reason(paths, waits) if waits is not None else None,
                start=False,
                **redo_options,
            )

        retry, started = start_one_retry(jm, head_id, attempt, create=create, start=spec.start)
        if started is RetryStart.ALREADY_QUEUED:
            return list((retry.config or {}).get("file_paths") or paths)
        if started is RetryStart.STARTED:
            set_chain_state(
                get_job_manager(),
                head_id,
                "scheduled",
                **attempt_of(retry.config),
                next_run_at=retry.config.get("retry_not_before"),
                wait_seconds=delay,
            )
    except Exception as exc:
        what = f"Couldn't queue a retry for {len(paths):,} file(s)"
        raise _RetryNotQueuedError(f"{what}: {_log_failure(what, exc)}") from exc
    if started is RetryStart.NOT_STARTED:
        raise _RetryNotQueuedError(f"Couldn't queue a retry for {len(paths):,} file(s): its job couldn't be started")
    return paths
