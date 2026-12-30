"""The dispatcher's checking stage: which files need FFmpeg at all."""

import threading
import time
from typing import TYPE_CHECKING, cast

from loguru import logger

from ..job_kinds import JOB_KIND_PREVIEWS, KindHandlers
from ..utils import redact_secrets
from . import worker as jobs_worker
from .dispatch_state import DispatcherState
from .job_tracker import CHECK_STAGE_WORKER_NAME, JobTracker, pick_order
from .routing import file_requirement
from .worker import logging_for_job

if TYPE_CHECKING:
    from ..processing.types import ProcessableItem

# Kinds with a check_share < 1 together hold at most this share of the checking threads, so with Intro & Credits and
# loudness both scanning, a quarter is still free for preview checks.
CAPPED_KINDS_SHARE = 0.75
# After a checking thread couldn't start (the process is out of threads), how long before the next try.
CHECK_THREAD_RETRY_S = 1.0
# Shortest gap between two log lines about checking threads that can't start.
CHECK_THREAD_WARNING_S = 60.0


class CheckMixin(DispatcherState):
    """Check queued files on short-lived threads before any of them takes a worker."""

    def _get_next_check_item(self) -> "tuple[JobTracker, ProcessableItem] | None":
        """Pick the next item to CHECK, priority-aware, skipping paused jobs.

        Uses the same order as :meth:`_assign_tasks` but drains ``check_queue`` (the
        pre-FFmpeg checking stage) instead of ``item_queue`` (processing).

        A tracker whose kind already holds its ``check_share`` of in-flight
        checks is passed over so a lower-priority job still gets a thread.

        Returns ``(tracker, item)`` or ``None``.
        """
        # Snapshot before taking _trackers_lock: the two locks are never held together. Only the dispatch loop
        # picks and increments, so no other picker can overtake this snapshot (check threads only decrement).
        with self._checks_in_flight_lock:
            by_kind = dict(self._checks_by_kind)
        with self._trackers_lock:
            eligible = [
                t
                for t in self._trackers.values()
                if not t.done_event.is_set()
                and not t.park_requested
                and not t.is_paused()
                and not t.is_cancelled()
                and t.check_queue
            ]
            eligible.sort(key=pick_order)
            capped_kinds = {t.kind for t in self._trackers.values() if self._kind_check_cap(t) is not None}
            capped_in_flight = sum(by_kind.get(kind, 0) for kind in capped_kinds)
            for tracker in eligible:
                if not self.worker_pool.has_capacity_for(tracker.kind):
                    continue
                if (cap := self._kind_check_cap(tracker)) is not None and (
                    by_kind.get(tracker.kind, 0) >= cap or capped_in_flight >= self._capped_kinds_limit()
                ):
                    continue
                item = tracker.take_check()
                if item is None:
                    continue
                tracker.active_checks += 1
                self._stamp_pick(tracker)
                return (tracker, item)
        return None

    def _capped_kinds_limit(self) -> int:
        """In-flight checks all capped kinds may hold together, so preview checks always keep threads of their own.

        Returns:
            ``max(1, int(_max_checks * CAPPED_KINDS_SHARE))``.
        """
        return max(1, int(self._max_checks * CAPPED_KINDS_SHARE))

    def _kind_check_cap(self, tracker: JobTracker) -> int | None:
        """In-flight check limit for the tracker's kind, or None when the kind may use every checking thread.

        Args:
            tracker: Tracker whose kind's limit is wanted.

        Returns:
            ``max(1, int(_max_checks * check_share))`` for a kind with ``check_share < 1``, else None.
        """
        if tracker.handlers is None or tracker.handlers.check_share >= 1:
            return None
        return max(1, int(self._max_checks * tracker.handlers.check_share))

    def _submit_checks(self) -> None:
        """Spawn checking tasks as bounded, short-lived daemon threads.

        Called from the dispatch loop. Picks the highest-priority unchecked
        item and runs it on a fresh daemon thread, up to ``_max_checks`` in
        flight. Priority-aware (single picker), bounded (in-flight cap),
        on-demand (one thread per concurrent check; none persist). Daemon so a
        check stuck on a hung mount can never block process shutdown.

        A thread that can't start sets ``_checks_retry_at``: nothing is tried again before then.
        """
        if not self._check_pool_started or time.monotonic() < self._checks_retry_at:
            return
        while True:
            with self._checks_in_flight_lock:
                if self._checks_in_flight >= self._max_checks:
                    return
            picked = self._get_next_check_item()
            if picked is None:
                return
            tracker, item = picked
            with self._checks_in_flight_lock:
                self._checks_in_flight += 1
                self._checks_by_kind[tracker.kind] = self._checks_by_kind.get(tracker.kind, 0) + 1
            thread = threading.Thread(
                target=self._run_check_and_release,
                args=(tracker, item),
                name="job-checker",
                daemon=True,
            )
            try:
                thread.start()
            except Exception as exc:
                # Nothing will run _run_check_and_release, so release the slots here and keep the item for a later
                # try — a leaked slot shrinks the checking pool (and a kind's share) for the process lifetime.
                self._on_check_done(tracker.kind)
                with self._trackers_lock:
                    tracker.active_checks -= 1
                    tracker.check_queue.appendleft(item)
                now = time.monotonic()
                self._checks_retry_at = now + CHECK_THREAD_RETRY_S
                if self._checks_warned_at is None or now - self._checks_warned_at >= CHECK_THREAD_WARNING_S:
                    self._checks_warned_at = now
                    logger.warning(
                        "Dispatcher: couldn't start a thread to check {!r} ({}: {}); no files are started until one can.",
                        item.canonical_path,
                        type(exc).__name__,
                        exc,
                    )
                return

    def _run_check_and_release(self, tracker: JobTracker, item: "ProcessableItem") -> None:
        """Run one check then release its in-flight slot + wake the loop."""

        try:
            self._run_check(tracker, item)
        except Exception as exc:
            # A raise outside the check's own handling (its set-up, or recording the result) would drop the file: it
            # is already off the queue, so the job would never finish.
            self._fail_broken_check(tracker, item, exc)
        finally:
            # Mirror the processing worker's per-thread cleanup so this
            # short-lived check thread's ident doesn't linger in the per-job
            # log-routing map after it exits.
            jobs_worker.unregister_job_thread()
            self._on_check_done(tracker.kind)
            with self._trackers_lock:
                tracker.active_checks = max(0, tracker.active_checks - 1)

    def _fail_broken_check(self, tracker: JobTracker, item: "ProcessableItem", exc: Exception) -> None:
        """Count a file whose check raised as failed, with its Files-panel row.

        Args:
            tracker: The file's job.
            item: The :class:`ProcessableItem`.
            exc: What the check raised.
        """
        reason = redact_secrets(f"Couldn't check this file ({type(exc).__name__}: {exc})")
        with logging_for_job(tracker.job_id):
            logger.error("{}: {}. The file is marked failed.", item.canonical_path, reason)
        if not tracker.done_event.is_set():
            self._record_failed_item(tracker, item, CHECK_STAGE_WORKER_NAME, reason)

    def _on_check_done(self, kind: str = JOB_KIND_PREVIEWS) -> None:
        """Release one in-flight check slot (global and per-kind) and wake the dispatch loop.

        Args:
            kind: Job kind of the check that finished.
        """
        with self._checks_in_flight_lock:
            self._checks_in_flight -= 1
            self._checks_by_kind[kind] = max(0, self._checks_by_kind.get(kind, 0) - 1)
        # Wake the dispatch loop so it can submit more checks, assign any
        # newly-queued processing items, and refresh progress/idle state.
        self._has_work.set()
        self._worker_done.set()

    def _run_check(self, tracker: JobTracker, item: "ProcessableItem") -> None:
        """Run one ``check_only`` pass and route the outcome.

        Terminal results (already fresh, no-owners, source-missing,
        pending-registration) are recorded straight onto the tracker — no
        GPU/CPU processing worker is claimed. Items needing FFmpeg are
        appended to the tracker's processing queue. ``check_only=True`` is
        contractually guaranteed never to run FFmpeg, so generation only
        happens later under the capped processing workers.

        A tracker with ``handlers`` (a non-preview kind) is routed to
        :meth:`_run_custom_check` instead of ``process_canonical_path``.
        """
        # Re-check cancel/done right before any work so a job cancelled
        # between pick and run does no I/O.
        if tracker.is_cancelled() or tracker.done_event.is_set():
            return
        if tracker.handlers is not None:
            self._run_custom_check(tracker, item)
            return

        from ..processing.failures import failure_scope
        from ..processing.multi_server import process_canonical_path
        from ..processing.publish_results import MultiServerStatus

        # Register under the job so the per-job log captures the check's
        # Dispatch / Owners-resolved lines (mirrors the processing worker).
        jobs_worker.register_job_thread(tracker.job_id)
        per_item_pin = jobs_worker.resolve_per_item_pin(tracker.config, item, tracker.registry)
        # ``failure_scope`` (NOT register_job_thread) is what routes
        # ``notify_file_result`` rows + ``record_failure`` to this job — the
        # processing worker wraps process_canonical_path the same way
        # (worker.py). Without it, a checked item's Files-panel row + any
        # failure belong to no job and are dropped.
        with failure_scope(tracker.job_id):
            try:
                result = process_canonical_path(
                    canonical_path=item.canonical_path,
                    registry=tracker.registry,
                    config=tracker.config,
                    item_id_by_server=getattr(item, "item_id_by_server", None) or None,
                    gpu=None,
                    gpu_device_path=None,
                    progress_callback=None,
                    cancel_check=tracker.is_cancelled,
                    server_id_filter=per_item_pin,
                    regenerate=jobs_worker.resolve_per_item_regenerate(tracker.config, item),
                    # A file another job has just made is found done here, and the one it replaced still needs its
                    # leftovers removed.
                    deleted_paths=tracker.config.webhook_deleted_paths or None,
                    check_only=True,
                )

                if result.status is MultiServerStatus.NEEDS_GENERATION:
                    self._queue_for_generation(
                        tracker, item, getattr(result, "canonical_path", "") or item.canonical_path
                    )
                elif not tracker.done_event.is_set():
                    tracker.record_check_result(item, result)
                    if tracker.file_state(item.canonical_path).released:
                        with self._trackers_lock:
                            tracker.forget_file(item.canonical_path)
            except Exception as exc:
                # ANYTHING the check stage raises — the cheap probe itself, an
                # unexpected/malformed result (e.g. no .status), or recording —
                # routes the item to a processing worker so the full path's
                # error handling / CPU fallback / retries apply (the same
                # conservative fallthrough the orchestrator uses). Crucially
                # this also means the item always *completes*: a stranded item
                # leaves tracker.wait() blocking forever. Guarded so a job cancelled
                # mid-check doesn't re-populate a queue cancel() already drained.
                logger.debug(
                    "Dispatcher: check raised for {!r} ({}: {}); routing to a processing worker.",
                    item.canonical_path,
                    type(exc).__name__,
                    exc,
                )
                self._queue_for_generation(tracker, item, item.canonical_path, probe=False)
                return

    def _queue_for_generation(
        self, tracker: JobTracker, item: "ProcessableItem", probe_path: str, *, probe: bool = True
    ) -> None:
        """Queue a checked file for the processing workers, unless its job was cancelled or finished meanwhile. One that
        was held (``FileState.released``) goes first in line.

        The job's routing rules check the file first (``jobs.routing.file_requirement``). That reads the file, so it
        runs here on the checking thread: the dispatch loop does no file I/O. A matched file is queued with its
        requirement under the locks the dispatch loop takes files under, so the loop never sees it without its
        requirement. Every file is appended under the counts lock ``JobTracker.cancel`` clears the queue under, so a
        cancel that landed meanwhile keeps it out. Nothing after the append can raise: ``_run_check`` queues the file
        again when this raises.

        Args:
            tracker: The file's job.
            item: The :class:`ProcessableItem`.
            probe_path: Where the file is: the check's path, which a sibling mount the file moved to can change.
            probe: Ask the routing rules. False after a check that raised: the file may be on a stalled mount, and
                its worker reads it anyway.
        """
        can_route = probe and self._routing_can_matter(tracker.kind)
        requirement = file_requirement(probe_path, tracker.config) if can_route else None
        # Guard: never re-queue into a job cancel() already drained.
        if tracker.is_cancelled() or tracker.done_event.is_set():
            return
        front = tracker.file_state(item.canonical_path).released
        if requirement is None and not front:
            tracker.queue_item(item)
            return
        with self._trackers_lock:  # the queue's front only moves under it (``take_queued``)
            if requirement is None:
                tracker.queue_item(item, front=True)
                return
            with tracker._counts_lock:  # taken after _trackers_lock, as in take_queued
                if tracker.cancelled or tracker.done_event.is_set():
                    return
                tracker.requirements[item.canonical_path] = requirement
                if requirement.needs:
                    tracker.needed[item.canonical_path] = requirement
                if front:
                    tracker.item_queue.appendleft(item)
                else:
                    tracker.item_queue.append(item)
        logger.info(
            "{} is {}, so it waits for a GPU worker{}.",
            getattr(item, "title", "") or item.canonical_path,
            requirement.reason,
            "" if requirement.needs else " unless a CPU worker runs out of other files",
        )

    def _routing_can_matter(self, kind: str) -> bool:
        """Whether a routing rule could change which worker takes a file of ``kind``: the pool has a GPU worker and a
        CPU worker for it, here or on nodes, whatever their hours.

        Otherwise every file goes to the only kind of worker there is, so the check reads nothing.

        Args:
            kind: The job kind.
        """
        pool = self.worker_pool
        on_gpu = {
            worker.worker_type == "GPU"
            for worker in pool.snapshot_workers()
            if not worker._pending_removal and (worker.allowed_job_types is None or kind in worker.allowed_job_types)
        }
        return on_gpu == {True, False}

    def _run_custom_check(self, tracker: JobTracker, item: "ProcessableItem") -> None:
        """Check stage for a non-preview kind: terminal outcome → record; None or an exception → worker queue.

        Args:
            tracker: Tracker of the job the item belongs to (``tracker.handlers`` is set).
            item: The :class:`ProcessableItem` to check.
        """
        from ..processing.failures import failure_scope

        jobs_worker.register_job_thread(tracker.job_id)
        with failure_scope(tracker.job_id):
            try:
                outcome = cast(KindHandlers, tracker.handlers).check_fn(item, cancel_check=tracker.is_cancelled)
            except Exception as exc:
                logger.debug(
                    "Dispatcher: {} check raised for {!r} ({}: {}); routing to a worker.",
                    tracker.kind,
                    item.canonical_path,
                    type(exc).__name__,
                    exc,
                )
                outcome = None
            if outcome is None:
                # No routing rules (``probe``): they are written for previews, and read the file.
                self._queue_for_generation(tracker, item, item.canonical_path, probe=False)
                return
            if tracker.record_custom_check_result(item, outcome):
                with self._trackers_lock:
                    tracker.forget_file(item.canonical_path)
