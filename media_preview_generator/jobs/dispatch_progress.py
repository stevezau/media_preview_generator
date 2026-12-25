"""What the dispatcher reports while jobs run: worker rows, progress and waiting messages."""

import operator
import os
import time
from typing import TYPE_CHECKING, Any

from loguru import logger

from .dispatch_state import DispatcherState
from .job_tracker import JobTracker, queue_head
from .node_members import (
    checked_ready_since_drop,
    note_waiting_for_nodes,
    worker_node_id,
)
from .worker import logging_for_job
from .worker_naming import cpu_worker_label, friendly_device_label, gpu_worker_label, node_worker_label

if TYPE_CHECKING:
    pass

# How long a GPU worker's file that fell back to the CPU stays shown as such once it ended (seconds): the UI polls every
# second or two, so its "Switched to CPU" toast still names the file.
FALLBACK_SHOWN_AFTER_S = 30.0
# How often the dispatch loop works out why a job's queued files all wait for workers that are away.
NODE_WAIT_CHECK_S = 1.0
# Shortest gap between two progress updates the dispatch loop sends for one job.
PROGRESS_EMIT_INTERVAL_S = 3.0


class ProgressMixin(DispatcherState):
    """Report worker rows, job progress and why files wait, and forget finished jobs."""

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
                    worker_statuses = self.build_worker_statuses()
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

    def _gpu_waiting(self, tracker: JobTracker) -> int:
        """How many of the job's queued files wait for another GPU; they sit at the queue's head (``appendleft``)."""
        with self._trackers_lock:
            if not tracker.gpus_refused:
                return 0
            head = queue_head(tracker.item_queue, len(tracker.gpus_refused))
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
                    operator.attrgetter("canonical_path"), queue_head(tracker.item_queue, len(tracker.item_queue))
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
            for item in queue_head(tracker.item_queue, len(tracker.gpus_refused)):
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
            if capacity["open"]:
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

    def build_worker_statuses(self) -> list[dict]:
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
