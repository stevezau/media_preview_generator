"""Which free worker gets which queued file, and what happens to a file a worker gives back."""

import itertools
import operator
import time
from collections.abc import Collection
from functools import partial
from typing import TYPE_CHECKING, Any

from loguru import logger

from ..nodes.executor import REQUEUE_NODE_NOT_STARTED, REQUEUE_NODE_UNAVAILABLE, NodeRequeue
from .dispatch_state import DispatcherState
from .job_tracker import JobTracker, StartWait, nodes_off, pick_order, queue_head, take_queued
from .node_members import (
    checked_ready_since_drop,
    note_waiting_for_nodes,
)
from .routing import Requirement
from .worker import Worker, WorkerPool, logging_for_job

if TYPE_CHECKING:
    from ..processing.types import ProcessableItem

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
# How long a job whose queued files all wait for a busy GPU skips its sweep while its queue and which workers are busy
# stay the same: what else frees one of those files (that GPU removed, out of hours or frozen) is noticed within this.
GPU_WAIT_RECHECK_S = 0.25
# The refused GPUs of a file that requires a GPU (``JobTracker.requirements``) and no GPU has refused: none, so it
# waits for any GPU.
_ANY_GPU: frozenset[str] = frozenset()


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


class ClaimMixin(DispatcherState):
    """Hand queued files to free workers, and take back the ones a worker couldn't run."""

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
            record = tracker.file_record(item.canonical_path)
            record.gpus_refused[worker.group_resource] = worker.gpu_label
            if worker.last_task_handed_off is not None:
                record.gpu_errors[worker.group_resource] = worker.last_task_handed_off
            tracker.refused_keys[item.canonical_path] = frozenset(record.gpus_refused)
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
            record = tracker.node_record(path)
            if dropped:
                record.dropped_on = requeue.node_id
            sent_back = record.sent_back == requeue.node_id
            record.sent_back = None
            if (
                requeue.reason == REQUEUE_NODE_UNAVAILABLE
                and sent_back
                and self.worker_pool.runs_kind_outside(tracker.kind, {*record.excluded_nodes, requeue.node_id})
            ):
                record.stays_off = requeue.node_id
            elif requeue.reason == REQUEUE_NODE_UNAVAILABLE:
                drops = record.node_drops
                drops.append(requeue.node_name)
                if len(drops) >= MAX_NODE_DROPS:
                    failure = _drops_failure(drops)
            elif requeue.reason == REQUEUE_NODE_NOT_STARTED:
                waits = record.start_waits
                earlier = waits.get(requeue.node_id)
                tries = earlier.failures + 1 if earlier else 1
                wait_s = min(NODE_START_RETRY_S * 2 ** (tries - 1), NODE_START_RETRY_MAX_S)
                waits[requeue.node_id] = StartWait(requeue.node_name, tries, time.monotonic() + wait_s)
                # A worker off those nodes that runs its kind takes the file once it's free, so this try cost nothing.
                if not self.worker_pool.runs_kind_outside(tracker.kind, {*record.excluded_nodes, *waits}):
                    starts = record.node_start_failures = record.node_start_failures + 1
                    if starts >= MAX_NODE_START_FAILURES:
                        failure = _starts_failure([wait.node_name for wait in waits.values()], requeue.message)
            else:
                excluded = record.excluded_nodes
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

    def _hold_file(self, worker: Worker, tracker: JobTracker, item: "ProcessableItem", delay_s: float) -> None:
        """Keep the file of a task that asked to run again (``Worker.last_task_held``), counting nothing of it but a
        CPU fallback. One that waits for something (``Worker.last_task_wait``) goes on as soon as that is done.

        The file is held and ``active_processing`` drops together under ``_trackers_lock``, so a parking snapshot never
        misses it.
        """
        with self._trackers_lock:
            if worker.last_task_cpu_fallback:
                record = tracker.file_record(item.canonical_path)
                if not record.cpu_fallback_counted:
                    record.cpu_fallback_counted = True
                    with tracker._counts_lock:
                        tracker.cpu_fallback_files += 1
            if tracker.hold(item, delay_s) and (wait := worker.last_task_wait) is not None:
                if wait.resume is not None:
                    # What is left of it needs no GPU and no node, whatever its frames needed.
                    tracker.forget_file(item.canonical_path)
                tracker.file_record(item.canonical_path).wait = wait
            tracker.active_processing = max(0, tracker.active_processing - 1)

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
            if (
                worker.last_task_cpu_fallback
                and not tracker.file_state(getattr(worker.current_item, "canonical_path", "")).cpu_fallback_counted
            ):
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
            gpu_waits = any(t.refused_keys or t.requirements for t in self._trackers.values())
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
            dropped = {
                node
                for t in self._trackers.values()
                if t.item_queue
                for path in t.node_limited
                if (node := t.files[path].dropped_on) is not None
            }
            waiting = {
                node
                for t in self._trackers.values()
                if t.node_limited
                for item in queue_head(t.item_queue, len(t.refused_keys))
                if (node := t.file_state(item.canonical_path).dropped_on) is not None
            }
        back = frozenset(node for node in dropped if checked_ready_since_drop(node))
        if waiting - back:
            note_waiting_for_nodes(waiting - back)
        return back

    @staticmethod
    def _find_worker(pool: WorkerPool, kind: str, *, cpu_first: bool, **limits: Any) -> Worker | None:
        """Claim a free worker for ``kind`` within ``limits`` (``WorkerPool.find_available_worker``'s); a CPU worker
        first with ``cpu_first``, else a GPU worker first."""
        if cpu_first and (worker := pool.find_available_worker(claim=True, kind=kind, cpu_only=True, **limits)):
            return worker
        return pool.find_available_worker(claim=True, kind=kind, **limits)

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
        if not (tracker.node_limited or tracker.refused_keys or requirements):
            worker = pool.find_available_worker(claim=True, kind=tracker.kind)
            if worker is None:
                return None
            item = take_queued(tracker, None)
            if item is None:
                worker.is_busy = False
                return None
            return worker, item
        now = time.monotonic()
        # Thousands of files can wait for one busy GPU, nearly all with the same GPUs refused (or none), and this runs
        # under both locks on every pass of the dispatch loop: a pass with a free worker sweeps past them in one go
        # (``_first_free_file``), skips the sweep while nothing that could free one has changed, and each answer below
        # is worked out once per pass, not once per file.
        any_node_limits = bool(tracker.node_limited)
        gpu_waits = bool(tracker.refused_keys or requirements)
        sweep = gpu_waits and pool.find_available_worker(kind=tracker.kind) is not None
        if gpu_waits and not sweep and not any_node_limits:
            return None  # no free worker for this kind at all
        state = (len(tracker.item_queue), tuple(worker.is_busy for worker in pool.workers))
        all_waiting = tracker.all_waiting[idle]
        if sweep and state == all_waiting.state and now - all_waiting.at < GPU_WAIT_RECHECK_S:
            return None
        # A file that requires a GPU can sit anywhere in the queue, so a sweep reaches past every one of them. With no
        # worker free, a job with node limits still looks at its head file by file: a file there may have no worker
        # left that can run it.
        head = queue_head(tracker.item_queue, len(tracker.refused_keys) + (len(requirements) if sweep else 0))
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
            record = tracker.file_state(item.canonical_path)
            refused = record.gpus_refused
            requirement = requirements.get(item.canonical_path)
            excluded = record.excluded_nodes
            dropped_on = record.dropped_on
            waits = record.start_waits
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
                off = frozenset(nodes_off(tracker, item.canonical_path))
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
                back = dropped_on in back_nodes and record.stays_off != dropped_on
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
                if take_queued(tracker, index, item) is None:
                    worker.is_busy = False
                    return None
                if dropped_on is not None and worker.node_id == dropped_on:
                    record.sent_back = dropped_on
                elif record.sent_back is not None:
                    record.sent_back = None
                return worker, item
            if gpu_bound:
                if not node_limits:
                    no_free_gpu.add(frozenset(skip_gpus))
                continue
            if not excluded and not waiting:
                return None  # no free worker for this kind at all
            if excluded and not pool.can_run_outside(tracker.kind, excluded):
                if take_queued(tracker, index, item) is None:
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
            head: Its queue's head (``queue_head``).
            frozen_jobs: The jobs whose running files are frozen (:meth:`_frozen_jobs`).
            requirements: The routing requirements that hold files this pass (``JobTracker.requirements`` or
                ``needed``).

        Returns:
            The index into ``head``, or None.
        """
        pool = self.worker_pool
        paths = list(map(operator.attrgetter("canonical_path"), head))
        keys = list(map(tracker.refused_keys.get, paths))
        limited = tracker.node_limited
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
            and pool.find_available_worker(kind=tracker.kind, exclude_gpus=key, gpu_only=True) is None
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
                        key=pick_order,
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
                    if item.canonical_path in tracker.refused_keys:
                        tracker.gpu_waiting = max(0, tracker.gpu_waiting - 1)
                    self._stamp_pick(tracker)
                    requirement = tracker.requirements.get(item.canonical_path)
                    progress_callback = partial(self.worker_pool._update_worker_progress, worker)
                    record = tracker.file_state(item.canonical_path)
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
                            gpus_refused=record.gpus_refused or None,
                            gpu_error=record.gpu_errors.get(worker.group_resource),
                            other_gpu_runs=partial(
                                self._other_gpu_runs,
                                tracker.kind,
                                exclude_nodes=frozenset(nodes_off(tracker, item.canonical_path)),
                            ),
                            resumes=record.wait,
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

    def _other_gpu_runs(self, kind: str, exclude_gpus: Collection[str], exclude_nodes: Collection[str] = ()) -> bool:
        """``WorkerPool.runs_kind_on_other_gpu`` for a worker deciding whether to hand its file on, frozen jobs and all.

        Called from the worker's thread with no lock held.
        """
        return self.worker_pool.runs_kind_on_other_gpu(kind, exclude_gpus, exclude_nodes, self._frozen_jobs())
