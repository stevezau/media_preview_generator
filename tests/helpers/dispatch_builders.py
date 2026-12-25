"""Builders shared by the dispatcher tests: a job's config and files, pools, a run, and a fake node registry."""

from __future__ import annotations

import itertools
from collections.abc import Iterator
from contextlib import contextmanager
from unittest.mock import MagicMock, patch

from loguru import logger

from media_preview_generator.job_kinds import KindHandlers
from media_preview_generator.jobs.dispatcher import JobDispatcher, reset_dispatcher
from media_preview_generator.jobs.job_tracker import JobTracker
from media_preview_generator.jobs.worker import Worker, WorkerPool, is_job_thread_for, unregister_job_thread
from media_preview_generator.nodes.registry import STATE_OFFLINE, STATE_READY, NodeRegistry, NodeView, set_registry
from media_preview_generator.processing.types import ProcessableItem
from media_preview_generator.web.settings_manager import reset_settings_manager
from tests.helpers.pools import join

KEYS = ("markers_published", "failed")
QUADRO = "/dev/nvidia0"
INTEL = "/dev/dri/renderD128"


class FakeNodeRegistry(NodeRegistry):
    """Node views for the pool's suspect-node hold. ``fresh`` nodes answer every re-check at once (ready, just seen);
    the others keep their last view, and no check vouches for them since a drop, until :meth:`back` (or
    :meth:`down`)."""

    revision = 0  # nothing here changes what a node can run

    def __init__(self, *, fresh: bool = True) -> None:
        self.fresh = fresh
        self.states: dict[str, tuple[str, float]] = {}
        self.vouched: set[str] = set()
        self._clock = itertools.count(1)

    def checked_ready_since_unavailable(self, node_id: str) -> bool:
        return self.fresh or (node_id in self.vouched and self.states[node_id][0] == STATE_READY)

    def work_waiting(self, node_ids) -> None:
        pass

    def view(self, node_id: str) -> NodeView | None:
        if self.fresh:
            state, seen = STATE_READY, float(next(self._clock))
        else:
            state, seen = self.states.get(node_id, (STATE_READY, 0.0))
        return NodeView(node_id, node_id.upper(), "http://n", True, state, "", "1", ("worker",), (), 4, seen)

    def down(self, node_id: str) -> None:
        self.states[node_id] = (STATE_OFFLINE, self.states.get(node_id, (STATE_READY, 0.0))[1])
        self.vouched.discard(node_id)

    def back(self, node_id: str) -> None:
        self.states[node_id] = (STATE_READY, float(next(self._clock)))
        self.vouched.add(node_id)


@contextmanager
def fresh_dispatch_state() -> Iterator[None]:
    """Start and end with no shared dispatcher, settings manager or node registry.

    A settings manager another test left behind would hand the dispatch loop its saved groups, replacing the pool's.
    """
    reset_settings_manager()
    reset_dispatcher()
    try:
        yield
    finally:
        reset_settings_manager()
        reset_dispatcher()
        set_registry(None)


def dispatch_config(*, scan_workers: int = 1, **extra) -> MagicMock:
    """A job's config. One check at a time by default, so files are queued in the order they were submitted."""
    config = MagicMock()
    config.cpu_threads = 1
    config.gpu_threads = 0
    config.scan_workers = scan_workers
    config.regenerate_thumbnails = False
    config.server_id_filter = None
    config.webhook_source = None
    config.webhook_deleted_paths = None
    for name, value in extra.items():
        setattr(config, name, value)
    return config


def queued_items(*paths: str) -> list[ProcessableItem]:
    return [ProcessableItem(canonical_path=p, server_id="s1", title=p.rsplit("/", 1)[-1]) for p in paths]


def add_worker(pool: WorkerPool, worker: Worker) -> Worker:
    """Put a hand-made worker in the pool, named ``Worker <n>`` by its place."""
    worker.display_name = f"Worker {len(pool.workers) + 1}"
    return join(pool, worker)


def named_pool(*workers: str) -> WorkerPool:
    """A pool with one worker per entry, in order: "quadro", "intel" (GPU workers) or "cpu"."""
    pool = WorkerPool(selected_gpus=[])
    for index, name in enumerate(workers):
        if name == "quadro":
            add_worker(pool, Worker(index, "GPU", "NVIDIA", QUADRO, 0, "Quadro M1200"))
        elif name == "intel":
            add_worker(pool, Worker(index, "GPU", "INTEL", INTEL, 1, "Intel UHD 630"))
        else:
            add_worker(pool, Worker(index, "CPU"))
    return pool


def add_node_gpu(pool: WorkerPool) -> WorkerPool:
    """Add an Intel GPU worker on node ``n1`` ("NAS")."""
    add_worker(
        pool,
        Worker(len(pool.workers), "GPU", "INTEL", INTEL, 1, "Intel UHD 630", node_id="n1", node_name="NAS"),
    )
    return pool


def run_dispatch(pool: WorkerPool, process, *paths: str, check_fn=None) -> tuple[JobTracker, list]:
    """Run ``paths`` through the dispatcher as Intro & Credits job ``j1``; returns the tracker and every file row."""
    dispatcher = JobDispatcher(pool)
    check_fn = check_fn or (lambda item, *, cancel_check: None)
    handlers = KindHandlers(check_fn=check_fn, process_fn=process, outcome_keys=KEYS)
    try:
        with (
            patch("media_preview_generator.jobs.file_results.notify_file_result") as dispatcher_rows,
            patch("media_preview_generator.jobs.worker.notify_file_result") as worker_rows,
            patch("media_preview_generator.web.jobs.get_job_manager"),
        ):
            tracker = dispatcher.submit_items(
                "j1", queued_items(*paths), dispatch_config(), MagicMock(), kind="intro_credits", handlers=handlers
            )
            assert tracker.wait(timeout=15)
    finally:
        dispatcher.shutdown()
    return tracker, dispatcher_rows.call_args_list + worker_rows.call_args_list


@contextmanager
def job_log(job_id: str = "j1") -> Iterator[list[tuple[str, str]]]:
    """Collect ``(level, message)`` as ``job_id``'s own log would: the same filter, asked as each line is written."""
    lines: list[tuple[str, str]] = []
    # A test that left this thread registered to the job would pass lines that reach no job log in the app.
    unregister_job_thread()
    sink = logger.add(
        lambda message: lines.append((message.record["level"].name, message.record["message"])),
        level="DEBUG",
        filter=lambda record: is_job_thread_for(record["thread"].id, job_id),
    )
    try:
        yield lines
    finally:
        logger.remove(sink)
