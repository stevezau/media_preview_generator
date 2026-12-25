"""Runner-side transactional handoff from a drained tracker to a durable job."""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable
from typing import TYPE_CHECKING

from loguru import logger

from ..web.jobs import JobStatus
from .checkpoints import delete_checkpoint, write_checkpoint
from .group_runtime import capacity_wait_message, refresh_worker_groups

# Runners ask twice a second. A checkpoint that just failed (disk full, config folder read-only) fails again that soon.
PARK_RETRY_S = 30.0
# A name of its own so a test can move this clock without freezing everyone's.
_monotonic = time.monotonic

if TYPE_CHECKING:
    from ..web.jobs import JobManager
    from .dispatcher import JobDispatcher, JobTracker


class JobParked(Exception):
    """Nonterminal control flow: teardown this pass, then wait before admitting it again."""


def _cleanup_checkpoint(manager: JobManager, job_id: str, reference: str) -> None:
    """Cleanup never changes the outcome of an already committed transition."""
    try:
        delete_checkpoint(manager.config_dir, job_id, reference)
    except (OSError, ValueError):
        logger.warning("Could not remove an unused checkpoint of job {}; its active continuation is unchanged", job_id)


def park_if_unavailable(
    dispatcher: JobDispatcher,
    tracker: JobTracker,
    manager: JobManager,
    job_id: str,
    kind: str,
    bookkeeping: Callable[[], dict],
) -> None:
    """Drain, commit and detach if current policy provides no capacity for this job.

    A failed checkpoint keeps the tracker registered and admission held, and is tried again after ``PARK_RETRY_S``;
    should capacity come back first, the job goes on. A cancel is authoritative and never becomes a parked job.
    """
    if dispatcher.worker_pool._policies is None:
        return
    refresh_worker_groups(dispatcher.worker_pool)
    capacity = dispatcher.worker_pool.capacity_for(kind)
    if capacity["open"]:
        # Nothing is committed yet (a committed park detaches in the same call), so the tracker still holds its work.
        if tracker.park_requested:
            dispatcher.lift_park(job_id)
        return
    if _monotonic() < tracker.park_retry_at:
        return
    dispatcher.request_park(job_id)
    snapshot = dispatcher.park_snapshot(job_id)
    if snapshot is None or manager.is_cancellation_requested(job_id):
        return
    job = manager.get_job(job_id)
    if job is None or job.status == JobStatus.CANCELLED:
        dispatcher.cancel_job(job_id)
        return
    state = snapshot["state"]
    completed = state["successful"] + state["failed"]
    total = state["total_items"]
    manager.update_progress(
        job_id,
        processed_items=completed,
        total_items=total,
        percent=completed / total * 100 if total else 0,
        current_item=capacity_wait_message(capacity),
    )
    manager.set_job_outcome(job_id, state["outcome_counts"])
    manager.set_job_cpu_fallback_files(job_id, state["cpu_fallback_files"])
    manager.set_job_slow_path_files(job_id, state.get("slow_path_files", 0), state.get("slow_path_interval", 0))
    manager.set_publishers(job_id, list(state["publishers_aggregate"].values()))
    previous = (job.config or {}).get("parked_checkpoint")
    reference = None
    try:
        reference = write_checkpoint(manager.config_dir, job_id, snapshot, bookkeeping=bookkeeping())
        if not manager.park_job(job_id, reference, capacity_wait_message(capacity), capacity.get("next_opening")):
            _cleanup_checkpoint(manager, job_id, reference)
            return
    except (OSError, ValueError, RuntimeError, sqlite3.Error) as exc:
        tracker.park_retry_at = _monotonic() + PARK_RETRY_S
        failure = type(exc).__name__
        if failure != tracker.park_failure:
            tracker.park_failure = failure
            logger.warning(
                "Could not set job {} aside while it has no workers ({}). Its running files finish, its queued files "
                "wait, and saving it is tried again every {} seconds.",
                job_id,
                failure,
                int(PARK_RETRY_S),
            )
        if reference is not None:
            _cleanup_checkpoint(manager, job_id, reference)
        return
    if manager.is_cancellation_requested(job_id):
        manager.cancel_job(job_id)
        dispatcher.cancel_job(job_id)
        return
    if not dispatcher.detach_parked(job_id):
        # Cancellation may win after the durable commit. It remains terminal;
        # never reinterpret it as a failed continuation or restart its work.
        latest = manager.get_job(job_id)
        if latest is None or latest.status == JobStatus.CANCELLED or manager.is_cancellation_requested(job_id):
            return
        raise RuntimeError("Drained job could not detach after its checkpoint was committed")
    if previous and previous != reference:
        _cleanup_checkpoint(manager, job_id, previous)
    raise JobParked()
