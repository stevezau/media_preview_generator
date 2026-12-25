"""Multi-job dispatcher for concurrent job processing.

Provides a persistent dispatch loop and shared worker pool so multiple jobs
can run simultaneously.  A free worker takes a file of the highest-priority
job it can serve; jobs of the same priority take turns.
"""

import itertools
import operator
import os
import threading
import time
from collections import deque
from collections.abc import Callable, Collection
from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING, Any, NamedTuple, cast, overload

from loguru import logger

from ..config import Config
from ..job_kinds import JOB_KIND_PREVIEWS, ItemOutcome, KindHandlers, normalize_outcome
from ..nodes.executor import REQUEUE_NODE_NOT_STARTED, REQUEUE_NODE_UNAVAILABLE, NodeRequeue
from ..processing.generator import CodecNotSupportedError, ProcessingResult
from ..utils import JOB_LOG_SKIP, redact_secrets
from ..web.jobs import PRIORITY_NORMAL
from .node_members import (
    checked_ready_since_drop,
    note_waiting_for_nodes,
    worker_node_id,
)
from .routing import Requirement, file_requirement
from .worker import Worker, WorkerPool, logging_for_job
from .worker_naming import cpu_worker_label, friendly_device_label, gpu_worker_label, node_worker_label

if TYPE_CHECKING:
    from ..processing.multi_server import MultiServerResult
    from ..processing.types import ProcessableItem
    from ..servers import ServerRegistry

_submission_counter_lock = threading.Lock()
_submission_counter = 0
# How long a GPU worker's file that fell back to the CPU stays shown as such once it ended (seconds): the UI polls every
# second or two, so its "Switched to CPU" toast still names the file.
FALLBACK_SHOWN_AFTER_S = 30.0
# The "worker" a preview file finished by the checking stage (no FFmpeg) is credited to.
CHECK_STAGE_WORKER_NAME = "Library scan"
# What a submitted job shows until the first of its files is picked.
WAITING_FOR_WORKER = "Waiting for a free worker"
# Kinds with a check_share < 1 together hold at most this share of the checking threads, so with Intro & Credits and
# loudness both scanning, a quarter is still free for preview checks.
CAPPED_KINDS_SHARE = 0.75
# A file whose node drops it this many times fails instead of going back in the queue.
MAX_NODE_DROPS = 2
# A start the node never took doesn't count as a drop, but a node that answers its health check while refusing every
# task must not keep a file in the queue forever. Such a start counts toward this only once no worker off the nodes
# that failed the file's start runs its kind: while one does, the file waits for it rather than failing for a node's
# outage.
MAX_NODE_START_FAILURES = 5
# After a node fails to start it, a file waits this long (doubling with each of its starts that node failed, at most
# NODE_START_RETRY_MAX_S) before it goes back to that node, though any other worker may take it meanwhile: the node's
# health check reads only /v1/info, which may answer while its starts fail, so it can't lift this wait.
NODE_START_RETRY_S = 1.0
NODE_START_RETRY_MAX_S = 30.0
# How far down a job's queue the dispatcher looks for a file a free worker may run, when files at the front can't run
# on that worker's node.
EXCLUDED_SCAN_LIMIT = 64
# After a checking thread couldn't start (the process is out of threads), how long before the next try.
CHECK_THREAD_RETRY_S = 1.0
# Shortest gap between two log lines about checking threads that can't start.
CHECK_THREAD_WARNING_S = 60.0
# How often the dispatch loop works out why a job's queued files all wait for workers that are away.
NODE_WAIT_CHECK_S = 1.0
# Shortest gap between two progress updates the dispatch loop sends for one job.
PROGRESS_EMIT_INTERVAL_S = 3.0
# How long a job whose queued files all wait for a busy GPU skips its sweep while its queue and which workers are busy
# stay the same: what else frees one of those files (that GPU removed, out of hours or frozen) is noticed within this.
GPU_WAIT_RECHECK_S = 0.25
# How long the dispatch loop sleeps between passes while it has a job. Every event that needs a pass sets
# ``_worker_done`` and wakes it at once, so this only bounds what is polled: pause, a cancel flag set outside the
# dispatcher, a priority change. Shorter only spends CPU on passes that find nothing to do.
BUSY_WAIT_S = 0.1
# The refused GPUs of a file that requires a GPU (``JobTracker.requirements``) and no GPU has refused: none, so it
# waits for any GPU.
_ANY_GPU: frozenset[str] = frozenset()


@dataclass
class AllWaiting:
    """When a claim pass last found every queued file of a job waiting for a busy GPU (``JobTracker.all_waiting``)."""

    at: float = 0.0
    # The queue length and which workers were busy then: while both stay the same, so does the answer.
    state: tuple[int, tuple[bool, ...]] | None = None


class StartWait(NamedTuple):
    """A node that failed a file's start: its name, how many of the file's starts it failed, and when the file may go
    back to it (monotonic seconds)."""

    node_name: str
    failures: int
    retry_at: float


def _next_submission_order() -> int:
    """Return a monotonically increasing submission sequence number."""
    global _submission_counter
    with _submission_counter_lock:
        _submission_counter += 1
        return _submission_counter


def _pick_order(tracker: "JobTracker") -> tuple[int, int, int]:
    """Sort key for picking the next job's file: priority, then the job picked from longest ago, then submission."""
    return (tracker.priority, tracker.last_picked, tracker.submission_order)


class JobTracker:
    """Tracks progress for items belonging to a single job.

    Each job submitted to the dispatcher gets its own tracker that holds
    the item queue, completion counters, callbacks, and a done event.

    Args:
        job_id: Unique job identifier.
        items: List of :class:`ProcessableItem` instances.
        config: Config object for this job's processing.
        registry: Live :class:`ServerRegistry` — publishers fan out via this.
        library_name: Library name for log prefixes.
        callbacks: Dict of per-job callback functions.
        priority: Dispatch priority (1=high, 2=normal, 3=low).
        kind: Job kind (``job_kinds.JOB_KINDS``).
        handlers: Per-kind check/process functions; None keeps the previews flow.
        carried_outcome: Outcome counts of files the job finished before a restart revived it. They count as done
            from the start, so the live "x/y", the breakdown and the result include them.
        carried_state: A parked job's saved totals and per-file state, restored so it carries on where it stopped.
        continuation_context: What the job's runner needs to build the job again after parking (saved with it).
    """

    def __init__(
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
    ):
        """Initialize tracker for a single job."""
        self.job_id = job_id
        self.kind = kind
        self.handlers = handlers
        self.priority = priority
        self.submission_order = _next_submission_order()
        self.config = config
        # None once the job is detached (parked).
        self.registry: Any = registry
        self.library_name = library_name
        self.library_prefix = f"[{library_name}] " if library_name else ""

        # Two-stage queues. Every submitted item
        # first lands in ``check_queue``, where the dispatcher's checking
        # workers run the cheap ``process_canonical_path(check_only=True)``
        # pass. Items already fresh (or otherwise terminal) are recorded
        # straight away via ``record_check_result`` and never touch a
        # GPU/CPU processing worker. Items that genuinely need FFmpeg are
        # appended to ``item_queue``, which the processing workers drain.
        # ``total_items`` counts every submitted item;
        # each one is recorded exactly once (check-skip OR processing).
        self.continuation_context = dict(continuation_context or {})
        self.park_requested = False
        # After a park that couldn't be saved: when to try again (``time.monotonic()``), and the error already logged.
        self.park_retry_at = 0.0
        self.park_failure = ""
        self.detached = False
        self.active_checks = 0
        self.active_processing = 0
        self.check_queue: deque = deque(items)
        # Checking threads append to its right end while the dispatch loop reads it, so the loop never iterates it
        # directly. Files are added (``queue_item``) and taken (``_take_queued``) under ``_counts_lock``, because
        # ``cancel`` clears it from a web thread under that lock.
        self.item_queue: deque = deque()
        # Files given back by a remote worker (dispatch loop only, under the dispatcher's ``_trackers_lock``):
        # the name of the node behind each drop, how many of its never-taken starts counted toward
        # ``MAX_NODE_START_FAILURES``, the node that last did either (its retry goes elsewhere when it can), and the
        # nodes (id -> name) that can't see it.
        self.node_drops: dict[str, list[str]] = {}
        self.node_start_failures: dict[str, int] = {}
        # Each node that failed a file's start (path -> node id -> its wait), so the file's retry avoids every node
        # whose wait hasn't run out, not only the last one. Not checkpointed: a resumed file starts with no waits.
        self.start_waits: dict[str, dict[str, StartWait]] = {}
        self.dropped_on: dict[str, str] = {}
        self.excluded_nodes: dict[str, dict[str, str]] = {}
        # A dropped file handed back to the node that dropped it (path -> node id), and one that node dropped again
        # while a worker elsewhere runs its kind: that drop isn't counted, and the file waits for a worker elsewhere
        # from then on (a node that passes its idle checks but drops files under load would fail every file).
        self.sent_back: dict[str, str] = {}
        self.stays_off: dict[str, str] = {}
        # The GPUs that couldn't run a file (path -> the worker's ``group_resource`` -> GPU name): its retry waits for
        # a worker on another GPU while one runs its kind (dispatch loop only, under ``_trackers_lock``). Not
        # checkpointed: a resumed file tries its first GPU again, a few seconds lost.
        self.gpus_refused: dict[str, dict[str, str]] = {}
        # Each of those GPUs' error (path -> ``group_resource`` -> error): one that gets the file back later, after the
        # GPU it waited for went away, reruns it on its CPU without trying its GPU again.
        self.gpu_errors: dict[str, dict[str, CodecNotSupportedError]] = {}
        # What the queued or running files need from their worker, from the job's routing rules (``jobs.routing``).
        # GPU is the only capability: such a file waits for a GPU worker it can go to while one runs the job's kind,
        # even a busy one, and goes to any worker once none does. Set as the file is queued and dropped when it
        # finishes, under ``_trackers_lock``. Not checkpointed: a resumed job checks its files again.
        self.requirements: dict[str, Requirement] = {}
        # The ones a ``NEEDS`` rule matched: what's left of ``requirements`` for a worker with nothing else to do
        # (``JobDispatcher._assign_tasks_locked``'s second pass). Kept with ``requirements``.
        self.needed: dict[str, Requirement] = {}
        # Each file's refused GPUs as one frozenset, kept with ``gpus_refused``: ``JobDispatcher._first_free_file``
        # sweeps thousands of waiting files by it.
        self.refused_keys: dict[str, frozenset[str]] = {}
        # Per pass of ``JobDispatcher._claim_worker`` (keyed by its ``idle``): when it last found every queued file
        # waiting for a busy GPU, and the queue length and which workers were busy then. The idle pass holds fewer
        # files, so it keeps its own answer.
        self.all_waiting: dict[bool, AllWaiting] = {False: AllWaiting(), True: AllWaiting()}
        # How many of those sit in the queue right now, for the banner's "1 file waiting for another GPU · " (dispatch
        # loop only, refreshed with ``node_wait``).
        self.gpu_waiting = 0
        # How many queued files require a GPU while a GPU worker runs their kind, and their reasons, for the banner's
        # "2 files waiting for a GPU (AV1) · " (dispatch loop only, refreshed with ``node_wait``).
        self.required_gpu_waiting: tuple[int, tuple[str, ...]] = (0, ())
        # Why every queued file waits for workers that are away (outside their hours, offline, still connecting) while
        # nothing of the job runs, else "": the kind still has open capacity on the nodes that can't see the files, so
        # the job never parks. Set by the dispatch loop (``JobDispatcher._node_wait``), read by the banner.
        self.node_wait = ""
        self.node_wait_checked_at = 0.0
        self.total_items = len(items)
        self.successful = 0
        self.failed = 0
        # Which files failed, so a multi-path webhook retries those and not the first N (guarded by _counts_lock).
        self.failed_paths: list[str] = []
        # The failed files whose node couldn't run them (dropped them, never started them, or can't see them), with
        # why: a webhook job words them as the node's failure, never as "not found on any server" (_counts_lock).
        self.node_failures: dict[str, str] = {}
        self.cancelled = False
        if handlers is not None:
            self.outcome_counts: dict[str, int] = {key: 0 for key in handlers.outcome_keys}
        else:
            self.outcome_counts = {r.value: 0 for r in ProcessingResult}
        for key, count in (carried_outcome or {}).items():
            self.outcome_counts[key] = self.outcome_counts.get(key, 0) + count
            self.successful += count
            self.total_items += count
        # Files a GPU worker finished on the CPU because its GPU failed (guarded by _counts_lock); the job summary's
        # "N files ran on the CPU because the GPU failed" line. Not an outcome: those files keep their own outcome.
        self.cpu_fallback_files = 0
        # Files fully decoded because their snapshot frames were further apart than the thumbnail interval (guarded by
        # _counts_lock), and the interval they ran with; the job summary's "needed a full decode" note.
        self.slow_path_files = 0
        self.slow_path_interval = 0
        # Per-server aggregate (one entry per server_id) so the Job
        # views render a fixed-size summary regardless of file count.
        # Per-file × per-server detail lives in the Files-panel JSONL via
        # record_file_result; duplicating it on the Job row caused the
        # Active Jobs and History sections to grow unbounded on big runs.
        self.publishers_aggregate: dict[str, dict] = {}
        self.done_event = threading.Event()
        # Flips True the first time one of this job's items is assigned to a
        # generation worker (set in JobDispatcher._assign_tasks). Drives the
        # "Checking existing previews…" → "completed" progress label so a
        # scan that's still sweeping doesn't read as if it's generating.
        self.generation_started = False
        # Guards every mutation of successful / failed / outcome_counts /
        # publishers_aggregate. The checking stage folds outcomes
        # from up to ``scan_workers`` concurrent daemon check threads AND the
        # dispatch loop concurrently folds finished FFmpeg items — non-atomic
        # ``+=`` would lose increments, so ``completed`` could never reach
        # ``total_items`` and ``done_event`` would never fire (hung job).
        self._counts_lock = threading.Lock()

        cbs = callbacks or {}
        self.progress_callback: Callable | None = cbs.get("progress_callback")
        self.worker_callback: Callable | None = cbs.get("worker_callback")
        self.on_item_complete: Callable | None = cbs.get("on_item_complete")
        self.cancel_check: Callable | None = cbs.get("cancel_check")
        self.pause_check: Callable | None = cbs.get("pause_check")
        # What freezes a running file's ffmpeg; a job may pause dispatch without freezing (manual pause).
        self.freeze_check: Callable | None = cbs.get("freeze_check") or self.pause_check
        # Dispatcher-wide pick count when one of this job's files was last handed to a worker (0 = never); the pickers
        # rotate between same-priority jobs on it (guarded by ``_trackers_lock``).
        self.last_picked = 0
        # Flips True when the first of this job's files is picked, for a check or for a worker. Until then the banner
        # says the job is waiting for a free worker (set under ``_trackers_lock``).
        self.work_started = False
        # Wired by JobDispatcher.submit_items so record_completion can
        # include the same in-flight fraction the periodic emitter uses.
        # Without this, two competing emit paths produced different
        # percent values for the same instant: the completion path saw
        # only ``completed/total`` while the 3s periodic path included
        # ``(completed + in_flight)/total`` — the bar visibly bounced
        # between e.g. 12% (completion path) and 30% (periodic path).
        self.in_progress_fraction_getter: Callable[[], float] | None = None

        # Throttle timestamps for callbacks
        self._last_progress_update = 0.0
        self._last_worker_update = 0.0
        # One progress emit at a time (see emit_progress). Taken before _counts_lock and never the other way round.
        self._progress_emit_lock = threading.Lock()
        # (completed, total) of the last "Dispatcher progress" log line, so an unchanged count isn't logged again.
        self._last_logged_progress: tuple[int, int] | None = None
        # Set when all items are done; used by _cleanup_done_trackers
        self._done_at: float | None = None
        if carried_state is not None:
            if carried_outcome:
                raise ValueError("Choose carried_state or carried_outcome, not both")
            self.successful = int(carried_state.get("successful", 0))
            self.failed = int(carried_state.get("failed", 0))
            self.failed_paths = list(carried_state.get("failed_paths", []))
            self.node_failures = dict(carried_state.get("node_failures", {}))
            # Older snapshots have none of these: their files start with no node tries counted.
            self.node_drops = {path: list(names) for path, names in carried_state.get("node_drops", {}).items()}
            self.node_start_failures = dict(carried_state.get("node_start_failures", {}))
            self.dropped_on = dict(carried_state.get("dropped_on", {}))
            self.excluded_nodes = {path: dict(nodes) for path, nodes in carried_state.get("excluded_nodes", {}).items()}
            self.outcome_counts.update(carried_state.get("outcome_counts", {}))
            self.publishers_aggregate = dict(carried_state.get("publishers_aggregate", {}))
            self.cpu_fallback_files = int(carried_state.get("cpu_fallback_files", 0))
            self.slow_path_files = int(carried_state.get("slow_path_files", 0))
            self.slow_path_interval = int(carried_state.get("slow_path_interval", 0))
            self.total_items = len(items) + self.successful + self.failed

    @property
    def completed(self) -> int:
        """Total items finished (success + failure)."""
        return self.successful + self.failed

    def is_paused(self) -> bool:
        """Check if this job's dispatch is paused."""
        if self.pause_check:
            return self.pause_check()
        return False

    def is_cancelled(self) -> bool:
        """Check if this job has been cancelled; once the tracker is cancelled, for good.

        :meth:`cancel` ends the job's wait at once while its files may still be running, and the job's teardown then
        clears the flag ``cancel_check`` reads. The work on those files (a worker, a checking thread) is handed this
        check instead of ``cancel_check``, so a step that didn't look in those milliseconds still sees the cancel.
        """
        # The job's flag first: one read False because the teardown cleared it comes after ``cancel`` set ``cancelled``.
        if self.cancel_check and self.cancel_check():
            return True
        return self.cancelled

    def record_completion(
        self,
        success: bool,
        worker_display_name: str = "",
        title: str = "",
        canonical_path: str = "",
        node_failure: str = "",
    ) -> None:
        """Record a completed item and fire per-job callbacks.

        Args:
            success: Whether the item succeeded.
            worker_display_name: Display name of the worker for logging.
            title: Media title for logging.
            canonical_path: The item's file, recorded in ``failed_paths`` when it failed.
            node_failure: Why its node couldn't run it, when that is why it failed (kept in ``node_failures``).

        """
        # Increment under the lock and capture the post-increment completion
        # state atomically (the checking stage calls this from many threads).
        with self._counts_lock:
            if success:
                self.successful += 1
            else:
                self.failed += 1
                if canonical_path:
                    self.failed_paths.append(canonical_path)
                    if node_failure:
                        self.node_failures[canonical_path] = node_failure
            is_done = (self.successful + self.failed) >= self.total_items

        # A raising callback must never prevent done_event.set() below — that
        # would strand the job (hang). It also runs in the shared dispatch loop
        # thread (via _check_completions), so an unguarded raise there kills
        # the loop for every job. Swallow + log; completion always proceeds.
        try:
            if self.on_item_complete:
                self.on_item_complete(worker_display_name, title, success)

            self.emit_progress(min_interval=0.5, force=is_done)
        except Exception as exc:
            logger.debug("Job {} completion callback raised (ignored): {}", self.job_id, exc)

        if is_done:
            self.done_event.set()

    def emit_progress(self, min_interval: float, force: bool = False) -> None:
        """Send the job's current progress to its callback — the one path for completions and the periodic emit.

        Emits run one at a time and each reads the counts after taking its turn, so a thread that was slow to
        deliver can't call the callback with an older count ("3/4") after a newer one ("4/4"). What the callback
        does with the call afterwards (the job manager sends each browser event on its own thread) is its own order.

        Args:
            min_interval: Skip the emit when the last one was less than this many seconds ago.
            force: Emit regardless of ``min_interval`` (the job's final completion).
        """
        if not self.progress_callback:
            return
        with self._progress_emit_lock:
            now = time.monotonic()
            if not force and now - self._last_progress_update < min_interval:
                return
            # The counts lock is released before the callback runs: a callback is free to read the tracker.
            with self._counts_lock:
                completed = self.successful + self.failed
                outcome_snapshot = dict(self.outcome_counts)
                cpu_fallback_files = self.cpu_fallback_files
                slow_path = (self.slow_path_files, self.slow_path_interval)
            fraction = 0.0
            if self.in_progress_fraction_getter is not None:
                try:
                    fraction = self.in_progress_fraction_getter()
                except Exception:
                    fraction = 0.0
            percent = ((completed + fraction) / self.total_items * 100) if self.total_items > 0 else 0
            # Push the live per-file outcome BEFORE the progress callback
            # fires, so the file-level footnote (not found, no media
            # parts, …) rides the same throttled job_progress emit.
            self._push_outcome_snapshot(outcome_snapshot)
            self._push_cpu_fallback_files(cpu_fallback_files)
            self._push_slow_path_files(*slow_path)
            self.progress_callback(
                completed,
                self.total_items,
                self.progress_message(completed),
                percent_override=percent,
            )
            self._last_progress_update = now

    def progress_message(self, completed: int | None = None) -> str:
        """The job banner's text, the same from each completion and from the dispatcher's periodic emit.

        Until the first file is picked, no worker is free for the job yet. Until the first item claims a generation
        worker, the job is still sweeping the library (for existing previews, or a kind's own check) — surface that
        rather than "completed", which reads as generation. Flips to the normal label the moment generation begins
        (set in JobDispatcher._assign_tasks).

        Args:
            completed: The count to show, so the text matches the count sent beside it; the live count when omitted.

        Returns:
            E.g. "Waiting for a free worker", "Checking existing previews… 3/10", "Looking up markers… 3/10",
            "3/10 completed", "1 file waiting for another GPU · 3/10 completed" or, while every file left waits for a
            node that is away, "Waiting for a node: nuc: node offline".
        """
        if completed is None:
            completed = self.completed
        if not self.work_started:
            return f"{self.library_prefix}{WAITING_FOR_WORKER}"
        # A file waiting for a GPU has been checked already, so a job whose files all wait is past "Checking".
        if self.generation_started or self.required_gpu_waiting[0]:
            if self.node_wait:
                return f"{self.library_prefix}{self.node_wait}"
            # The note goes first: the job card shows the count on its bar and drops a trailing "3/10 completed".
            waiting = ""
            if self.gpu_waiting:
                files = "file" if self.gpu_waiting == 1 else "files"
                waiting = f"{self.gpu_waiting} {files} waiting for another GPU · "
            count, reasons = self.required_gpu_waiting
            if count:
                files = "file" if count == 1 else "files"
                waiting += f"{count} {files} waiting for a GPU ({', '.join(reasons)}) · "
            return f"{self.library_prefix}{waiting}{completed}/{self.total_items} completed"
        check_label = self.handlers.check_label if self.handlers else "Checking existing previews…"
        return f"{self.library_prefix}{check_label} {completed}/{self.total_items}"

    def _push_outcome_snapshot(self, outcome: dict[str, int]) -> None:
        """Mirror the live per-file outcome breakdown onto the Job.

        Best-effort and called on the progress cadence so the file-level
        footnote updates during the run, not only at completion. A job_manager
        hiccup must never break progress/completion, so it's fully guarded.
        """
        try:
            from ..web.jobs import get_job_manager

            get_job_manager().set_job_outcome(self.job_id, outcome)
        except Exception as exc:
            logger.debug("Could not push live outcome for job {}: {}", self.job_id, exc)

    def _push_cpu_fallback_files(self, count: int) -> None:
        """Mirror the CPU-fallback tally onto the Job, on the progress cadence like the outcome snapshot."""
        if count <= 0:
            return
        try:
            from ..web.jobs import get_job_manager

            get_job_manager().set_job_cpu_fallback_files(self.job_id, count)
        except Exception as exc:
            logger.debug("Could not push the CPU-fallback tally for job {}: {}", self.job_id, exc)

    def _push_slow_path_files(self, count: int, interval: int) -> None:
        """Mirror the slow-path tally onto the Job, on the progress cadence like the CPU-fallback tally."""
        if count <= 0:
            return
        try:
            from ..web.jobs import get_job_manager

            get_job_manager().set_job_slow_path_files(self.job_id, count, interval)
        except Exception as exc:
            logger.debug("Could not push the slow-path tally for job {}: {}", self.job_id, exc)

    def cancel(self) -> None:
        """Mark this job cancelled and drain remaining items.

        Drains BOTH the not-yet-checked queue and the checked-but-not-yet-
        generated queue so the failed tally covers every still-pending item.
        """
        self.cancelled = True
        with self._counts_lock:
            remaining = len(self.check_queue) + len(self.item_queue)
            self.failed_paths.extend(item.canonical_path for item in (*self.check_queue, *self.item_queue))
            self.check_queue.clear()
            self.item_queue.clear()
            if remaining:
                self.failed += remaining
        self.done_event.set()

    def queue_item(self, item: "ProcessableItem", *, front: bool = False) -> bool:
        """Queue a file for the processing workers, unless the job was cancelled or has finished.

        Under ``_counts_lock``, which ``cancel`` clears the queue under. A caller that also needs
        ``JobDispatcher._trackers_lock`` takes it first.

        Args:
            item: The :class:`ProcessableItem`.
            front: Put it first in line: a file given back by a worker.

        Returns:
            Whether it was queued.
        """
        with self._counts_lock:
            if self.cancelled or self.done_event.is_set():
                return False
            if front:
                self.item_queue.appendleft(item)
            else:
                self.item_queue.append(item)
            return True

    def take_check(self) -> Any:
        """Take the next file to check, or None: ``cancel`` can empty the queue after the caller looked at it."""
        with self._counts_lock:
            return self.check_queue.popleft() if self.check_queue else None

    def fold_publishers(self, rows: list[dict]) -> None:
        """Fold one file's per-server rows into the job's totals and save them on the Job.

        Never raises: the caller still has to count the file, exactly once.

        Args:
            rows: The file's publisher rows.
        """
        if not rows:
            return
        from .orchestrator import fold_publisher_rows_into_aggregate

        try:
            with self._counts_lock:
                fold_publisher_rows_into_aggregate(self.publishers_aggregate, rows)
                snapshot = list(self.publishers_aggregate.values())
            from ..web.jobs import get_job_manager

            get_job_manager().set_publishers(self.job_id, snapshot)
        except Exception as exc:
            logger.warning("Could not save the per-server results of job {}: {}", self.job_id, exc)

    def _publish_file_result(
        self, path: str, outcome: ProcessingResult | str, reason: str, worker_name: str, rows: list[dict]
    ) -> None:
        """Save a checked file's per-server totals and its Files-panel row. Never raises.

        Args:
            path: The file.
            outcome: Its outcome.
            reason: The row's reason.
            worker_name: Who the row credits.
            rows: The file's publisher rows.
        """
        from .file_results import notify_file_result

        self.fold_publishers(rows)
        notify_file_result(path, outcome, reason, worker_name, servers=rows)

    def record_check_result(self, item: "ProcessableItem", result: "MultiServerResult") -> None:
        """Record an item decided by the checking stage (no processing worker).

        ``result`` is the :class:`MultiServerResult` from a
        ``check_only=True`` call whose status is terminal (SKIPPED,
        PUBLISHED pending-registration, NO_OWNERS, SKIPPED_FILE_NOT_FOUND, SKIPPED_SOURCE_GONE) —
        i.e. it did NOT need FFmpeg. Folds the same outcome counts +
        per-server publisher rows + Files-panel row + completion that
        ``_merge_worker_outcome`` + ``record_completion`` produce for the
        processing path (it does NOT call them — it writes the equivalent
        data inline), so accounting is identical regardless of which stage
        finished the item. Must run inside ``failure_scope(job_id)`` (the
        caller, ``_run_check``, provides it) so the Files-panel row routes to
        this job. No-op if the job is already done (e.g. cancelled mid-check).
        """
        if self.done_event.is_set():
            return

        # Lazy imports avoid a circular import at module load
        # (orchestrator imports the dispatcher singleton lazily too).
        from .orchestrator import outcome_for_multi_server_status, publisher_rows_from_result

        outcome = outcome_for_multi_server_status(result.status, result.publishers)
        # Same coarse success rule the processing path uses
        # (Worker._process_item): only FAILED and PARTLY_FAILED count as a failure; SKIPPED /
        # NO_MEDIA_PARTS / SKIPPED_FILE_NOT_FOUND / pending all count as done.
        success = outcome not in (ProcessingResult.FAILED, ProcessingResult.PARTLY_FAILED)

        # Publisher rows are best-effort UI attribution — never let a malformed
        # result block the count/completion below.
        try:
            rows = publisher_rows_from_result(
                result, getattr(result, "canonical_path", "") or item.canonical_path, self.registry
            )
        except Exception as exc:
            logger.warning("Could not build publisher rows for {}: {}", item.canonical_path, exc)
            rows = []
        with self._counts_lock:  # concurrent check threads
            if outcome.value in self.outcome_counts:
                self.outcome_counts[outcome.value] += 1
        self._publish_file_result(
            getattr(result, "canonical_path", "") or item.canonical_path,
            outcome,
            (getattr(result, "message", "") or "").strip(),
            CHECK_STAGE_WORKER_NAME,
            rows,
        )

        title = getattr(item, "title", "") or item.canonical_path
        self.record_completion(success, CHECK_STAGE_WORKER_NAME, title, canonical_path=item.canonical_path)

    def record_custom_check_result(self, item: "ProcessableItem", outcome: ItemOutcome) -> None:
        """Record an item a kind's ``check_fn`` finished without a worker.

        Mirrors :meth:`record_check_result` for non-preview kinds: count, fold per-server rows, write the
        Files-panel row, complete. Must run inside ``failure_scope(job_id)``.

        Args:
            item: The :class:`ProcessableItem` the check decided.
            outcome: What ``check_fn`` returned (validated here; an invalid value counts as failed).
        """
        if self.done_event.is_set():
            return

        label = self.handlers.check_worker_label if self.handlers else CHECK_STAGE_WORKER_NAME
        title = getattr(item, "title", "") or item.canonical_path
        valid = normalize_outcome(outcome, self.handlers.outcome_keys if self.handlers else ())
        if valid is not outcome:
            logger.warning(
                "Dispatcher: {} check for {!r} returned {}; counting it as failed.",
                self.kind,
                item.canonical_path,
                valid.message,
            )
        # record_completion must run exactly once whatever happens above it — a skipped completion leaves
        # tracker.wait() blocked forever.
        with self._counts_lock:
            self.outcome_counts[valid.outcome_key] = self.outcome_counts.get(valid.outcome_key, 0) + 1
        try:
            raw_rows = list(valid.publisher_rows or [])
            rows = [row for row in raw_rows if isinstance(row, dict)]
            if len(rows) != len(raw_rows):
                logger.warning(
                    "Dispatcher: dropped {} non-dict publisher row(s) for {!r}",
                    len(raw_rows) - len(rows),
                    item.canonical_path,
                )
            self._publish_file_result(
                item.canonical_path,
                valid.outcome_key,
                valid.message,
                label,
                rows,
            )
        except Exception as exc:
            logger.warning(
                "Dispatcher: recording the {} result for {!r} failed: {}", self.kind, item.canonical_path, exc
            )
        finally:
            self.record_completion(not valid.failed, label, title, canonical_path=item.canonical_path)

    def wait(self, timeout: float | None = None) -> bool:
        """Block until all items are processed.

        Returns:
            True if completed, False if timed out.

        """
        return self.done_event.wait(timeout)

    def get_result(self) -> dict:
        """Return the per-job result dict: counts, failed paths, cancelled flag and outcome counts."""
        with self._counts_lock:
            failed_paths = list(self.failed_paths)
            node_failures = dict(self.node_failures)
        return {
            "completed": self.successful,
            "failed": self.failed,
            "failed_paths": failed_paths,
            "node_failures": node_failures,
            "total": self.total_items,
            "cancelled": self.cancelled,
            "outcome": dict(self.outcome_counts),
        }


def _starts_failure(names: list[str], last_try: str) -> str:
    """Why a file fails whose start its nodes kept failing, naming each of them, and the last try's reason.

    Args:
        names: The nodes that failed its start, in the order they first did.
        last_try: The last failed start's message: the node's own words (its temp folder filling up, say) say what to
            fix.
    """
    if len(names) == 1:
        why = f"node {names[0]} unavailable (it couldn't start the file {MAX_NODE_START_FAILURES} times)"
    else:
        why = f"nodes {', '.join(names[:-1])} and {names[-1]} unavailable (none of them could start the file)"
    return f"{why}. Last try: {last_try}"


def _drops_failure(names: list[str]) -> str:
    """Why a file the nodes kept dropping fails, naming each node behind a drop.

    Args:
        names: The node behind each drop, in order (``MAX_NODE_DROPS`` of them).
    """
    nodes = list(dict.fromkeys(names))
    if len(nodes) == 1:
        return f"node {nodes[0]} unavailable (it dropped the file {len(names)} times)"
    return f"nodes {', '.join(nodes[:-1])} and {nodes[-1]} unavailable (they dropped the file {len(names)} times)"


def _nodes_off(tracker: JobTracker, path: str) -> set[str]:
    """The nodes a file mustn't wait for: those that can't see it, dropped it, or failed to start it.

    A file a GPU couldn't run waits only for another GPU that can take it; a GPU on one of these might never.
    """
    off = set(tracker.excluded_nodes.get(path) or {})
    off.update(tracker.start_waits.get(path) or {})
    if (dropped_on := tracker.dropped_on.get(path)) is not None:
        off.add(dropped_on)
    return off


def _forget_file_limits(tracker: JobTracker, path: str) -> None:
    """Drop a finished file's refused GPUs, routing requirements and node history.

    Left behind, they keep the job on the file-by-file claim path, make queue scans reach past the file and go into
    every checkpoint. A requeued file keeps them: call this only once the file is recorded. Caller holds
    ``_trackers_lock``.
    """
    for per_file in (
        tracker.node_drops,
        tracker.node_start_failures,
        tracker.start_waits,
        tracker.dropped_on,
        tracker.excluded_nodes,
        tracker.sent_back,
        tracker.stays_off,
    ):
        per_file.pop(path, None)
    tracker.gpus_refused.pop(path, None)
    tracker.gpu_errors.pop(path, None)
    tracker.refused_keys.pop(path, None)
    tracker.requirements.pop(path, None)
    tracker.needed.pop(path, None)


def _queue_head(queue: deque, extra: int = 0) -> list:
    """Copy the first EXCLUDED_SCAN_LIMIT queued files, and ``extra`` more.

    ``extra`` is the number of files waiting for another GPU (``JobTracker.gpus_refused``), which sit at the queue's
    front, plus for a sweep (``JobDispatcher._first_free_file``) the files that require a GPU
    (``JobTracker.requirements``), which can sit anywhere in it: without it enough of them would hide every file a
    free worker could take.

    Checking threads append to the queue's right end while it is copied (the copy is made without their lock), and
    even a copy made in C can be interrupted (a garbage collection running finalizers lets another thread in), raising
    "deque mutated during iteration". An
    append never moves the head, so copying again is always right. A cancel can clear the queue after the copy, so
    a delete by the copy's index checks the file is still there first (``_take_queued``).
    """
    while True:
        try:
            return list(itertools.islice(queue, EXCLUDED_SCAN_LIMIT + extra))
        except RuntimeError:
            continue


def _take_queued(tracker: JobTracker, index: int | None, item: Any = None) -> Any:
    """Take a file off ``tracker.item_queue``: the first one (``index`` None), or ``item`` when it is still at
    ``index``.

    Under the tracker's ``_counts_lock``, which ``JobTracker.cancel`` clears the queue under: a cancel landing after
    the caller looked at the queue leaves nothing to take, and appends never move a file's index.

    Returns:
        The file taken, or None when it is no longer there.
    """
    queue = tracker.item_queue
    with tracker._counts_lock:
        if index is None:
            return queue.popleft() if queue else None
        if index < len(queue) and queue[index] is item:
            del queue[index]
            return item
        return None


class JobDispatcher:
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
        self._trackers: dict[str, JobTracker] = {}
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
        for w in worker_pool._snapshot_workers():
            w._done_event = self._worker_done
        # Snapshot of {worker_id: is_busy} from the previous emit pass —
        # used by _emit_worker_updates to detect state changes and
        # bypass the 1Hz throttle when needed (so sub-second tasks
        # don't flicker invisibly).
        self._last_worker_busy_snapshot: dict[int, bool] = {}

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
        self._checks_by_kind: dict[str, int] = {}
        self._checks_in_flight_lock = threading.Lock()
        self._check_pool_started = False
        # Dispatch loop only (monotonic seconds): when a check thread may be tried again after one couldn't start,
        # and when that was last logged.
        self._checks_retry_at = 0.0
        self._checks_warned_at: float | None = None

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
        generators = max(1, len(self.worker_pool._snapshot_workers()))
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
                    "items": [item_descriptor(item) for item in (*tracker.item_queue, *tracker.check_queue)],
                    "state": deepcopy(
                        {
                            "successful": tracker.successful,
                            "failed": tracker.failed,
                            "failed_paths": tracker.failed_paths,
                            "node_failures": tracker.node_failures,
                            "node_drops": tracker.node_drops,
                            "node_start_failures": tracker.node_start_failures,
                            "dropped_on": tracker.dropped_on,
                            "excluded_nodes": tracker.excluded_nodes,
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
        for worker in self.worker_pool._snapshot_workers():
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
                        _forget_file_limits(tracker, canonical_path)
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

    def _requeue_for_another_gpu(self, worker: Worker, tracker: JobTracker, item: "ProcessableItem") -> None:
        """Put a file a GPU couldn't run at the front of its job's queue, for a worker on another GPU.

        The worker gave it back only because a worker on a GPU that hasn't failed the file runs its kind; the file waits
        for one of those (``_claim_worker``), and the GPU that last failed it reruns it on its CPU. The file goes back
        on the queue and ``active_processing`` drops together under ``_trackers_lock``, as ``_requeue_or_fail``'s do.

        Args:
            worker: The worker whose GPU couldn't run it.
            tracker: Its job.
            item: The :class:`ProcessableItem`.
        """
        with self._trackers_lock:
            tracker.gpus_refused.setdefault(item.canonical_path, {})[worker.group_resource] = worker.gpu_label
            if worker.last_task_handed_off is not None:
                tracker.gpu_errors.setdefault(item.canonical_path, {})[worker.group_resource] = (
                    worker.last_task_handed_off
                )
            tracker.refused_keys[item.canonical_path] = frozenset(tracker.gpus_refused[item.canonical_path])
            tracker.queue_item(item, front=True)
            tracker.active_processing = max(0, tracker.active_processing - 1)
        try:
            with logging_for_job(tracker.job_id):
                logger.info(
                    "{} goes back in the queue for another GPU ({} can't decode it)",
                    worker.media_title or item.canonical_path,
                    worker.gpu_label,
                )
        except Exception as exc:  # a log line must never strand the file
            logger.debug("Dispatcher: couldn't log the requeue of {}: {}", item.canonical_path, exc)

    def _requeue_or_fail(
        self, worker: Worker, tracker: JobTracker, item: "ProcessableItem", requeue: NodeRequeue
    ) -> None:
        """Put a file a remote worker gave back at the front of its job's queue, or fail it.

        A node that dropped the file sends it back once; a second drop fails it, except a drop on the node the file
        was handed back to only because no worker elsewhere was free, while one runs its kind: that one isn't counted
        and the file then waits for a worker elsewhere. A start the node never took doesn't count as a drop; it counts
        toward ``MAX_NODE_START_FAILURES`` only once no worker off the nodes that failed the file's start runs its
        kind, and the file goes back to each of those nodes only after ``NODE_START_RETRY_S``, doubled for each start
        that node failed. Either way the node gets no new file until it checks ready
        again, and this file's retry prefers another node or this app. A node that can't see it is left out for that
        file and it goes back for another worker; once no configured worker outside the nodes that can't see it
        remains, it fails. The file goes back on the queue and ``active_processing`` drops together under
        ``_trackers_lock``, so a parking snapshot never misses the file.

        Args:
            worker: The worker that gave it back.
            tracker: Its job.
            item: The :class:`ProcessableItem`.
            requeue: Why.
        """
        path = item.canonical_path
        failure: str | None = None
        dropped = requeue.reason in (REQUEUE_NODE_UNAVAILABLE, REQUEUE_NODE_NOT_STARTED)
        if dropped:
            self.worker_pool.mark_node_suspect(requeue.node_id)
        with self._trackers_lock:
            if dropped:
                tracker.dropped_on[path] = requeue.node_id
            sent_back = tracker.sent_back.pop(path, None) == requeue.node_id
            if (
                requeue.reason == REQUEUE_NODE_UNAVAILABLE
                and sent_back
                and self.worker_pool.runs_kind_outside(
                    tracker.kind, {*tracker.excluded_nodes.get(path, {}), requeue.node_id}
                )
            ):
                tracker.stays_off[path] = requeue.node_id
            elif requeue.reason == REQUEUE_NODE_UNAVAILABLE:
                drops = tracker.node_drops.setdefault(path, [])
                drops.append(requeue.node_name)
                if len(drops) >= MAX_NODE_DROPS:
                    failure = _drops_failure(drops)
            elif requeue.reason == REQUEUE_NODE_NOT_STARTED:
                waits = tracker.start_waits.setdefault(path, {})
                earlier = waits.get(requeue.node_id)
                tries = earlier.failures + 1 if earlier else 1
                wait_s = min(NODE_START_RETRY_S * 2 ** (tries - 1), NODE_START_RETRY_MAX_S)
                waits[requeue.node_id] = StartWait(requeue.node_name, tries, time.monotonic() + wait_s)
                # A worker off those nodes that runs its kind takes the file once it's free, so this try cost nothing.
                if not self.worker_pool.runs_kind_outside(
                    tracker.kind, {*tracker.excluded_nodes.get(path, {}), *waits}
                ):
                    starts = tracker.node_start_failures[path] = tracker.node_start_failures.get(path, 0) + 1
                    if starts >= MAX_NODE_START_FAILURES:
                        failure = _starts_failure([wait.node_name for wait in waits.values()], requeue.message)
            else:
                excluded = tracker.excluded_nodes.setdefault(path, {})
                excluded[requeue.node_id] = requeue.node_name
                if not self.worker_pool.can_run_outside(tracker.kind, excluded):
                    failure = self._not_visible_failure(tracker.kind, excluded)
            if failure is None:
                tracker.queue_item(item, front=True)
                tracker.active_processing = max(0, tracker.active_processing - 1)
        title = worker.media_title or path
        try:
            with logging_for_job(tracker.job_id):
                if failure is None:
                    logger.info("{} goes back in the queue: {}", title, requeue.message)
                else:
                    logger.warning("{} failed: {}", title, failure)
        except Exception as exc:  # a log line must never strand the file
            logger.debug("Dispatcher: couldn't log the requeue of {}: {}", path, exc)
        if failure is None:
            return
        try:
            self._record_failed_item(tracker, item, worker.display_name, failure, node_failure=True)
        finally:
            with self._trackers_lock:
                tracker.active_processing = max(0, tracker.active_processing - 1)

    def _not_visible_failure(self, kind: str, excluded: dict[str, str]) -> str:
        """Why a file fails that no node left can see: the nodes that can't, and any that need someone to act first.

        Args:
            kind: The job kind.
            excluded: Node id -> name of the nodes that can't see the file.
        """
        failure = f"not visible on {', '.join(excluded.values())}"
        stuck = self.worker_pool.stuck_node_members(kind, excluded)
        return f"{failure}; no other worker can take it: {', '.join(stuck)}" if stuck else failure

    def _merge_worker_outcome(self, worker: Worker, tracker: JobTracker) -> None:
        """Merge the latest outcome delta from a worker into the tracker.

        Uses the pre-task baseline snapshot on the worker to compute which
        outcome counters changed during the most recent task.
        """
        delta = worker.last_task_outcome_delta()
        # Under the tracker lock: the checking stage now folds outcome_counts
        # from concurrent check threads, so this dispatch-loop fold must not
        # race them (non-atomic ``+=`` would lose increments → hung job).
        with tracker._counts_lock:
            for key, count in delta.items():
                if count > 0 and key in tracker.outcome_counts:
                    tracker.outcome_counts[key] += count
            if worker.last_task_cpu_fallback:
                tracker.cpu_fallback_files += 1
            if worker.last_task_slow_path_interval is not None:
                tracker.slow_path_files += 1
                tracker.slow_path_interval = worker.last_task_slow_path_interval
        # One fixed-size summary per server on the Job: one row per (file x server) would grow job.publishers
        # without bound. The per-file detail lives in the Files panel's rows.
        tracker.fold_publishers(worker.last_publishers)

    def _assign_tasks(self) -> None:
        """Reserve a compatible job and slot together under a fixed lock order."""
        stranded: list[tuple[JobTracker, Any, str]] = []
        self.worker_pool.refresh_suspect_nodes()
        back_nodes = self._nodes_back_since_drop()
        with self._trackers_lock:
            gpu_waits = any(t.gpus_refused or t.requirements for t in self._trackers.values())
        unstarted = None
        try:
            unstarted = self._assign_tasks_locked(
                stranded, back_nodes, self._frozen_jobs() if gpu_waits else frozenset()
            )
        finally:
            # Failed outside the locks: completion runs the job's callbacks, and a checking thread emitting progress
            # holds the job's emit lock while it asks the pool for the in-progress share.
            if unstarted is not None:
                tracker, worker, item, exc = unstarted
                try:
                    self._fail_unstarted_item(worker, tracker, item, exc)
                finally:
                    with self._trackers_lock:
                        tracker.active_processing = max(0, tracker.active_processing - 1)
            for tracker, item, reason in stranded:
                try:
                    self._record_failed_item(tracker, item, "", reason, node_failure=True)
                finally:
                    with self._trackers_lock:
                        tracker.active_processing = max(0, tracker.active_processing - 1)

    def _nodes_back_since_drop(self) -> frozenset[str]:
        """The nodes behind a queued file's drop that a registry check begun since found ready.

        The others are checked soon: queued files they dropped can wait for them, and an offline node's back-off (up to
        five minutes) would hold those files up after it is back. Asked of the registry before the dispatcher's and
        pool's locks are taken, like the pool's suspect hold.
        """
        with self._trackers_lock:
            dropped = {node for t in self._trackers.values() if t.item_queue for node in t.dropped_on.values()}
            waiting = {
                node
                for t in self._trackers.values()
                if t.dropped_on
                for item in _queue_head(t.item_queue, len(t.gpus_refused))
                if (node := t.dropped_on.get(item.canonical_path)) is not None
            }
        back = frozenset(node for node in dropped if checked_ready_since_drop(node))
        if waiting - back:
            note_waiting_for_nodes(waiting - back)
        return back

    @staticmethod
    def _find_worker(pool: WorkerPool, kind: str, *, cpu_first: bool, **limits: Any) -> Worker | None:
        """Claim a free worker for ``kind`` within ``limits`` (``WorkerPool._find_available_worker``'s); a CPU worker
        first with ``cpu_first``, else a GPU worker first."""
        if cpu_first and (worker := pool._find_available_worker(claim=True, kind=kind, cpu_only=True, **limits)):
            return worker
        return pool._find_available_worker(claim=True, kind=kind, **limits)

    def _claim_worker(
        self,
        tracker: JobTracker,
        stranded: list,
        back_nodes: Collection[str] = (),
        frozen_jobs: Collection[str] = (),
        idle: bool = False,
    ) -> tuple[Worker, Any] | None:
        """Claim a free worker and the first queued file of the job it may run; the caller holds both locks.

        A file some nodes can't see only goes to a worker on another node (or this app). A file a node dropped goes to
        a free worker elsewhere first. Until that node checks ready again, it waits for a worker elsewhere while one
        runs its kind now (busy or not), and goes back to that node only when none does
        (``WorkerPool.runs_kind_outside``). Once the node has checked ready, it goes back there when no worker
        elsewhere is free. A file goes to no node that failed its start until that node's wait (``start_waits``) has
        run out. One that no configured worker can run any more is taken off the queue into ``stranded``
        (counted in ``active_processing`` until it is failed). A worker claimed for a file a cancel has since cleared
        off the queue is given back. A file a GPU couldn't run goes only to a worker on a GPU that hasn't failed it
        while one runs its kind (free, or busy on a job that isn't frozen), so it waits for that GPU and a later file
        takes the free worker; once none does, any worker takes it. A file a routing rule sends to a GPU
        (``requirements``) waits the same way for any GPU worker. A free CPU worker takes a later file meanwhile. Once
        no GPU worker the file can go to runs its kind, any worker takes it. With ``idle``, only the files a ``NEEDS``
        rule matched (``needed``) wait: the free worker has nothing else to do, so it takes a file a rule only prefers
        on a GPU.

        Args:
            tracker: The job.
            stranded: Collects ``(tracker, item, reason)`` to fail once the locks are released.
            back_nodes: The nodes that checked ready since they last dropped a file (:meth:`_nodes_back_since_drop`).
            frozen_jobs: The jobs whose running files are frozen (:meth:`_frozen_jobs`): a GPU busy on one isn't
                waited for.
            idle: No job had a file the free workers could take while the routing rules' preferences held.

        Returns:
            The claimed worker and the file, or None.
        """
        pool = self.worker_pool
        requirements = tracker.needed if idle else tracker.requirements
        if not (tracker.excluded_nodes or tracker.dropped_on or tracker.gpus_refused or requirements):
            worker = pool._find_available_worker(claim=True, kind=tracker.kind)
            if worker is None:
                return None
            item = _take_queued(tracker, None)
            if item is None:
                worker.is_busy = False
                return None
            return worker, item
        now = time.monotonic()
        # Thousands of files can wait for one busy GPU, nearly all with the same GPUs refused (or none), and this runs
        # under both locks on every pass of the dispatch loop: a pass with a free worker sweeps past them in one go
        # (``_first_free_file``), skips the sweep while nothing that could free one has changed, and each answer below
        # is worked out once per pass, not once per file.
        any_node_limits = bool(tracker.excluded_nodes or tracker.dropped_on or tracker.start_waits)
        gpu_waits = bool(tracker.gpus_refused or requirements)
        sweep = gpu_waits and pool._find_available_worker(kind=tracker.kind) is not None
        if gpu_waits and not sweep and not any_node_limits:
            return None  # no free worker for this kind at all
        state = (len(tracker.item_queue), tuple(worker.is_busy for worker in pool.workers))
        all_waiting = tracker.all_waiting[idle]
        if sweep and state == all_waiting.state and now - all_waiting.at < GPU_WAIT_RECHECK_S:
            return None
        # A file that requires a GPU can sit anywhere in the queue, so a sweep reaches past every one of them. With no
        # worker free, a job with node limits still looks at its head file by file: a file there may have no worker
        # left that can run it.
        head = _queue_head(tracker.item_queue, len(tracker.gpus_refused) + (len(requirements) if sweep else 0))
        start = 0
        if sweep:
            first_free = self._first_free_file(tracker, head, frozen_jobs, requirements)
            if first_free is None:
                all_waiting.at, all_waiting.state = now, state
                return None
            start = first_free
            all_waiting.state = None
        other_gpu_runs: dict[tuple[frozenset[str], frozenset[str]], bool] = {}
        no_free_gpu: set[frozenset[str]] = set()
        for index, item in enumerate(itertools.islice(head, start, None), start):
            refused = tracker.gpus_refused.get(item.canonical_path) or {}
            requirement = requirements.get(item.canonical_path)
            excluded = tracker.excluded_nodes.get(item.canonical_path) or {}
            dropped_on = tracker.dropped_on.get(item.canonical_path)
            waits = tracker.start_waits.get(item.canonical_path) or {}
            # A file without node limits of its own finds no free GPU when the last one with its refused GPUs didn't.
            gpu_key = tracker.refused_keys.get(item.canonical_path) if refused else _ANY_GPU if requirement else None
            if gpu_key is not None and gpu_key in no_free_gpu and not (excluded or waits or dropped_on is not None):
                continue
            waiting = {node for node, wait in waits.items() if wait.retry_at > now}
            skip_gpus: dict[str, str] = {}
            gpu_only = False
            gpu_bound = False
            node_limits = False
            if refused or requirement:
                off = frozenset(_nodes_off(tracker, item.canonical_path))
                key = (frozenset(refused), off)
                if key not in other_gpu_runs:
                    other_gpu_runs[key] = pool.runs_kind_on_other_gpu(tracker.kind, refused, off, frozen_jobs)
                if other_gpu_runs[key]:
                    skip_gpus = refused
                    gpu_only = requirement is not None
                    gpu_bound = True
                    node_limits = bool(off)
                    if not off and key[0] in no_free_gpu:
                        continue
            # While files a routing rule sends to a GPU are queued, a file no rule matched takes a free CPU worker
            # first, leaving the GPU to them.
            find = partial(self._find_worker, pool, tracker.kind, cpu_first=requirement is None and bool(requirements))
            worker = None
            if dropped_on is not None:
                avoid = {*excluded, dropped_on}
                worker = find(exclude_nodes=avoid | waiting, exclude_gpus=skip_gpus, gpu_only=gpu_only)
                back = dropped_on in back_nodes and tracker.stays_off.get(item.canonical_path) != dropped_on
                if worker is None and (
                    dropped_on in waiting or (not back and pool.runs_kind_outside(tracker.kind, avoid))
                ):
                    # Back on a node that hasn't answered since it dropped the file, a second drop fails it. The free
                    # worker there takes a later file instead. Once the node has checked ready, a busy worker elsewhere
                    # isn't waited for: it can stay busy for hours (a long film, a file its job's schedule froze),
                    # unless the node dropped the file again when it was handed back (``stays_off``). A file whose
                    # start a node just failed waits out that node's wait whatever its check says.
                    continue
            if worker is None:
                worker = find(exclude_nodes={*excluded, *waiting}, exclude_gpus=skip_gpus, gpu_only=gpu_only)
            if worker is not None:
                if _take_queued(tracker, index, item) is None:
                    worker.is_busy = False
                    return None
                if dropped_on is not None and worker.node_id == dropped_on:
                    tracker.sent_back[item.canonical_path] = dropped_on
                else:
                    tracker.sent_back.pop(item.canonical_path, None)
                return worker, item
            if gpu_bound:
                if not node_limits:
                    no_free_gpu.add(frozenset(skip_gpus))
                continue
            if not excluded and not waiting:
                return None  # no free worker for this kind at all
            if excluded and not pool.can_run_outside(tracker.kind, excluded):
                if _take_queued(tracker, index, item) is None:
                    return None
                tracker.active_processing += 1
                stranded.append((tracker, item, self._not_visible_failure(tracker.kind, excluded)))
                return None
        return None

    def _first_free_file(
        self, tracker: JobTracker, head: list, frozen_jobs: Collection[str], requirements: dict[str, Requirement]
    ) -> int | None:
        """Where ``head``'s first file that doesn't wait for a busy GPU is, or None when every file does.

        Whether a waiting file can go anywhere then turns on its refused GPUs alone (none for a file that requires a GPU
        no GPU has refused, which waits for any GPU), so each distinct set is asked about once and the files are swept
        in one go rather than one by one. A file with node limits of its own may wait for a GPU on a node it can't go
        to, or for none, so it counts as free here, as does a refused file missing from ``refused_keys``:
        :meth:`_claim_worker`'s per-file pass decides those. Caller holds both locks.

        Args:
            tracker: The job.
            head: Its queue's head (``_queue_head``).
            frozen_jobs: The jobs whose running files are frozen (:meth:`_frozen_jobs`).
            requirements: The routing requirements that hold files this pass (``JobTracker.requirements`` or
                ``needed``).

        Returns:
            The index into ``head``, or None.
        """
        pool = self.worker_pool
        paths = list(map(operator.attrgetter("canonical_path"), head))
        keys = list(map(tracker.refused_keys.get, paths))
        limited = {*tracker.excluded_nodes, *tracker.dropped_on, *tracker.start_waits}
        if requirements or limited:
            keys = [
                None if path in limited else _ANY_GPU if key is None and path in requirements else key
                for key, path in zip(keys, paths, strict=True)
            ]
        busy_gpus = {
            key
            for key in set(keys)
            if key is not None
            and pool.runs_kind_on_other_gpu(tracker.kind, key, (), frozen_jobs)
            and pool._find_available_worker(kind=tracker.kind, exclude_gpus=key, gpu_only=True) is None
        }
        free = map(operator.not_, map(busy_gpus.__contains__, keys))
        return next(itertools.compress(itertools.count(), free), None)

    def _assign_tasks_locked(
        self, stranded: list, back_nodes: Collection[str] = (), frozen_jobs: Collection[str] = ()
    ) -> tuple[JobTracker, Worker, Any, Exception] | None:
        """:meth:`_assign_tasks`'s loop; files no worker can run any more go to ``stranded``.

        Returns:
            The file a worker couldn't start, with its job, worker and the error, or None. It is still counted in
            ``active_processing`` and ends the pass, so a process out of threads fails one file per pass.
        """
        self.worker_pool._apply_deferred_removals()
        while True:
            # Pause/cancel callbacks may read settings or job-manager state.
            # Never call them under the pool lock: settings saves reconcile in
            # the opposite order. Workers recheck holds before doing work.
            with self._trackers_lock:
                candidates = list(self._trackers.values())
            candidates = [t for t in candidates if not t.is_paused() and not t.is_cancelled()]
            # Keep compatible selection and reservation atomic with policy
            # edits and parking, revalidating the detached tracker snapshot.
            with self._trackers_lock:
                # The pool lock is taken inside it.
                with self.worker_pool._workers_lock:
                    eligible = sorted(
                        (
                            t
                            for t in candidates
                            if self._trackers.get(t.job_id) is t
                            and not t.done_event.is_set()
                            and not t.park_requested
                            and not t.cancelled
                            and t.item_queue
                        ),
                        key=_pick_order,
                    )
                    chosen = None
                    for tracker in eligible:
                        claimed = self._claim_worker(tracker, stranded, back_nodes, frozen_jobs)
                        if claimed is not None:
                            chosen = (tracker, *claimed)
                            break
                    if chosen is None:
                        # A free worker that no job had a file for takes a file a routing rule only prefers on a GPU,
                        # so no worker sits idle while such a file waits.
                        for tracker in eligible:
                            if len(tracker.needed) < len(tracker.requirements):
                                claimed = self._claim_worker(tracker, stranded, back_nodes, frozen_jobs, idle=True)
                                if claimed is not None:
                                    chosen = (tracker, *claimed)
                                    break
                    if chosen is None:
                        return None
                    tracker, worker, item = chosen
                    tracker.active_processing += 1
                    tracker.generation_started = True
                    # Its last wait message is stale now; the next check, up to NODE_WAIT_CHECK_S away, would be late.
                    tracker.node_wait = ""
                    if item.canonical_path in tracker.gpus_refused:
                        tracker.gpu_waiting = max(0, tracker.gpu_waiting - 1)
                    self._stamp_pick(tracker)
                    requirement = tracker.requirements.get(item.canonical_path)
                    progress_callback = partial(self.worker_pool._update_worker_progress, worker)
                    try:
                        worker.assign_task(
                            item,
                            tracker.config,
                            tracker.registry,
                            progress_callback=progress_callback,
                            job_id=tracker.job_id,
                            cancel_check=tracker.is_cancelled,
                            pause_check=tracker.freeze_check,
                            process_fn=tracker.handlers.process_fn if tracker.handlers else None,
                            outcome_keys=tracker.handlers.outcome_keys if tracker.handlers else None,
                            pickup_fn=tracker.handlers.pickup_fn if tracker.handlers else None,
                            gpus_refused=tracker.gpus_refused.get(item.canonical_path),
                            gpu_error=(tracker.gpu_errors.get(item.canonical_path) or {}).get(worker.group_resource),
                            other_gpu_runs=partial(
                                self._other_gpu_runs,
                                tracker.kind,
                                exclude_nodes=frozenset(_nodes_off(tracker, item.canonical_path)),
                            ),
                        )
                    except Exception as exc:
                        return tracker, worker, item, exc
                    logger.debug(
                        "Dispatch: assigned canonical item {!r} (job {}) to {}",
                        item.canonical_path,
                        tracker.job_id[:8],
                        worker.display_name,
                    )
            if requirement is not None:
                self._log_routing(tracker, worker, item, requirement)

    def _log_routing(
        self, tracker: JobTracker, worker: Worker, item: "ProcessableItem", requirement: Requirement
    ) -> None:
        """Log where a file a routing rule matched went, in its job's log. Called without the dispatcher's locks.

        DEBUG when its worker offers what the file wants. Otherwise INFO for a file a rule prefers on a GPU, and WARNING
        for one a rule needs on a GPU: no GPU worker runs previews (it is paused, outside its hours or switched off).

        Args:
            tracker: The file's job.
            worker: The worker it went to.
            item: The :class:`ProcessableItem`.
            requirement: What its routing rules want.
        """
        title = getattr(item, "title", "") or item.canonical_path
        try:
            with logging_for_job(tracker.job_id):
                if worker.worker_type == "GPU":
                    logger.debug(
                        "{} goes to {}, as its routing rule asks ({})", title, worker.display_name, requirement.reason
                    )
                elif requirement.needs:
                    logger.warning(
                        "{} needs a GPU ({}), but no GPU worker can take it, so {} does. It will be slow, and its "
                        "thumbnails may come out wrong.",
                        title,
                        requirement.reason,
                        worker.display_name,
                    )
                else:
                    logger.info(
                        "{} prefers a GPU ({}), but none was free, so {} takes it.",
                        title,
                        requirement.reason,
                        worker.display_name,
                    )
        except Exception as exc:  # a log line must never stop files being assigned
            logger.debug("Dispatcher: couldn't log where {} went: {}", item.canonical_path, exc)

    def _fail_unstarted_item(
        self, worker: Worker, tracker: JobTracker, item: "ProcessableItem", exc: Exception
    ) -> None:
        """Count an item its worker couldn't start as failed, with its Files-panel row, and give the worker back.

        Called with no dispatcher or pool lock held: recording it runs the job's callbacks.

        Left to the worker, its never-started thread reads as finished: the item counted as failed with no outcome and
        no row saying why.

        Args:
            worker: The worker the item was assigned to.
            tracker: The item's job.
            item: The :class:`ProcessableItem`.
            exc: What ``assign_task`` raised (a thread that couldn't start).
        """
        reason = f"{worker.display_name} couldn't start on this file ({type(exc).__name__}: {exc})"
        logger.error(
            "{} couldn't start on {!r} (job {}): {}: {}. Counted as failed.",
            worker.display_name,
            item.canonical_path,
            tracker.job_id[:8],
            type(exc).__name__,
            exc,
        )
        # A worker already running a task of its own (assign_task refused it) keeps that task.
        if not worker.running_a_task():
            worker.current_task = None
            worker.is_busy = False
        self._record_failed_item(tracker, item, worker.display_name, reason)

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
            _forget_file_limits(tracker, item.canonical_path)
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
            eligible.sort(key=_pick_order)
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
        from .worker import unregister_job_thread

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
            unregister_job_thread()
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

        from ..processing.generator import failure_scope
        from ..processing.multi_server import MultiServerStatus, process_canonical_path
        from .worker import register_job_thread, resolve_per_item_pin, resolve_per_item_regenerate

        # Register under the job so the per-job log captures the check's
        # Dispatch / Owners-resolved lines (mirrors the processing worker).
        register_job_thread(tracker.job_id)
        per_item_pin = resolve_per_item_pin(tracker.config, item, tracker.registry)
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
                    regenerate=resolve_per_item_regenerate(tracker.config, item),
                    check_only=True,
                )

                if result.status is MultiServerStatus.NEEDS_GENERATION:
                    self._queue_for_generation(
                        tracker, item, getattr(result, "canonical_path", "") or item.canonical_path
                    )
                elif not tracker.done_event.is_set():
                    tracker.record_check_result(item, result)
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
        """Queue a checked preview file for the processing workers, unless its job was cancelled or finished meanwhile.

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
        if requirement is None:
            tracker.queue_item(item)
            return
        # The counts lock is taken after _trackers_lock, as in _take_queued.
        with self._trackers_lock, tracker._counts_lock:
            if tracker.cancelled or tracker.done_event.is_set():
                return
            tracker.requirements[item.canonical_path] = requirement
            if requirement.needs:
                tracker.needed[item.canonical_path] = requirement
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
            for worker in pool._snapshot_workers()
            if not worker._pending_removal and (worker.allowed_job_types is None or kind in worker.allowed_job_types)
        }
        return on_gpu == {True, False}

    def _run_custom_check(self, tracker: JobTracker, item: "ProcessableItem") -> None:
        """Check stage for a non-preview kind: terminal outcome → record; None or an exception → worker queue.

        Args:
            tracker: Tracker of the job the item belongs to (``tracker.handlers`` is set).
            item: The :class:`ProcessableItem` to check.
        """
        from ..processing.generator import failure_scope
        from .worker import register_job_thread

        register_job_thread(tracker.job_id)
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
            tracker.record_custom_check_result(item, outcome)

    def _stamp_pick(self, tracker: JobTracker) -> None:
        """Record that one of the job's files was just handed to a worker. Call with ``_trackers_lock`` held."""
        self._pick_counter += 1
        tracker.last_picked = self._pick_counter
        tracker.work_started = True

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

    def _emit_worker_updates(self) -> None:
        """Emit worker status updates for all active trackers.

        Normally 1Hz throttled to keep SocketIO traffic light, BUT when
        any worker has changed state (busy↔idle) since the last emit,
        we override the throttle and emit immediately. Without the
        override, sub-second tasks (skip-cached BIF exists, frame-cache
        hits) flickered "processing → idle" inside a single 1Hz window
        and the user saw NO worker activity at all.
        """
        now = time.monotonic()
        with self._trackers_lock:
            active = [t for t in self._trackers.values() if not t.done_event.is_set()]
        # Build a snapshot of (worker_id → is_busy) so we can detect
        # state changes regardless of which worker is doing what for
        # which tracker. Cheap — same lock as the worker_pool snapshot.
        current_busy = {w.worker_id: bool(w.is_busy) for w in self.worker_pool._snapshot_workers()}
        state_changed = current_busy != self._last_worker_busy_snapshot
        worker_statuses: list[dict] | None = None  # the same for every job: built once, for the first one due
        for tracker in active:
            throttle_ok = now - tracker._last_worker_update >= 1.0
            if tracker.worker_callback and (throttle_ok or state_changed):
                if worker_statuses is None:
                    worker_statuses = self._build_worker_statuses()
                tracker.worker_callback(worker_statuses)
                tracker._last_worker_update = now
        # Save the new state for the next loop iteration's diff.
        self._last_worker_busy_snapshot = current_busy

    def _emit_progress_updates(self) -> None:
        """Emit periodic progress updates for active trackers.

        Factors in per-file progress from busy workers so the job-level
        percentage reflects in-progress work instead of staying at 0%
        until the first file completes.
        """
        with self._trackers_lock:
            active = [t for t in self._trackers.values() if not t.done_event.is_set()]
        now = time.monotonic()
        for tracker in active:
            # Only nodes fill excluded_nodes and dropped_on, only GPUs that failed a file fill gpus_refused, and only
            # the routing rules a job's settings switch on fill requirements.
            if not (tracker.excluded_nodes or tracker.dropped_on or tracker.gpus_refused or tracker.requirements):
                tracker.node_wait = ""
                tracker.gpu_waiting = 0
                tracker.required_gpu_waiting = (0, ())
            elif now - tracker.node_wait_checked_at >= NODE_WAIT_CHECK_S:
                tracker.node_wait_checked_at = now
                tracker.node_wait = self._node_wait(tracker)
                tracker.gpu_waiting = self._gpu_waiting(tracker)
                was_waiting = tracker.required_gpu_waiting[0]
                tracker.required_gpu_waiting = self._required_gpu_waiting(tracker)
                count, reasons = tracker.required_gpu_waiting
                if count and not was_waiting:
                    with logging_for_job(tracker.job_id):
                        files = "1 file is" if count == 1 else f"{count} files are"
                        logger.debug("{} waiting for a GPU worker ({})", files, ", ".join(reasons))
            tracker.emit_progress(min_interval=PROGRESS_EMIT_INTERVAL_S)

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

    def _other_gpu_runs(self, kind: str, exclude_gpus: Collection[str], exclude_nodes: Collection[str] = ()) -> bool:
        """``WorkerPool.runs_kind_on_other_gpu`` for a worker deciding whether to hand its file on, frozen jobs and all.

        Called from the worker's thread with no lock held.
        """
        return self.worker_pool.runs_kind_on_other_gpu(kind, exclude_gpus, exclude_nodes, self._frozen_jobs())

    def _gpu_waiting(self, tracker: JobTracker) -> int:
        """How many of the job's queued files wait for another GPU; they sit at the queue's head (``appendleft``)."""
        with self._trackers_lock:
            if not tracker.gpus_refused:
                return 0
            head = _queue_head(tracker.item_queue, len(tracker.gpus_refused))
            return sum(map(tracker.gpus_refused.__contains__, map(operator.attrgetter("canonical_path"), head)))

    def _required_gpu_waiting(self, tracker: JobTracker) -> tuple[int, tuple[str, ...]]:
        """How many of the job's queued files require a GPU while a GPU worker runs their kind, and their reasons.

        A file that a GPU also refused is counted as waiting for another GPU instead (:meth:`_gpu_waiting`). The whole
        queue is read, once per ``NODE_WAIT_CHECK_S``: these files can sit anywhere in it.

        Args:
            tracker: The job.

        Returns:
            The count, and each distinct reason in queue order.
        """
        with self._trackers_lock:
            if not tracker.requirements:
                return 0, ()
            required, refused = tracker.requirements, tracker.gpus_refused
            reasons = [
                required[path].reason
                for path in map(
                    operator.attrgetter("canonical_path"), _queue_head(tracker.item_queue, len(tracker.item_queue))
                )
                if path in required and path not in refused
            ]
        # Asked of the pool after the dispatcher's lock is released, as _node_wait asks it.
        if not reasons or not self.worker_pool.runs_kind_on_other_gpu(
            tracker.kind, (), frozen_jobs=self._frozen_jobs()
        ):
            return 0, ()
        return len(reasons), tuple(dict.fromkeys(reasons))

    def _node_wait(self, tracker: JobTracker) -> str:
        """Why the job's queued files all wait for workers that are away, or ``""`` when any of them can run now.

        Each file some nodes can't see waits for a worker off those nodes. When nothing of the job runs and every
        member left for each file is outside its hours, offline or still connecting, the job only waits for them. A
        file a node dropped waits for that node until it checks ready again (``_claim_worker``). A file a GPU couldn't
        run waits for a worker on another GPU while one runs its kind.

        Args:
            tracker: The job.

        Returns:
            ``capacity_wait_message``'s wording for each distinct wait, or "Waiting for another GPU: …", joined by
            "; ", or "".
        """
        from .group_runtime import capacity_wait_message

        with self._trackers_lock:
            if tracker.active_processing or tracker.active_checks or tracker.check_queue:
                return ""
            waits: list[tuple[frozenset[str], str | None]] = []
            gpu_waits: list[tuple[Any, dict[str, str]]] = []
            for item in _queue_head(tracker.item_queue, len(tracker.gpus_refused)):
                excluded = tracker.excluded_nodes.get(item.canonical_path) or {}
                dropped_on = tracker.dropped_on.get(item.canonical_path)
                refused = tracker.gpus_refused.get(item.canonical_path)
                if refused and not excluded and dropped_on is None and item.canonical_path not in tracker.start_waits:
                    gpu_waits.append((item, dict(refused)))
                    continue
                if not excluded and dropped_on is None:
                    return ""
                waits.append((frozenset(excluded), dropped_on))
        # The pool lock only copies its snapshot, taken after the dispatcher's lock is released.
        messages = []
        by_gpus: dict[tuple[tuple[str, str], ...], list] = {}
        for item, refused in gpu_waits:
            by_gpus.setdefault(tuple(sorted(refused.items())), []).append(item)
        frozen_jobs = self._frozen_jobs() if by_gpus else frozenset()
        for gpus, items in by_gpus.items():
            if not self.worker_pool.runs_kind_on_other_gpu(tracker.kind, dict(gpus), frozen_jobs=frozen_jobs):
                return ""
            what = (
                items[0].title or os.path.basename(items[0].canonical_path)
                if len(items) == 1
                else f"{len(items)} files"
            )
            messages.append(f"Waiting for another GPU: {' and '.join(name for _r, name in gpus)} can't decode {what}")
        for excluded_ids, dropped_on in dict.fromkeys(waits):
            if dropped_on is not None and not checked_ready_since_drop(dropped_on):
                note_waiting_for_nodes({dropped_on})
                name = self.worker_pool._node_hardware.node_name(dropped_on)
                messages.append(f"Waiting for a node: {name}: checking it again")
                continue
            if not excluded_ids:
                return ""
            capacity = self.worker_pool.capacity_outside(tracker.kind, excluded_ids)
            if capacity is None or capacity["open"]:
                return ""
            messages.append(capacity_wait_message(capacity))
        return "; ".join(dict.fromkeys(messages))

    def _get_in_progress_fraction(self, job_id: str) -> float:
        """Sum fractional progress of workers busy on a specific job.

        Each busy worker contributes its per-file progress as a fraction
        of one item (e.g. a worker at 60% contributes 0.6).

        Args:
            job_id: Job identifier to match against workers.

        Returns:
            Sum of fractional item progress across busy workers.
        """
        fraction = 0.0
        for worker in self.worker_pool._snapshot_workers():
            with self.worker_pool._progress_lock:
                is_busy = worker.is_busy
                wjob = worker.current_job_id
                pct = worker.progress_percent
            if is_busy and wjob == job_id and pct > 0:
                fraction += pct / 100.0
        return fraction

    def _build_worker_statuses(self) -> list[dict]:
        """Build the worker status list for the worker_callback.

        A worker on a node is named ``"<node> · <label>"`` and numbered among that node's own workers, so this app's
        labels stay the same whether or not nodes are in use. Each row carries ``node`` (``{"id", "name"}``, ``None``
        for this app) and ``node_state`` (the node's registry state).
        """
        all_workers = self.worker_pool._snapshot_workers()
        nodes = self.worker_pool._node_hardware

        type_counters: dict[tuple[str | None, str], int] = {}
        worker_type_index: dict[int, int] = {}
        for w in all_workers:
            counter_key = (worker_node_id(w), w.worker_type)
            type_counters[counter_key] = type_counters.get(counter_key, 0) + 1
            worker_type_index[w.worker_id] = type_counters[counter_key]
        # The number the dashboard shows. worker_id never resets, so a group removed and added again would read #7 #8.
        # Type and node keep a pool without groups (every group_id None) numbered as its idle rows are.
        member_counters: dict[tuple[str | None, str | None, str | None, str], int] = {}
        slot_numbers: dict[int, int] = {}
        for w in sorted(all_workers, key=lambda w: w.worker_id):
            member_key = (w.group_id, w.member_id, worker_node_id(w), w.worker_type)
            member_counters[member_key] = member_counters.get(member_key, 0) + 1
            slot_numbers[w.worker_id] = member_counters[member_key]

        statuses = []
        for worker in all_workers:
            with self.worker_pool._workers_lock, self.worker_pool._progress_lock:
                progress_data = worker.get_progress_data()
                is_busy = worker.is_busy
                # A reserved worker has no task yet and may retain its previous task's fields.
                has_task = is_busy and worker.current_task is not None
                job_id = worker.current_job_id if has_task else None
                current_file = worker.current_task if has_task else ""
                current_title = worker.media_title if has_task else ""
                ffmpeg_started = worker.ffmpeg_started if has_task else False
                current_phase = worker.current_phase if has_task else ""
                group_id, group_name, group_resource = worker.group_id, worker.group_name, worker.group_resource
                fallback_active = worker.fallback_active
                task_ended_at = worker.task_ended_at
                fallback_title = worker.media_title or ""
                fallback_reason = worker.fallback_reason
                member_id = worker.member_id
                retiring = worker._pending_removal
                node_id = worker_node_id(worker)

            idx = worker_type_index[worker.worker_id]
            # Shared label helpers, as the idle rows of /api/jobs/workers use.
            if worker.worker_type == "GPU":
                device_label = friendly_device_label(
                    {"name": worker.gpu_name or ""},
                    worker.gpu_device,
                    worker.gpu,
                )
                display_name = gpu_worker_label(idx, device_label)
            else:
                display_name = cpu_worker_label(idx)
            node = None
            if node_id:
                # The pool's latest registry read, not the name the worker was created with, so a rename shows.
                node_name = nodes.node_name(node_id) if node_id in nodes.views else worker.node_name
                node = {"id": node_id, "name": node_name or node_id}
                display_name = node_worker_label(node["name"], display_name)

            # Shown after the file ends only long enough for the next polls to see it (a quick CPU rerun ends
            # inside one): an idle worker would otherwise say "CPU fallback" until its next file, however long.
            shown_for = FALLBACK_SHOWN_AFTER_S - (time.monotonic() - task_ended_at)
            fallback_active = fallback_active and (is_busy or shown_for > 0)
            statuses.append(
                {
                    "worker_id": worker.worker_id,
                    "slot_number": slot_numbers[worker.worker_id],
                    "worker_type": worker.worker_type,
                    "group_id": group_id,
                    "member_id": member_id,
                    "group_name": group_name,
                    "group_resource": group_resource,
                    "retiring": retiring,
                    "worker_name": display_name,
                    "status": "processing" if is_busy else "idle",
                    "job_id": job_id,
                    "current_file": current_file,
                    "current_title": current_title,
                    "progress_percent": (progress_data["progress_percent"] if has_task else 0),
                    "speed": progress_data["speed"] if has_task else "0.0x",
                    "remaining_time": (progress_data["remaining_time"] if has_task else 0.0),
                    "fallback_active": fallback_active,
                    "fallback_reason": fallback_reason,
                    # The fallback file's title outlives is_busy: a quick CPU rerun ends before the next poll.
                    "fallback_title": fallback_title if fallback_active else "",
                    "fallback_until": time.time() + shown_for if fallback_active and not is_busy else None,
                    # ffmpeg_started + current_phase drive the UI's pre-FFmpeg branch; without them
                    # the card renders "Working…" and hides the speed/ETA chips for the whole run.
                    "ffmpeg_started": ffmpeg_started,
                    "current_phase": current_phase,
                    "chapter_progress": progress_data.get("chapter_progress") if has_task else None,
                    "node": node,
                    "node_state": nodes.node_state(node_id) if node_id else None,
                    "node_cause": nodes.node_cause(node_id) if node_id else None,
                }
            )
        return statuses

    def _cleanup_done_trackers(self) -> None:
        """Remove trackers that have been done for a while to free memory.

        Keeps done trackers for 60 seconds so callers can still read
        results via ``get_result()`` before they are garbage-collected.
        """
        with self._trackers_lock:
            done_ids = [jid for jid, t in self._trackers.items() if t.done_event.is_set()]
            for jid in done_ids:
                still_referenced = any(
                    w.current_job_id == jid and w.is_busy for w in self.worker_pool._snapshot_workers()
                )
                if not still_referenced:
                    tracker = self._trackers[jid]
                    if tracker._done_at is None:
                        tracker._done_at = time.monotonic()
                    elif time.monotonic() - tracker._done_at > 60:
                        del self._trackers[jid]

    def _all_idle(self) -> bool:
        """Check if there is no work left (no items, no busy workers)."""
        if self.worker_pool.has_busy_workers():
            return False
        with self._checks_in_flight_lock:
            if self._checks_in_flight > 0:
                return False
        with self._trackers_lock:
            for tracker in self._trackers.values():
                if not tracker.done_event.is_set():
                    return False
        return True

    def _log_progress(self) -> None:
        """Log aggregate progress across all active jobs."""
        with self._trackers_lock:
            active = [t for t in self._trackers.values() if not t.done_event.is_set()]
        if not active:
            return
        for tracker in active:
            completed, total = tracker.completed, tracker.total_items
            if tracker._last_logged_progress == (completed, total):
                continue
            tracker._last_logged_progress = (completed, total)
            pct = int(completed / total * 100) if total > 0 else 0
            logger.info("Dispatcher progress: job {} {}/{} ({}%)", tracker.job_id[:8], completed, total, pct)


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

    A new pool is sized by ``initial_pool_sizes`` and then by the worker groups, as the preview scan path does; an
    existing one is reconciled to the current GPU selection.

    Args:
        config: The job's config (``gpu_threads``, ``cpu_threads``).
        selected_gpus: ``(gpu_type, device, info)`` tuples for the enabled GPUs.

    Returns:
        The process-wide :class:`JobDispatcher`.
    """
    global _dispatcher
    from .group_runtime import initial_pool_sizes, refresh_worker_groups

    selected = list(selected_gpus or [])
    created = False
    with _dispatcher_lock:
        if _dispatcher is None:
            pool = WorkerPool(selected_gpus=selected, **initial_pool_sizes(config, selected))
            _dispatcher = JobDispatcher(pool)
            created = True
        existing = _dispatcher
    if not refresh_worker_groups(existing.worker_pool, config, selected, force=True) and selected:
        try:
            existing.worker_pool.reconcile_gpu_workers(selected)
        except Exception as exc:
            logger.opt(exception=True).warning(
                "Could not match the workers to the GPU settings, so the job runs with the workers already there: {}",
                exc,
            )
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
