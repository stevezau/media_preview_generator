"""The state every part of the job dispatcher shares."""

import threading
from typing import TYPE_CHECKING

from loguru import logger

from ..processing.generator import ProcessingResult
from .job_tracker import JobTracker, forget_file_limits
from .worker import WorkerPool

if TYPE_CHECKING:
    from ..processing.types import ProcessableItem


class DispatcherState:
    """The dispatcher's shared state, which :class:`~.dispatcher.JobDispatcher` sets up, and what its parts all use."""

    worker_pool: WorkerPool
    _trackers: dict[str, JobTracker]
    _trackers_lock: threading.RLock
    _pick_counter: int
    _has_work: threading.Event
    _worker_done: threading.Event
    _last_worker_busy_snapshot: dict[int, bool]
    _max_checks: int
    _checks_in_flight: int
    _checks_by_kind: dict[str, int]
    _checks_in_flight_lock: threading.Lock
    _check_pool_started: bool
    _checks_retry_at: float
    _checks_warned_at: float | None

    def _record_failed_item(
        self,
        tracker: JobTracker,
        item: "ProcessableItem",
        worker_display_name: str,
        reason: str,
        *,
        node_failure: bool = False,
    ) -> None:
        """Count an item the dispatcher itself failed: its outcome, its Files-panel row, its completion.

        Args:
            tracker: The item's job.
            item: The :class:`ProcessableItem`.
            worker_display_name: The worker it was with ("" when none).
            reason: The row's reason.
            node_failure: It failed because its node couldn't run it (``reason`` says how).
        """
        from ..processing.generator import failure_scope
        from .file_results import notify_file_result

        failed = ProcessingResult.FAILED.value
        with self._trackers_lock:
            forget_file_limits(tracker, item.canonical_path)
        with tracker._counts_lock:
            tracker.outcome_counts[failed] = tracker.outcome_counts.get(failed, 0) + 1
        with failure_scope(tracker.job_id):
            notify_file_result(item.canonical_path, ProcessingResult.FAILED, reason, worker_display_name)
        tracker.record_completion(
            False,
            worker_display_name,
            getattr(item, "title", "") or item.canonical_path,
            canonical_path=item.canonical_path,
            node_failure=reason if node_failure else "",
        )

    def _stamp_pick(self, tracker: JobTracker) -> None:
        """Record that one of the job's files was just handed to a worker. Call with ``_trackers_lock`` held."""
        self._pick_counter += 1
        tracker.last_picked = self._pick_counter
        tracker.work_started = True

    def _frozen_jobs(self) -> frozenset[str]:
        """The jobs whose running files are frozen (their schedule's window closed): their workers stay busy for hours.

        Asked without the pool lock held, as the dispatch loop asks ``is_paused``.
        """
        with self._trackers_lock:
            checks = [
                (t.job_id, t.freeze_check)
                for t in self._trackers.values()
                if not t.done_event.is_set() and t.freeze_check is not None
            ]
        frozen = set()
        for job_id, freeze_check in checks:
            try:
                if freeze_check():
                    frozen.add(job_id)
            except Exception as exc:
                logger.debug("Dispatcher: freeze check of job {} failed: {}", job_id[:8], exc)
        return frozenset(frozen)
