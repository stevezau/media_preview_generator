"""What the dispatcher records about a file, which locks it holds while it does, and how its loop waits."""

from __future__ import annotations

import threading
import time
from collections import deque
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from media_preview_generator.job_kinds import ItemOutcome, KindHandlers
from media_preview_generator.jobs import dispatcher as dispatcher_mod
from media_preview_generator.jobs import worker as worker_module
from media_preview_generator.jobs.dispatcher import JobDispatcher, JobTracker, StartWait
from media_preview_generator.jobs.worker import WorkerPool
from media_preview_generator.processing.generator import failure_scope, set_file_result_callback
from media_preview_generator.processing.multi_server import MultiServerResult, MultiServerStatus
from media_preview_generator.processing.types import ProcessableItem

KIND = "intro_credits"
KEYS = ("markers_published", "failed")
NOTIFY = "media_preview_generator.processing.generator._notify_file_result"
JOB_MANAGER = "media_preview_generator.web.jobs.get_job_manager"


@pytest.fixture
def dispatcher():
    instance = JobDispatcher(WorkerPool(cpu_workers=1, gpu_workers=0, selected_gpus=[]))
    with patch(JOB_MANAGER):
        yield instance
        instance.shutdown()


def _config():
    config = MagicMock()
    config.cpu_threads = 1
    config.gpu_threads = 0
    config.scan_workers = 2
    config.regenerate_thumbnails = False
    config.server_id_filter = None
    return config


def _items(*paths):
    return [ProcessableItem(canonical_path=p, server_id="s1", title=p) for p in paths]


def _handlers():
    return KindHandlers(
        check_fn=lambda item, *, cancel_check: None,
        process_fn=lambda item, **kwargs: ItemOutcome("markers_published"),
        outcome_keys=KEYS,
    )


def _tracker(*paths, job_id="job", **kwargs):
    return JobTracker(job_id, _items(*paths), _config(), MagicMock(), **kwargs)


def _wait_until(condition, timeout=10.0):
    deadline = time.monotonic() + timeout
    while not condition():
        assert time.monotonic() < deadline, "condition never came true"
        time.sleep(0.01)


def test_a_file_found_on_a_sibling_mount_is_recorded_under_its_queued_path(dispatcher):
    def process(**kwargs):
        if kwargs.get("check_only"):
            return MultiServerResult(canonical_path=kwargs["canonical_path"], status=MultiServerStatus.NEEDS_GENERATION)
        kwargs["progress_callback"](10, 1.0, 10.0, media_file="/disk/x.mkv")
        return MultiServerResult(canonical_path="/disk/x.mkv", status=MultiServerStatus.FAILED)

    with patch("media_preview_generator.processing.multi_server.process_canonical_path", side_effect=process):
        tracker = dispatcher.submit_items("job", _items("/disk3/x.mkv"), _config(), MagicMock())
        assert tracker.wait(timeout=10)

    assert tracker.get_result()["failed_paths"] == ["/disk3/x.mkv"]


def _give_history(tracker, path):
    tracker.node_drops[path] = ["NAS"]
    tracker.node_start_failures[path] = 1
    tracker.start_waits[path] = {"n1": StartWait("NAS", 1, 0.0)}
    tracker.dropped_on[path] = "n1"
    tracker.excluded_nodes[path] = {"n2": "Other"}
    tracker.sent_back[path] = "n1"
    tracker.stays_off[path] = "n1"


def _history(tracker):
    return [
        tracker.node_drops,
        tracker.node_start_failures,
        tracker.start_waits,
        tracker.dropped_on,
        tracker.excluded_nodes,
        tracker.sent_back,
        tracker.stays_off,
    ]


def test_a_finished_file_leaves_no_node_history_behind(dispatcher):
    tracker = _tracker("/m/a.mkv", kind=KIND, handlers=_handlers())
    tracker.item_queue.append(tracker.check_queue.popleft())
    _give_history(tracker, "/m/a.mkv")
    dispatcher._trackers["job"] = tracker

    with patch(NOTIFY):
        dispatcher._ensure_dispatch_running()
        dispatcher._has_work.set()
        assert tracker.wait(timeout=10)
        _wait_until(lambda: tracker.active_processing == 0 and not tracker.dropped_on)

    assert tracker.successful == 1
    assert _history(tracker) == [{}] * 7


def test_a_file_the_dispatcher_fails_leaves_no_node_history_behind(dispatcher):
    tracker = _tracker("/m/a.mkv", kind=KIND, handlers=_handlers())
    _give_history(tracker, "/m/a.mkv")

    with patch(NOTIFY):
        dispatcher._record_failed_item(tracker, _items("/m/a.mkv")[0], "", "not visible on Other", node_failure=True)

    assert _history(tracker) == [{}] * 7


class _ThreadThatWontStart:
    def __init__(self, *args, **kwargs):
        pass

    def start(self):
        raise RuntimeError("can't start new thread")

    def is_alive(self):
        return False

    def join(self, timeout=None):
        pass


def test_a_file_its_worker_cannot_start_is_recorded_with_no_lock_held(dispatcher):
    """A checking thread emitting progress holds the job's emit lock while it takes the pool lock; recording under the
    pool lock would deadlock the two."""
    pool = dispatcher.worker_pool
    tracker = _tracker("/m/a.mkv", kind=KIND, handlers=_handlers())
    tracker.item_queue.append(tracker.check_queue.popleft())
    dispatcher._trackers["job"] = tracker
    seen = []
    tracker.on_item_complete = lambda *args: seen.append(
        (pool._workers_lock._is_owned(), dispatcher._trackers_lock._is_owned(), tracker.active_processing)
    )
    no_threads = SimpleNamespace(**{**vars(threading), "Thread": _ThreadThatWontStart})

    with patch.object(worker_module, "threading", no_threads), patch(NOTIFY):
        dispatcher._assign_tasks()

    assert seen == [(False, False, 1)]
    assert (tracker.failed, tracker.active_processing) == (1, 0)


def test_a_paused_job_does_not_spin_the_dispatch_loop(dispatcher):
    passes = []
    handle_cancellations = dispatcher._handle_cancellations

    def count_pass():
        passes.append(None)
        handle_cancellations()

    dispatcher._handle_cancellations = count_pass
    dispatcher.submit_items("job", _items("/m/a.mkv"), _config(), MagicMock(), callbacks={"pause_check": lambda: True})
    _wait_until(lambda: passes)
    before = len(passes)
    time.sleep(0.5)

    # One pass per BUSY_WAIT_S (0.1 s) is five; a 10 ms sleep made about fifty.
    assert len(passes) - before <= 15


def test_a_cancel_between_picking_and_taking_a_check_leaves_nothing_to_pick(dispatcher):
    tracker = _tracker("/m/a.mkv")
    dispatcher._trackers["job"] = tracker

    def cancelled_meanwhile(kind):
        tracker.cancel()
        return True

    dispatcher.worker_pool.has_capacity_for = cancelled_meanwhile

    assert dispatcher._get_next_check_item() is None
    assert tracker.active_checks == 0


class _LockWatchingDeque(deque):
    def __init__(self, lock):
        super().__init__()
        self.lock = lock
        self.held: list[bool] = []

    def append(self, item):
        self.held.append(self.lock.locked())
        super().append(item)

    def appendleft(self, item):
        self.held.append(self.lock.locked())
        super().appendleft(item)


def test_a_kinds_checked_file_is_queued_under_the_lock_cancel_clears_under(dispatcher):
    tracker = _tracker("/m/a.mkv", kind=KIND, handlers=_handlers())
    tracker.item_queue = queue = _LockWatchingDeque(tracker._counts_lock)

    dispatcher._run_custom_check(tracker, _items("/m/a.mkv")[0])

    assert queue.held == [True]


def test_a_file_given_back_for_another_gpu_is_queued_under_the_same_lock(dispatcher):
    tracker = _tracker()
    tracker.item_queue = queue = _LockWatchingDeque(tracker._counts_lock)
    worker = MagicMock(group_resource="gpu:0", gpu_label="GPU 0", last_task_handed_off=None)

    dispatcher._requeue_for_another_gpu(worker, tracker, _items("/m/a.mkv")[0])

    assert queue.held == [True]


@pytest.mark.parametrize("stopped", ["cancelled", "finished"])
def test_a_job_that_stopped_takes_no_more_files(stopped):
    tracker = _tracker("/m/a.mkv")
    if stopped == "cancelled":
        tracker.cancel()
    else:
        tracker.done_event.set()

    assert tracker.queue_item(_items("/m/b.mkv")[0]) is False
    assert not tracker.item_queue


def test_a_given_back_file_goes_first_in_line():
    tracker = _tracker()

    assert tracker.queue_item(_items("/m/a.mkv")[0])
    assert tracker.queue_item(_items("/m/b.mkv")[0], front=True)

    assert [item.canonical_path for item in tracker.item_queue] == ["/m/b.mkv", "/m/a.mkv"]


def test_the_worker_rows_are_built_once_for_all_jobs(dispatcher):
    received = []
    for job_id in ("one", "two"):
        dispatcher._trackers[job_id] = _tracker(
            "/m/a.mkv", job_id=job_id, callbacks={"worker_callback": received.append}
        )

    with patch.object(dispatcher, "_build_worker_statuses", wraps=dispatcher._build_worker_statuses) as build:
        dispatcher._emit_worker_updates()

    assert build.call_count == 1
    assert len(received) == 2
    assert received[0] == received[1]


def test_worker_rows_keep_coming_after_the_clock_is_set_back(dispatcher):
    received = []
    tracker = _tracker("/m/a.mkv", callbacks={"worker_callback": received.append})
    dispatcher._trackers["job"] = tracker
    dispatcher._emit_worker_updates()
    tracker._last_worker_update -= 2.0

    with patch.object(time, "time", return_value=0.0):
        dispatcher._emit_worker_updates()

    assert len(received) == 2


def test_a_workers_progress_line_keeps_coming_after_the_clock_is_set_back(dispatcher, loguru_caplog):
    pool = dispatcher.worker_pool
    (worker,) = pool._snapshot_workers()
    worker.media_title = "Dune"
    pool._update_worker_progress(worker, 10, 1.0, 10.0)
    worker.last_verbose_log_time -= 6.0

    with patch.object(time, "time", return_value=0.0):
        pool._update_worker_progress(worker, 20, 2.0, 10.0)

    assert "Dune - 20%" in loguru_caplog.text


def test_a_gpu_workers_row_names_its_vendor_not_the_word_gpu():
    pool = WorkerPool(
        cpu_workers=0,
        gpu_workers=1,
        selected_gpus=[("INTEL", "/dev/dri/renderD128", {"name": "Intel Corporation GT1 [UHD Graphics 770] (rev 04)"})],
    )
    dispatcher = JobDispatcher(pool)
    try:
        (row,) = dispatcher._build_worker_statuses()
    finally:
        dispatcher.shutdown()

    assert row["worker_name"] == "GPU Worker 1 (Intel UHD Graphics 770)"


def _warnings(caplog):
    return [r.getMessage() for r in caplog.records if r.levelname == "WARNING"]


@pytest.mark.parametrize("stage", ["check", "custom_check"])
def test_a_file_row_that_cannot_be_written_is_a_warning_and_the_file_still_counts(stage, loguru_caplog):
    tracker = _tracker("/m/a.mkv", kind=KIND, handlers=_handlers())

    def disk_full(*_args):
        raise OSError("disk full")

    set_file_result_callback(disk_full, job_id=tracker.job_id)
    try:
        with patch(JOB_MANAGER), failure_scope(tracker.job_id):
            if stage == "check":
                tracker.record_check_result(
                    _items("/m/a.mkv")[0],
                    MultiServerResult(canonical_path="/m/a.mkv", status=MultiServerStatus.SKIPPED),
                )
            else:
                tracker.record_custom_check_result(_items("/m/a.mkv")[0], ItemOutcome("markers_published"))
    finally:
        set_file_result_callback(None, job_id=tracker.job_id)

    assert any("/m/a.mkv to the job's Files panel: disk full" in line for line in _warnings(loguru_caplog))
    assert tracker.successful == 1


def test_server_totals_that_cannot_be_saved_are_a_warning(loguru_caplog):
    tracker = _tracker("/m/a.mkv")
    row = {"server_id": "s1", "server_name": "S1", "server_type": "plex", "status": "published"}

    with patch(JOB_MANAGER, side_effect=OSError("disk full")):
        tracker.fold_publishers([row])

    assert any("Could not save the per-server results of job job: disk full" in w for w in _warnings(loguru_caplog))


def test_workers_that_cannot_be_matched_to_the_settings_are_a_warning(loguru_caplog, monkeypatch):
    existing = MagicMock()
    existing.worker_pool.reconcile_gpu_workers.side_effect = ValueError("no such GPU")
    monkeypatch.setattr(dispatcher_mod, "_dispatcher", existing)
    monkeypatch.setattr("media_preview_generator.jobs.group_runtime.refresh_worker_groups", lambda *a, **k: False)

    dispatcher_mod.get_or_create_dispatcher(_config(), [("INTEL", "/dev/dri/renderD128", {})])

    assert any("Could not match the workers to the GPU settings" in line for line in _warnings(loguru_caplog))


def test_a_scans_failing_dispatch_callbacks_are_warnings(loguru_caplog):
    from media_preview_generator.jobs import orchestrator

    shared = MagicMock()
    shared.submit_items.return_value.get_result.return_value = {"outcome": {}, "failed_paths": []}
    broken = MagicMock(side_effect=ValueError("boom"))

    with (
        patch("media_preview_generator.jobs.dispatcher.get_or_create_dispatcher", return_value=shared),
    ):
        orchestrator._dispatch_processable_items(
            [("cfg", _items("/m/a.mkv")[0])],
            config=_config(),
            registry=MagicMock(),
            selected_gpus=[],
            worker_pool_callback=broken,
            on_dispatch_start=broken,
        )

    lines = _warnings(loguru_caplog)
    assert any("Could not set up the workers for the scan: boom" in line for line in lines)
    assert any("Could not finish starting the scan: boom" in line for line in lines)
