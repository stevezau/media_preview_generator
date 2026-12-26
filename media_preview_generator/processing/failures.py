"""The outcome of one file, and each job's list of failed files for the summary at its end."""

import contextlib
import contextvars
import threading
from collections.abc import Iterator
from enum import Enum

from loguru import logger

from ..job_kinds import PARTLY_FAILED


class ProcessingResult(Enum):
    """Outcome of processing a single media item.

    Used to track what actually happened so callers can distinguish
    real work (GENERATED) from various skip/failure reasons.
    """

    GENERATED = "generated"
    SKIPPED_BIF_EXISTS = "skipped_bif_exists"
    # Distinct from SKIPPED_BIF_EXISTS so the per-file outcome
    # matches the per-server chip when the file was deferred (server
    # hasn't indexed it yet) rather than truly already-on-disk. The
    # retry queue eventually re-runs these.
    SKIPPED_NOT_INDEXED = "skipped_not_indexed"
    # Source missing on disk; the preview job retries these rows (a webhook's file may still be copying in).
    SKIPPED_FILE_NOT_FOUND = "skipped_file_not_found"
    # The webhook's file was replaced by a newer file in its folder: a finished skip, never retried.
    SKIPPED_SOURCE_GONE = "skipped_source_gone"
    FAILED = "failed"
    PARTLY_FAILED = PARTLY_FAILED
    NO_MEDIA_PARTS = "no_media_parts"


# ---------------------------------------------------------------------------
# Failure tracker — collects per-file failure info for end-of-run summary
# ---------------------------------------------------------------------------
#
# Failure records are stored in a dict keyed by job id so that concurrent
# jobs do not contaminate each other's summaries.  Every thread that wants
# to record, read, or clear failures must first enter ``failure_scope(job_id)``
# — that sets a ContextVar which all record/get/clear helpers read to know
# *which* job's records to touch.  The job runner enters the scope on its
# dispatcher thread; each worker thread enters the scope on its own thread
# using ``worker.current_job_id`` so calls made deep inside the
# ``process_canonical_path`` / ``generate_images`` / ``_run_ffmpeg`` chain
# land in the right bucket.

_failure_lock = threading.Lock()
_failures_by_job: dict[str, list[dict]] = {}
_notes_by_job: dict[str, set[str]] = {}
_failure_job_id_var: contextvars.ContextVar[str | None] = contextvars.ContextVar("failure_job_id", default=None)


@contextlib.contextmanager
def failure_scope(job_id: str | None) -> Iterator[None]:
    """Bind the current thread's failure-tracking scope to ``job_id``.

    Any ``record_failure``/``get_failures``/``clear_failures``/
    ``log_failure_summary`` calls that run on this thread while the
    context manager is active will operate on the failure list for
    ``job_id`` instead of a shared global, preventing cross-job
    contamination when concurrent jobs run in the same process.

    The same scope can be safely entered from multiple threads (the
    job runner's dispatcher thread plus N worker threads) because
    the underlying storage is a dict keyed by ``job_id``.
    """
    token = _failure_job_id_var.set(job_id)
    try:
        yield
    finally:
        _failure_job_id_var.reset(token)


def failure_job_id() -> str | None:
    """The job whose ``failure_scope`` is active on this thread, or None."""
    return _failure_job_id_var.get()


def record_failure(file_path: str, exit_code: int, reason: str, worker_type: str = "") -> None:
    """Record an FFmpeg / processing failure for the end-of-run summary.

    The failure is attributed to the job whose ``failure_scope`` is
    active on the current thread.  Calls made outside any scope are
    logged and dropped — that's a programming error, not a recoverable
    condition.

    Args:
        file_path: Media file that failed.
        exit_code: FFmpeg return code (0 if not FFmpeg-related).
        reason: Short human-readable reason string.
        worker_type: 'GPU', 'CPU', or '' if unknown.

    """
    job_id = _failure_job_id_var.get()
    if job_id is None:
        logger.warning(
            "A failure for {!r} (exit={}, reason={!r}) couldn't be added to the job summary. Please report it.",
            file_path,
            exit_code,
            reason,
        )
        return
    with _failure_lock:
        _failures_by_job.setdefault(job_id, []).append(
            {
                "file": file_path,
                "exit_code": exit_code,
                "reason": reason,
                "worker_type": worker_type,
            }
        )


def first_in_job(note: str) -> bool:
    """True the first time ``note`` is asked about in the current job's scope (always, outside one)."""
    job_id = _failure_job_id_var.get()
    if job_id is None:
        return True
    with _failure_lock:
        noted = _notes_by_job.setdefault(job_id, set())
        first = note not in noted
        noted.add(note)
    return first


def get_failures() -> list[dict]:
    """Return a copy of the current scope's failure list (thread-safe)."""
    job_id = _failure_job_id_var.get()
    if job_id is None:
        return []
    with _failure_lock:
        return list(_failures_by_job.get(job_id, []))


def clear_failures() -> None:
    """Drop the current scope's failure list, and what ``first_in_job`` remembers.

    Call at the start of a job to reset stale state and at the end
    once the summary has been consumed to release memory.  Calls made
    outside any scope are a no-op.
    """
    job_id = _failure_job_id_var.get()
    if job_id is None:
        return
    with _failure_lock:
        _failures_by_job.pop(job_id, None)
        _notes_by_job.pop(job_id, None)


def log_failure_summary() -> None:
    """Log a summary table of all failures recorded during this run."""
    failures = get_failures()
    if not failures:
        return

    logger.warning(
        "Job finished with {} failed file(s). Each is logged above with its reason and file path.",
        len(failures),
    )
    for i, f in enumerate(failures, 1):
        wt = f"[{f['worker_type']}] " if f["worker_type"] else ""
        # The list repeats each file's own ERROR line; the app log shows it only at DEBUG.
        logger.debug(
            "  {:3d}. {}exit={} | {} | {}",
            i,
            wt,
            f["exit_code"],
            f["reason"],
            f["file"],
        )
