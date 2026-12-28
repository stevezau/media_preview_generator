"""Multi-job dispatcher for concurrent job processing.

Provides a persistent dispatch loop and shared worker pool so multiple jobs
can run simultaneously.  A free worker takes a file of the highest-priority
job it can serve; jobs of the same priority take turns.
"""

import threading
import time
from typing import TYPE_CHECKING, Any, cast, overload

from loguru import logger

from ..config import Config
from ..job_kinds import JOB_KIND_PREVIEWS, PRIORITY_NORMAL, KindHandlers
from ..nodes.executor import NodeRequeue
from ..utils import JOB_LOG_SKIP
from .dispatch_checks import CheckMixin
from .dispatch_claim import ClaimMixin
from .dispatch_progress import ProgressMixin
from .job_tracker import JobTracker
from .worker import WorkerPool

if TYPE_CHECKING:
    from ..processing.types import ProcessableItem
    from ..servers import ServerRegistry

# How long the dispatch loop sleeps between passes while it has a job. Every event that needs a pass sets
# ``_worker_done`` and wakes it at once, so this only bounds what is polled: pause, a cancel flag set outside the
# dispatcher, a priority change. Shorter only spends CPU on passes that find nothing to do.
BUSY_WAIT_S = 0.1


class JobDispatcher(ClaimMixin, CheckMixin, ProgressMixin):
    """Coordinates item dispatch across multiple concurrent jobs.

    Owns a persistent WorkerPool and runs a background dispatch loop.
    Picks the highest-priority job first and, within a priority, rotates between jobs so a huge scan does not
    make a later small job wait behind all its files.

    Args:
        worker_pool: The shared WorkerPool instance.

    """

    def __init__(self, worker_pool: WorkerPool):
        """Initialize dispatcher with shared worker pool."""
        self.worker_pool = worker_pool
        self._trackers = {}
        self._trackers_lock = threading.RLock()
        self._pick_counter = 0  # Guarded by ``_trackers_lock``.
        self._dispatch_thread: threading.Thread | None = None
        # Serialises the check-then-start of the dispatch thread and the checking cap: concurrent first
        # submits from different job threads must not each start their own loop.
        self._start_lock = threading.Lock()
        self._has_work = threading.Event()
        self._shutdown = False
        # Signalled by worker threads on completion so the dispatch loop
        # wakes immediately instead of sleeping through the full cycle.
        self._worker_done = threading.Event()
        worker_pool._worker_done_event = self._worker_done
        # Backfill existing workers that were created before this event existed
        for w in worker_pool.snapshot_workers():
            w._done_event = self._worker_done
        # Snapshot of {worker_id: is_busy} from the previous emit pass —
        # used by _emit_worker_updates to detect state changes and
        # bypass the 1Hz throttle when needed (so sub-second tasks
        # don't flicker invisibly).
        self._last_worker_busy_snapshot = {}

        # Checking stage: a bounded pool of lightweight
        # "checking workers" that run process_canonical_path(check_only=True)
        # on submitted items BEFORE they can claim a (capped) GPU/CPU
        # processing worker. Decouples the fast "does a fresh preview exist?"
        # sweep from the heavy FFmpeg cap. Items already fresh are recorded
        # straight away; only items needing FFmpeg reach the processing pool.
        # A tracker with ``handlers`` (a non-preview kind) runs its own
        # ``check_fn`` here instead, via ``_run_custom_check``.
        #
        # Driven by the dispatch loop (single priority-aware picker) which
        # spawns one short-lived **daemon** thread per check, capped at
        # ``_max_checks`` in flight. Daemon matters: a check that blocks on a
        # hung mount inside process_canonical_path (the same os.path.isfile
        # the processing worker hits) must NOT keep the process alive — worker
        # threads are daemon for the same reason. A non-daemon pool (e.g.
        # ThreadPoolExecutor) would leave a stuck check blocking interpreter/xdist-worker shutdown ("not properly
        # terminated"). On-demand spawn means a 1-item webhook uses 1 thread,
        # not ``_max_checks``; threads exit when their check returns, so
        # nothing accumulates.
        self._max_checks = 0
        self._checks_in_flight = 0
        # In-flight checks per job kind, guarded by ``_checks_in_flight_lock``; enforces KindHandlers.check_share.
        self._checks_by_kind = {}
        self._checks_in_flight_lock = threading.Lock()
        self._check_pool_started = False
        # Dispatch loop only (monotonic seconds): when a check thread may be tried again after one couldn't start,
        # and when that was last logged.
        self._checks_retry_at = 0.0
        self._checks_warned_at = None

    def submit_items(
        self,
        job_id: str,
        items: list,
        config: Config,
        registry: "ServerRegistry",
        library_name: str = "",
        callbacks: dict[str, Any] | None = None,
        priority: int = PRIORITY_NORMAL,
        kind: str = JOB_KIND_PREVIEWS,
        handlers: KindHandlers | None = None,
        carried_outcome: dict[str, int] | None = None,
        carried_state: dict | None = None,
        continuation_context: dict | None = None,
    ) -> JobTracker:
        """Submit items for a job to the shared dispatch queue.

        Args:
            job_id: Unique job identifier.
            items: List of :class:`ProcessableItem` instances.
            config: Configuration for processing these items.
            registry: Live :class:`ServerRegistry` — publishers fan out via this.
            library_name: Library name for log prefixes.
            callbacks: Dict with keys: progress_callback, worker_callback,
                on_item_complete, cancel_check, pause_check, freeze_check.
            priority: Dispatch priority (1=high, 2=normal, 3=low).
            kind: Job kind (``job_kinds.JOB_KINDS``).
            handlers: Per-kind check/process functions; None keeps the previews flow.
            carried_outcome: Outcome counts of files finished before a restart (see :class:`JobTracker`).
            carried_state: A parked job's saved state (see :class:`JobTracker`).
            continuation_context: Saved with the job when it parks (see :class:`JobTracker`).

        Returns:
            JobTracker that callers can wait() on for completion.
        """
        tracker = JobTracker(
            job_id=job_id,
            items=items,
            config=config,
            registry=registry,
            library_name=library_name,
            callbacks=callbacks,
            priority=priority,
            kind=kind,
            handlers=handlers,
            carried_outcome=carried_outcome,
            carried_state=carried_state,
            continuation_context=continuation_context,
        )
        # Wire the in-flight fraction getter so JobTracker.record_completion
        # emits the same percent the dispatcher's periodic _emit_progress_updates
        # uses (completed + in_progress_fraction). Without this, the bar
        # bounced between the two paths' divergent values.
        tracker.in_progress_fraction_getter = lambda jid=job_id: self._get_in_progress_fraction(jid)
        with self._trackers_lock:
            previous = self._trackers.get(job_id)
            if previous is not None and not previous.done_event.is_set():
                raise RuntimeError("A job already has an attached dispatcher tracker")
            self._trackers[job_id] = tracker
        # A kind whose job log starts with its own line keeps this one to the app log.
        logger.bind(**{JOB_LOG_SKIP: kind != JOB_KIND_PREVIEWS}).info(
            "Dispatcher: submitted {} {} items for job {} ({})",
            len(items),
            kind,
            job_id[:8],
            library_name or "no library",
        )
        try:
            tracker.emit_progress(0, force=True)
        except Exception as exc:
            logger.debug("Job {} submit progress callback raised (ignored): {}", job_id, exc)
        if not items:
            tracker.done_event.set()
        self._ensure_check_pool_running(config)
        self._has_work.set()
        self._worker_done.set()
        self._ensure_dispatch_running()
        return tracker

    def _resolve_scan_workers(self, config: Config) -> int:
        """Resolve the checking-pool size from config.

        ``scan_workers`` 0 = Auto → ``max(32, processing workers)``, mirroring
        the orchestrator's resolution so the default lands at the same value
        regardless of which path created the dispatcher. The worker count is
        read once, when checking starts, so later scaling does not resize it
        until restart. An explicit value is floored at 1.
        """
        try:
            cfg = max(0, int(getattr(config, "scan_workers", 0) or 0))
        except (TypeError, ValueError):
            cfg = 0
        generators = max(1, len(self.worker_pool.snapshot_workers()))
        return cfg if cfg > 0 else max(32, generators)

    def _ensure_check_pool_running(self, config: Config) -> None:
        """Set the checking in-flight cap once, sized from ``scan_workers``."""
        with self._start_lock:
            if self._check_pool_started:
                return
            self._max_checks = self._resolve_scan_workers(config)
            self._check_pool_started = True
            logger.info("Dispatcher: checking enabled ({} max in-flight)", self._max_checks)

    def cancel_job(self, job_id: str) -> None:
        """Cancel a job's remaining items in the dispatch queue."""
        with self._trackers_lock:
            tracker = self._trackers.get(job_id)
        if tracker:
            tracker.cancel()
            logger.info("Dispatcher: cancelled job {}", job_id[:8])
            self._has_work.set()
            self._worker_done.set()

    def wake(self) -> None:
        """Reevaluate current groups and queues after a settings change."""
        self.worker_pool._group_refresh_at = -10.0
        self._has_work.set()
        self._worker_done.set()

    def request_park(self, job_id: str) -> bool:
        """Stop picking this job's work without cancelling or freezing active files."""
        with self._trackers_lock:
            tracker = self._trackers.get(job_id)
            if tracker is None or tracker.detached or tracker.done_event.is_set():
                return False
            tracker.park_requested = True
        self._has_work.set()
        self._worker_done.set()
        return True

    def lift_park(self, job_id: str) -> None:
        """Pick a job's work again: it has capacity before any checkpoint of it was committed."""
        with self._trackers_lock:
            tracker = self._trackers.get(job_id)
            if tracker is None or not tracker.park_requested:
                return
            tracker.park_requested = False
            tracker.park_retry_at = 0.0
            tracker.park_failure = ""
        self._has_work.set()
        self._worker_done.set()

    def park_snapshot(self, job_id: str) -> dict | None:
        """Snapshot unfinished work after every checker and worker callback drains.

        Commit the continuation before detaching. None means the fence has not
        been reached, or normal completion won the race.
        """
        from copy import deepcopy

        from .checkpoints import item_descriptor

        with self._trackers_lock:
            tracker = self._trackers.get(job_id)
            if (
                tracker is None
                or not tracker.park_requested
                or tracker.detached
                or tracker.active_checks
                or tracker.active_processing
                or tracker.done_event.is_set()
            ):
                return None
            with tracker._counts_lock:
                return {
                    "kind": tracker.kind,
                    "context": deepcopy(tracker.continuation_context),
                    "items": [
                        item_descriptor(item)
                        for item in (
                            *tracker.item_queue,
                            *tracker.check_queue,
                            *(item for _due, item in tracker.held),
                        )
                    ],
                    "state": deepcopy(
                        {
                            "successful": tracker.successful,
                            "failed": tracker.failed,
                            "failed_paths": tracker.failed_paths,
                            "node_failures": tracker.node_failures,
                            **tracker.saved_node_history(),
                            "outcome_counts": tracker.outcome_counts,
                            "publishers_aggregate": tracker.publishers_aggregate,
                            "cpu_fallback_files": tracker.cpu_fallback_files,
                            "slow_path_files": tracker.slow_path_files,
                            "slow_path_interval": tracker.slow_path_interval,
                            "total_items": tracker.total_items,
                        }
                    ),
                }

    def detach_parked(self, job_id: str) -> bool:
        """Drop a quiescent tracker after its durable continuation was committed."""
        with self._trackers_lock:
            tracker = self._trackers.get(job_id)
            if tracker is None:
                return False
            if not tracker.park_requested or tracker.active_checks or tracker.active_processing:
                raise RuntimeError("Cannot detach a tracker before its work drains")
            if tracker.done_event.is_set():
                return False
            del self._trackers[job_id]
            tracker.detached = True
            tracker.check_queue.clear()
            tracker.item_queue.clear()
            tracker.held.clear()
            tracker.registry = None
            tracker.handlers = None
            tracker.progress_callback = None
            tracker.worker_callback = None
            tracker.on_item_complete = None
            tracker.in_progress_fraction_getter = None
            return True

    def shutdown(self) -> None:
        """Stop the dispatch loop and shut down the pool."""
        self._shutdown = True
        self._has_work.set()  # Wake the dispatch loop so it can exit
        self._worker_done.set()
        if self._dispatch_thread and self._dispatch_thread.is_alive():
            self._dispatch_thread.join(timeout=30)
        # Checking threads are daemon + short-lived — no executor to drain.
        self.worker_pool.shutdown()

    # ------------------------------------------------------------------
    # Internal dispatch machinery
    # ------------------------------------------------------------------

    def _ensure_dispatch_running(self) -> None:
        """Start the background dispatch thread if not already running."""
        with self._start_lock:
            if self._dispatch_thread is not None and self._dispatch_thread.is_alive():
                return
            self._dispatch_thread = threading.Thread(target=self._dispatch_loop, daemon=True, name="job-dispatcher")
            self._dispatch_thread.start()

    def _dispatch_loop(self) -> None:
        """Persistent loop: check completions, assign tasks, wait for the next event.

        It waits up to ``BUSY_WAIT_S`` between passes. ``_worker_done`` wakes it at once when a worker or check
        finishes, a job is submitted, cancelled or parked, the pool or groups change, or the dispatcher shuts down, so
        files that finish quickly never wait out the sleep.
        """
        logger.info("Dispatcher: dispatch loop started")
        last_progress_log = time.monotonic()

        while not self._shutdown:
            # Wait until there's work to do (with periodic wake for housekeeping)
            self._has_work.wait(timeout=1.0)

            if self._shutdown:
                break

            # The whole iteration is guarded: this is the SHARED loop for every
            # job, so an unhandled exception in any step (a raising callback,
            # malformed worker state, a transient error) must not kill it —
            # that would hang every active and future job. Log and continue;
            # the next tick retries. Per-item failures are already isolated in
            # the worker/check threads, so this only catches engine-level slips.
            try:
                from .group_runtime import refresh_worker_groups

                refresh_worker_groups(self.worker_pool)
                # 1. Handle cancelled jobs
                self._handle_cancellations()

                # 2. Check worker completions and route to trackers
                self._check_completions()

                self._release_held()

                # 2b. Feed the checking stage: sweep unchecked items (bounded,
                #     priority-aware). Already-fresh items are recorded here and
                #     never reach a processing worker; items needing FFmpeg land
                #     in the per-job item_queue that step 3 drains.
                self._submit_checks()

                # 3. Assign items to available workers BEFORE emitting
                #    updates so the first status emission reflects the newly
                #    busy worker instead of stale "idle" data.
                #    Not while threads can't start: each file handed over would fail for good.
                if time.monotonic() >= self._checks_retry_at:
                    self._assign_tasks()

                # 4. Emit periodic worker status updates for all active jobs
                self._emit_worker_updates()

                # 5. Emit periodic progress updates for active jobs
                self._emit_progress_updates()

                # 6. Periodic progress logging
                now = time.monotonic()
                if now - last_progress_log >= 5.0:
                    self._log_progress()
                    last_progress_log = now

                # 7. Clean up completed trackers and check if loop can idle
                self._cleanup_done_trackers()
                if self._all_idle():
                    self._has_work.clear()
            except Exception:
                logger.exception("Dispatcher: dispatch loop iteration failed; continuing")
                time.sleep(0.05)

            # Also while every worker is idle: a paused job, or files waiting for a node, can last hours.
            self._worker_done.wait(timeout=BUSY_WAIT_S)
            self._worker_done.clear()

        logger.info("Dispatcher: dispatch loop exited")

    def _release_held(self) -> None:
        """Queue each job's held files whose wait is over."""
        with self._trackers_lock:
            now = time.monotonic()
            for tracker in self._trackers.values():
                if tracker.held and not tracker.done_event.is_set():
                    tracker.release_held(now)

    def _handle_cancellations(self) -> None:
        """Cancel trackers whose cancel_check returns True."""
        with self._trackers_lock:
            active = [t for t in self._trackers.values() if not t.done_event.is_set()]
        for tracker in active:
            if tracker.is_cancelled() and not tracker.cancelled:
                tracker.cancel()
                logger.info(
                    "Dispatcher: job {} cancelled ({}/{} done)",
                    tracker.job_id[:8],
                    tracker.completed,
                    tracker.total_items,
                )

    def _check_completions(self) -> int:
        """Check all workers for completed tasks and update the owning tracker.

        Returns:
            Number of workers that completed since last check.
        """
        reaped = 0
        for worker in self.worker_pool.snapshot_workers():
            # Read before check_completion frees the worker: once it's idle another assignment can replace it.
            canonical_path = worker.media_file
            # The file as it was queued: progress on a file found on a sibling mount names that path in media_file, but
            # the job knows it by the queued one (its failed files, its retries, its per-file limits).
            queued_item = worker.current_item
            if not worker.check_completion():
                continue
            if queued_item:
                canonical_path = queued_item.canonical_path

            reaped += 1
            title = worker.media_title or "(unknown)"
            job_id = worker.current_job_id

            with self._trackers_lock:
                tracker = self._trackers.get(job_id) if job_id else None

            requeue = worker.last_task_requeue
            if tracker and not tracker.done_event.is_set() and worker.last_task_handed_off is not None:
                self._requeue_for_another_gpu(worker, tracker, cast("ProcessableItem", worker.current_item))
            elif tracker and not tracker.done_event.is_set() and isinstance(requeue, NodeRequeue):
                self._requeue_or_fail(worker, tracker, cast("ProcessableItem", worker.current_item), requeue)
            elif tracker and not tracker.done_event.is_set() and worker.last_task_held is not None:
                self._hold_file(worker, tracker, cast("ProcessableItem", worker.current_item), worker.last_task_held)
            elif tracker and not tracker.done_event.is_set():
                success = worker.last_task_succeeded()
                # The worker is already idle, so a merge error that skipped record_completion would leave
                # tracker.wait() blocked forever.
                try:
                    self._merge_worker_outcome(worker, tracker)
                except Exception:
                    logger.exception(
                        "Dispatcher: merging {}'s outcome for job {} failed; completing the item anyway",
                        worker.display_name,
                        tracker.job_id[:8],
                    )
                finally:
                    tracker.record_completion(success, worker.display_name, title, canonical_path=canonical_path)
                    with self._trackers_lock:
                        tracker.active_processing = max(0, tracker.active_processing - 1)
                        tracker.forget_file(canonical_path)
            else:
                # No tracker for this item — just log
                success = worker.last_task_succeeded()
                outcome = "success" if success else "failed"
                logger.debug(
                    "Dispatcher: {} completed {} ({}), no active tracker for job_id={}",
                    worker.display_name,
                    title,
                    outcome,
                    job_id,
                )

            # Retire deferred-removal workers
            self.worker_pool._retire_idle_worker_if_scheduled(worker)
        return reaped

    def update_job_priority(self, job_id: str, priority: int) -> None:
        """Update the dispatch priority of a running job's tracker.

        Args:
            job_id: Job identifier.
            priority: New priority (1=high, 2=normal, 3=low).
        """
        with self._trackers_lock:
            tracker = self._trackers.get(job_id)
            if tracker:
                tracker.priority = priority


# ---------------------------------------------------------------------------
# Singleton management
# ---------------------------------------------------------------------------

_dispatcher: JobDispatcher | None = None
_dispatcher_lock = threading.Lock()


@overload
def get_dispatcher(worker_pool: WorkerPool) -> JobDispatcher: ...


@overload
def get_dispatcher(worker_pool: None = None) -> JobDispatcher | None: ...


def get_dispatcher(worker_pool: WorkerPool | None = None) -> JobDispatcher | None:
    """Get or create the global JobDispatcher singleton.

    Args:
        worker_pool: Required on first call to create the dispatcher.
            Subsequent calls ignore this argument.

    Returns:
        The global JobDispatcher, or None if no pool has been provided yet.

    """
    global _dispatcher
    with _dispatcher_lock:
        if _dispatcher is None:
            if worker_pool is None:
                return None
            _dispatcher = JobDispatcher(worker_pool)
            logger.info("Created global JobDispatcher")
        return _dispatcher


def get_or_create_dispatcher(config: Config, selected_gpus: list) -> JobDispatcher:
    """Return the shared dispatcher, creating its worker pool from the user's worker settings if needed.

    A new pool is sized by the worker groups; an existing one is brought in line with them and the current GPU
    selection.

    Args:
        config: The job's config (``worker_groups``).
        selected_gpus: ``(gpu_type, device, info)`` tuples for the enabled GPUs.

    Returns:
        The process-wide :class:`JobDispatcher`.
    """
    global _dispatcher
    from .group_runtime import refresh_worker_groups

    selected = list(selected_gpus or [])
    created = False
    with _dispatcher_lock:
        if _dispatcher is None:
            _dispatcher = JobDispatcher(WorkerPool(selected_gpus=selected))
            created = True
        existing = _dispatcher
    refresh_worker_groups(existing.worker_pool, config, selected, force=True)
    if created:
        existing.worker_pool.log_created()
    else:
        logger.info("Using the running worker pool ({})", existing.worker_pool.size_summary())
    return existing


def reset_dispatcher() -> None:
    """Reset the global dispatcher (for testing)."""
    global _dispatcher
    with _dispatcher_lock:
        if _dispatcher is not None:
            _dispatcher.shutdown()
        _dispatcher = None
