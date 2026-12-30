"""One job's queues, counts and per-file records inside the dispatcher."""

import itertools
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any, NamedTuple

from loguru import logger

from ..config import Config
from ..job_kinds import JOB_KIND_PREVIEWS, PRIORITY_NORMAL, ItemOutcome, KindHandlers, normalize_outcome
from ..processing.failures import ProcessingResult
from ..processing.ffmpeg_exits import CodecNotSupportedError
from ..processing.file_waits import FileMustWait
from ..web import jobs
from .routing import Requirement

if TYPE_CHECKING:
    from ..processing.publish_results import MultiServerResult
    from ..processing.types import ProcessableItem
    from ..servers import ServerRegistry

_submission_counter_lock = threading.Lock()
_submission_counter = 0
# The "worker" a preview file finished by the checking stage (no FFmpeg) is credited to.
CHECK_STAGE_WORKER_NAME = "Library scan"
# What a submitted job shows until the first of its files is picked.
WAITING_FOR_WORKER = "Waiting for a free worker"
# How far down a job's queue the dispatcher looks for a file a free worker may run, when files at the front can't run
# on that worker's node.
EXCLUDED_SCAN_LIMIT = 64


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


@dataclass
class FileState:
    """What a job remembers about one unfinished file that a worker gave back (``JobTracker.files``)."""

    # The name of the node behind each drop.
    node_drops: list[str] = field(default_factory=list)
    # How many of its never-taken starts counted toward ``MAX_NODE_START_FAILURES``.
    node_start_failures: int = 0
    # Each node that failed its start (node id -> its wait), so its retry avoids every node whose wait hasn't run out,
    # not only the last one. Not checkpointed: a resumed file starts with no waits.
    start_waits: dict[str, StartWait] = field(default_factory=dict)
    # The node that last dropped it or failed to start it: its retry goes elsewhere when it can.
    dropped_on: str | None = None
    # The nodes (id -> name) that can't see it.
    excluded_nodes: dict[str, str] = field(default_factory=dict)
    # The node that dropped it and was handed it again, and one that then dropped it while a worker elsewhere runs its
    # kind: that drop isn't counted, and it waits for a worker elsewhere from then on (a node that passes its idle
    # checks but drops files under load would fail every file).
    sent_back: str | None = None
    stays_off: str | None = None
    # The GPUs that couldn't run it (the worker's ``group_resource`` -> GPU name): its retry waits for a worker on
    # another GPU while one runs its kind. Not checkpointed: a resumed file tries its first GPU again, a few seconds
    # lost.
    gpus_refused: dict[str, str] = field(default_factory=dict)
    # Each of those GPUs' error: one that gets the file back later, after the GPU it waited for went away, reruns it on
    # its CPU without trying its GPU again.
    gpu_errors: dict[str, CodecNotSupportedError] = field(default_factory=dict)
    # A held run of it already counted in ``cpu_fallback_files``.
    cpu_fallback_counted: bool = False
    # It was held and released, so a worker it still needs takes it first. Not checkpointed.
    released: bool = False
    # What it waits for while it is held, and what is left of it once it goes on. Not checkpointed, and dropped when
    # the job is cancelled or parked, as when a worker is stopped part way: a resumed job runs the file from the start,
    # which finds the previews already made unless the job remakes them all.
    wait: FileMustWait | None = None


# What ``JobTracker.file_state`` answers for a file no worker has given back. Shared, so never written to.
_NO_HISTORY = FileState()


def _next_submission_order() -> int:
    """Return a monotonically increasing submission sequence number."""
    global _submission_counter
    with _submission_counter_lock:
        _submission_counter += 1
        return _submission_counter


def pick_order(tracker: "JobTracker") -> tuple[int, int, int]:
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
        # directly. Files are added (``queue_item``) and taken (``take_queued``) under ``_counts_lock``, because
        # ``cancel`` clears it from a web thread under that lock.
        self.item_queue: deque = deque()
        # Files waiting to be tried again (``ItemOutcome.retry_in_s``), or for Plex or another job, which can end sooner
        # (``FileState.wait``), as ``(monotonic due time, item)``: unfinished, and outside both queues so no worker is
        # offered one early. Guarded by ``_counts_lock``.
        self.held: list[tuple[float, Any]] = []
        # Path -> what is remembered about a file a worker gave back, until it is recorded. Written under the
        # dispatcher's ``_trackers_lock``.
        self.files: dict[str, FileState] = {}
        # The paths in ``files`` that a node dropped, failed to start or can't see: the dispatch loop asks whether
        # there are any on every pass, too often to walk ``files``.
        self.node_limited: set[str] = set()
        # What the queued or running files need from their worker, from the job's routing rules (``jobs.routing``).
        # GPU is the only capability: such a file waits for a GPU worker it can go to while one runs the job's kind,
        # even a busy one, and goes to any worker once none does. Set as the file is queued and dropped when it
        # finishes, under ``_trackers_lock``. Not checkpointed: a resumed job checks its files again.
        self.requirements: dict[str, Requirement] = {}
        # The ones a ``NEEDS`` rule matched: what's left of ``requirements`` for a worker with nothing else to do
        # (``JobDispatcher._assign_tasks_locked``'s second pass). Kept with ``requirements``.
        self.needed: dict[str, Requirement] = {}
        # Each file's refused GPUs (``FileState.gpus_refused``) as one frozenset: ``JobDispatcher._first_free_file``
        # sweeps thousands of waiting files by it, and these are the files that wait for another GPU.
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
        # Files that needed a slow decode because their snapshot frames were further apart than the thumbnail interval
        # (guarded by _counts_lock), and the interval they ran with; the job summary's "much slower to process" note.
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
        self._shown_percent = 0.0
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
            for path, names in carried_state.get("node_drops", {}).items():
                self.file_record(path).node_drops = list(names)
            for path, starts in carried_state.get("node_start_failures", {}).items():
                self.file_record(path).node_start_failures = starts
            for path, node_id in carried_state.get("dropped_on", {}).items():
                self.node_record(path).dropped_on = node_id
            for path, nodes in carried_state.get("excluded_nodes", {}).items():
                self.node_record(path).excluded_nodes = dict(nodes)
            for path in carried_state.get("cpu_fallback_counted", []):
                self.file_record(path).cpu_fallback_counted = True
            self.outcome_counts.update(carried_state.get("outcome_counts", {}))
            self.publishers_aggregate = dict(carried_state.get("publishers_aggregate", {}))
            self.cpu_fallback_files = int(carried_state.get("cpu_fallback_files", 0))
            self.slow_path_files = int(carried_state.get("slow_path_files", 0))
            self.slow_path_interval = int(carried_state.get("slow_path_interval", 0))
            self.total_items = len(items) + self.successful + self.failed

    def file_state(self, path: str) -> FileState:
        """What is remembered about a file, to read only."""
        return self.files.get(path, _NO_HISTORY)

    def file_record(self, path: str) -> FileState:
        """A file's record, to write to. Caller holds the dispatcher's ``_trackers_lock``."""
        record = self.files.get(path)
        if record is None:
            record = self.files[path] = FileState()
        return record

    def node_record(self, path: str) -> FileState:
        """:meth:`file_record`, for a file a node dropped, failed to start or can't see."""
        self.node_limited.add(path)
        return self.file_record(path)

    def forget_file(self, path: str) -> None:
        """Drop a finished file's history and routing requirements.

        Left behind, they keep the job on the file-by-file claim path, make queue scans reach past the file and go into
        every checkpoint. A requeued file keeps them: call this only once the file is recorded. Caller holds the
        dispatcher's ``_trackers_lock``.
        """
        self.files.pop(path, None)
        self.node_limited.discard(path)
        self.refused_keys.pop(path, None)
        self.requirements.pop(path, None)
        self.needed.pop(path, None)

    def saved_node_history(self) -> dict[str, dict]:
        """The files' history in the shape a checkpoint saves it. Caller holds ``_trackers_lock``."""
        files = self.files.items()
        history: dict[str, dict] = {
            "node_drops": {path: record.node_drops for path, record in files if record.node_drops},
            "node_start_failures": {
                path: record.node_start_failures for path, record in files if record.node_start_failures
            },
            "dropped_on": {path: record.dropped_on for path, record in files if record.dropped_on is not None},
            "excluded_nodes": {path: record.excluded_nodes for path, record in files if record.excluded_nodes},
        }
        # Only when a file has it, so a checkpoint of a job with none reads the same as one saved without the key.
        if counted := {path: True for path, record in files if record.cpu_fallback_counted}:
            history["cpu_fallback_counted"] = counted
        return history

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
            # A finished file is counted a moment after its worker is free, and a CPU rerun starts its file again:
            # neither moves the job's bar back.
            percent = self._shown_percent = max(percent, self._shown_percent)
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
            return WAITING_FOR_WORKER
        held = len(self.held)
        if held and not (self.item_queue or self.check_queue or self.active_processing or self.active_checks):
            files = "file" if held == 1 else "files"
            waits = [self.file_state(item.canonical_path).wait for _at, item in list(self.held)]
            why = sorted({f"for {wait.waits_for}" if wait is not None else "to be tried again" for wait in waits})
            return f"{held} {files} waiting {' and '.join(why)} · {completed}/{self.total_items} completed"
        # A file waiting for a GPU has been checked already, so a job whose files all wait is past "Checking".
        if self.generation_started or self.required_gpu_waiting[0]:
            if self.node_wait:
                return self.node_wait
            # The note goes first: the job card shows the count on its bar and drops a trailing "3/10 completed".
            waiting = ""
            if self.gpu_waiting:
                files = "file" if self.gpu_waiting == 1 else "files"
                waiting = f"{self.gpu_waiting} {files} waiting for another GPU · "
            count, reasons = self.required_gpu_waiting
            if count:
                files = "file" if count == 1 else "files"
                waiting += f"{count} {files} waiting for a GPU ({', '.join(reasons)}) · "
            return f"{waiting}{completed}/{self.total_items} completed"
        check_label = self.handlers.check_label if self.handlers else "Checking existing previews…"
        return f"{check_label} {completed}/{self.total_items}"

    def _push_outcome_snapshot(self, outcome: dict[str, int]) -> None:
        """Mirror the live per-file outcome breakdown onto the Job.

        Best-effort and called on the progress cadence so the file-level
        footnote updates during the run, not only at completion. A job_manager
        hiccup must never break progress/completion, so it's fully guarded.
        """
        try:
            jobs.get_job_manager().set_job_outcome(self.job_id, outcome)
        except Exception as exc:
            logger.debug("Could not push live outcome for job {}: {}", self.job_id, exc)

    def _push_cpu_fallback_files(self, count: int) -> None:
        """Mirror the CPU-fallback tally onto the Job, on the progress cadence like the outcome snapshot."""
        if count <= 0:
            return
        try:
            jobs.get_job_manager().set_job_cpu_fallback_files(self.job_id, count)
        except Exception as exc:
            logger.debug("Could not push the CPU-fallback tally for job {}: {}", self.job_id, exc)

    def _push_slow_path_files(self, count: int, interval: int) -> None:
        """Mirror the slow-path tally onto the Job, on the progress cadence like the CPU-fallback tally."""
        if count <= 0:
            return
        try:
            jobs.get_job_manager().set_job_slow_path_files(self.job_id, count, interval)
        except Exception as exc:
            logger.debug("Could not push the slow-path tally for job {}: {}", self.job_id, exc)

    def cancel(self) -> None:
        """Mark this job cancelled and drain remaining items.

        Drains the not-yet-checked queue, the checked-but-not-yet-generated queue and the held files so the failed
        tally covers every still-pending item.
        """
        self.cancelled = True
        with self._counts_lock:
            pending = (*self.check_queue, *self.item_queue, *(item for _due, item in self.held))
            remaining = len(pending)
            self.failed_paths.extend(item.canonical_path for item in pending)
            self.check_queue.clear()
            self.item_queue.clear()
            self.held.clear()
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

    def hold(self, item: "ProcessableItem", delay_s: float) -> bool:
        """Keep an unfinished file aside to be queued again after ``delay_s``, unless the job was cancelled or has
        finished.

        Args:
            item: The :class:`ProcessableItem`.
            delay_s: Seconds until :meth:`release_held` queues it.

        Returns:
            Whether it is held.
        """
        with self._counts_lock:
            if self.cancelled or self.done_event.is_set():
                return False
            self.held.append((time.monotonic() + delay_s, item))
            return True

    def release_held(self, now: float) -> None:
        """Put the held files that are due, or whose wait is over, first in line for the checking stage, which takes
        no worker.

        The file's detection is stored by now, so the check usually only has to publish; it hands the file to a worker
        when one is needed, first in line there too (``FileState.released``). A file that was part done goes straight
        to a worker. Caller holds the dispatcher's ``_trackers_lock``.

        Args:
            now: ``time.monotonic()``.
        """
        with self._counts_lock:
            due: list[tuple[float, ProcessableItem]] = []
            waiting: list[tuple[float, ProcessableItem]] = []
            for at, item in self.held:
                wait = self.file_state(item.canonical_path).wait
                over = at <= now or (wait is not None and wait.ready())
                (due if over else waiting).append((at, item))
            if not due:
                return
            self.held = waiting
            for _at, item in reversed(due):
                record = self.file_record(item.canonical_path)
                record.released = True
                if record.wait is not None and record.wait.resume is not None:
                    self.item_queue.appendleft(item)
                else:
                    record.wait = None
                    self.check_queue.appendleft(item)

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

            jobs.get_job_manager().set_publishers(self.job_id, snapshot)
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

    def record_custom_check_result(self, item: "ProcessableItem", outcome: ItemOutcome) -> bool:
        """Record an item a kind's ``check_fn`` finished without a worker.

        Mirrors :meth:`record_check_result` for non-preview kinds: count, fold per-server rows, write the
        Files-panel row, complete. Must run inside ``failure_scope(job_id)``.

        Args:
            item: The :class:`ProcessableItem` the check decided.
            outcome: What ``check_fn`` returned (validated here; an invalid value counts as failed).

        Returns:
            Whether the file is finished: False when it is held to run again.
        """
        if self.done_event.is_set():
            return True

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
        if valid.retry_in_s is not None and self.hold(item, valid.retry_in_s):
            return False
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
        return True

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


def nodes_off(tracker: JobTracker, path: str) -> set[str]:
    """The nodes a file mustn't wait for: those that can't see it, dropped it, or failed to start it.

    A file a GPU couldn't run waits only for another GPU that can take it; a GPU on one of these might never.
    """
    record = tracker.file_state(path)
    off = set(record.excluded_nodes)
    off.update(record.start_waits)
    if record.dropped_on is not None:
        off.add(record.dropped_on)
    return off


def queue_head(queue: deque, extra: int = 0) -> list:
    """Copy the first EXCLUDED_SCAN_LIMIT queued files, and ``extra`` more.

    ``extra`` is the number of files waiting for another GPU (``JobTracker.refused_keys``), which sit at the queue's
    front, plus for a sweep (``JobDispatcher._first_free_file``) the files that require a GPU
    (``JobTracker.requirements``), which can sit anywhere in it: without it enough of them would hide every file a
    free worker could take.

    Checking threads append to the queue's right end while it is copied (the copy is made without their lock), and
    even a copy made in C can be interrupted (a garbage collection running finalizers lets another thread in), raising
    "deque mutated during iteration". An
    append never moves the head, so copying again is always right. A cancel can clear the queue after the copy, so
    a delete by the copy's index checks the file is still there first (``take_queued``).
    """
    while True:
        try:
            return list(itertools.islice(queue, EXCLUDED_SCAN_LIMIT + extra))
        except RuntimeError:
            continue


def take_queued(tracker: JobTracker, index: int | None, item: Any = None) -> Any:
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
