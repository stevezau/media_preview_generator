"""The per-file result callback: how every outcome of a job's file reaches that job's Files panel."""

import threading
from collections.abc import Callable
from typing import Any

from loguru import logger

from ..job_kinds import PARTLY_FAILED
from ..processing.generator import ProcessingResult, failure_job_id
from ..shutdown import is_shutting_down

# ---------------------------------------------------------------------------
# Per-file result callback — set by the job runner to capture every outcome.
#
# Callbacks are keyed by ``job_id`` so concurrent jobs don't clobber each other: with one shared slot, a short job that
# starts and ends during a long one takes over its callback and then clears it, and the long job's Files panel stops
# growing.
#
# Dispatch reads the active ``job_id`` from ``failure_job_id()``, the scope ``failure_scope`` sets. Every
# call site of ``notify_file_result`` runs inside ``failure_scope(job_id)`` (worker.py:_process_item for generation,
# dispatch_checks.py:_run_check and dispatch_state.py:_record_failed_item for the dispatcher's own rows).
# ---------------------------------------------------------------------------

_file_result_callback_lock = threading.Lock()
_file_result_callbacks: dict[str, Callable[..., Any]] = {}
# Jobs already warned that a row couldn't be added: a full config disk loses every row of a job, one per file.
_file_result_warned_jobs: set[str] = set()


def set_file_result_callback(callback: Callable[..., Any] | None, *, job_id: str) -> None:
    """Register / clear the per-file result callback for a job.

    The callback signature is: ``callback(file_path, outcome_str, reason,
    worker, servers)``.

    Args:
        callback: Callable to register, or None to clear.
        job_id: Job identifier the callback belongs to.
    """
    with _file_result_callback_lock:
        _file_result_warned_jobs.discard(job_id)
        if callback is None:
            _file_result_callbacks.pop(job_id, None)
        else:
            _file_result_callbacks[job_id] = callback


def notify_file_result(
    file_path: str,
    outcome: "ProcessingResult | str",
    reason: str = "",
    worker: str = "",
    servers: list[dict] | None = None,
) -> None:
    """Invoke the per-job file-result callback for the active scope.

    ``outcome`` is a preview's :class:`ProcessingResult`, or another job kind's own outcome key.

    Looks up the callback for the thread's current ``failure_scope`` job and runs nothing when that job has none.
    Never raises: a callback that fails is warned about once per job. A call outside any scope is a programming
    error: it is logged and dropped.

    ``servers`` carries per-publisher attribution for this file (one entry
    per (server, adapter) the file fanned out to). The Jobs UI uses it to
    show per-server pills on each file row. Each entry is the flat
    dict shape Worker._capture_publishers builds — keys: server_id,
    server_name, server_type, status, message, adapter_name, frame_source.
    """
    key_of_outcome = outcome.value if isinstance(outcome, ProcessingResult) else outcome
    if key_of_outcome in (ProcessingResult.FAILED.value, PARTLY_FAILED) and is_shutting_down():
        # FFmpeg dies with the app on a stop; the file is redone when the job is revived on the next start.
        logger.info("Not recording {} as failed: the app is shutting down", file_path)
        return
    job_id = failure_job_id()
    if job_id is None:
        logger.warning(
            "The result of {!r} ({}) couldn't be added to a job's Files panel. Please report it.",
            file_path,
            key_of_outcome,
        )
        return
    with _file_result_callback_lock:
        cb = _file_result_callbacks.get(job_id)
    if cb is not None:
        try:
            cb(file_path, key_of_outcome, reason, worker, servers or [])
        except Exception as exc:
            with _file_result_callback_lock:
                first_of_the_job = job_id not in _file_result_warned_jobs
                _file_result_warned_jobs.add(job_id)
            if first_of_the_job:
                logger.warning(
                    "Couldn't add {} to the job's Files panel: {}. The panel may miss other files of this job too. "
                    "Check that the config folder is writable and has free space.",
                    file_path,
                    exc,
                )
            logger.opt(exception=exc).debug("The Files panel row for {} was lost", file_path)
