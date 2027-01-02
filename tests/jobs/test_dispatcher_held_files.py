"""A file a kind's run asks to have tried again (``ItemOutcome.retry_in_s``) waits inside its running job."""

from __future__ import annotations

import threading
import time
from unittest.mock import MagicMock, call, patch

import pytest

from media_preview_generator.job_kinds import ItemOutcome, KindHandlers
from media_preview_generator.jobs.job_tracker import JobTracker
from media_preview_generator.processing.ffmpeg_exits import CodecNotSupportedError
from media_preview_generator.processing.file_waits import another_job_wait
from media_preview_generator.processing.types import ProcessableItem
from tests.helpers.pools import counted_pool
from tests.helpers.waiting import wait_for

pytest_plugins = ("tests.helpers.dispatcher",)

KEYS = ("markers_published", "markers_none", "failed")
LATER_S = 0.3


@pytest.fixture
def records():
    """The Files-panel rows written, from a worker and from the checking stage."""
    rows: list[tuple] = []

    def note(path, outcome, *args, **kwargs):
        rows.append((path, outcome))

    with (
        patch("media_preview_generator.jobs.worker.notify_file_result", side_effect=note),
        patch("media_preview_generator.jobs.file_results.notify_file_result", side_effect=note),
        patch("media_preview_generator.web.jobs.get_job_manager"),
    ):
        yield rows


def _config():
    c = MagicMock()
    c.cpu_threads = 1
    c.gpu_threads = 0
    c.scan_workers = 2
    c.regenerate_thumbnails = False
    c.server_id_filter = None
    return c


def _items(*paths):
    return [ProcessableItem(canonical_path=p, server_id="s1", title=p) for p in paths]


def _row(status):
    return {"server_id": "s1", "server_name": "S1", "server_type": "plex", "adapter_name": "markers", "status": status}


def _busy(delay=LATER_S):
    return ItemOutcome("failed", "busy", [_row("failed")], retry_in_s=delay)


def _done():
    return ItemOutcome("markers_published", "ok", [_row("markers_written")])


class _Runs:
    """A ``process_fn`` that answers each file's runs from its list, in order, and the last one for good."""

    def __init__(self, **answers):
        self.answers = {f"/m/{name}.mkv": list(outcomes) for name, outcomes in answers.items()}
        self.calls: list[str] = []
        self.at: list[float] = []

    def __call__(self, item, **kwargs):
        self.calls.append(item.canonical_path)
        self.at.append(time.monotonic())
        left = self.answers[item.canonical_path]
        return left.pop(0) if len(left) > 1 else left[0]


def _submit(dispatcher, runs, *paths, job_id="j1", check_fn=None, **callbacks):
    handlers = KindHandlers(
        check_fn=check_fn or (lambda item, *, cancel_check: None), process_fn=runs, outcome_keys=KEYS
    )
    return dispatcher.submit_items(
        job_id,
        _items(*paths),
        _config(),
        MagicMock(),
        kind="intro_credits",
        handlers=handlers,
        callbacks=callbacks or None,
    )


def _is_held(tracker):
    return lambda: len(tracker.held) == 1 and tracker.active_processing == 0 and tracker.active_checks == 0


@pytest.mark.parametrize("stage", ["worker", "check"])
def test_held_file_runs_again_after_delay_and_counts_once(make_dispatcher, records, stage):
    dispatcher = make_dispatcher(counted_pool(cpu_workers=1, gpu_workers=0, selected_gpus=[]))
    finished = MagicMock(side_effect=RuntimeError("a callback that raises still ends the job"))
    if stage == "worker":
        runs = _Runs(a=[_busy(), _done()])
        check = None
    else:
        runs = _Runs(a=[_done()])
        answers = [_busy(), None]  # held by the check; the next check needs a worker
        check = lambda item, *, cancel_check: answers.pop(0)  # noqa: E731
    started = time.monotonic()
    tracker = _submit(dispatcher, runs, "/m/a.mkv", check_fn=check, on_item_complete=finished)
    assert tracker.wait(timeout=10)
    assert runs.at[-1] - started >= LATER_S
    assert len(runs.calls) == (2 if stage == "worker" else 1)
    assert (tracker.successful, tracker.failed, tracker.failed_paths) == (1, 0, [])
    assert tracker.outcome_counts == {"markers_published": 1, "markers_none": 0, "failed": 0}
    assert tracker.publishers_aggregate["s1"]["counts"] == {"markers_written": 1}
    assert records == [("/m/a.mkv", "markers_published")]
    finished.assert_called_once()


def test_job_with_only_held_files_stays_running_without_spinning(make_dispatcher, records):
    dispatcher = make_dispatcher(counted_pool(cpu_workers=1, gpu_workers=0, selected_gpus=[]))
    tracker = _submit(dispatcher, _Runs(a=[_busy(60)]), "/m/a.mkv")
    wait_for(_is_held(tracker))
    assert not tracker.done_event.is_set()
    assert tracker.completed == 0 and records == []
    assert tracker.progress_message() == "1 file waiting to be tried again · 0/1 completed"
    assert not dispatcher.worker_pool.has_busy_workers()
    with patch.object(dispatcher, "_assign_tasks", wraps=dispatcher._assign_tasks) as passes:
        time.sleep(0.5)
    assert passes.call_count <= 10  # one pass per BUSY_WAIT_S


def test_other_job_takes_the_free_worker_meanwhile(make_dispatcher, records):
    dispatcher = make_dispatcher(counted_pool(cpu_workers=1, gpu_workers=0, selected_gpus=[]))
    held = _submit(dispatcher, _Runs(a=[_busy(60)]), "/m/a.mkv")
    wait_for(_is_held(held))
    other = _submit(dispatcher, _Runs(b=[_done()]), "/m/b.mkv", job_id="j2")
    assert other.wait(timeout=10)
    assert not held.done_event.is_set()


def test_cancel_counts_held_files(make_dispatcher, records):
    dispatcher = make_dispatcher(counted_pool(cpu_workers=1, gpu_workers=0, selected_gpus=[]))
    runs = _Runs(a=[_busy(60)], b=[_done()])
    tracker = _submit(dispatcher, runs, "/m/a.mkv", "/m/b.mkv")
    wait_for(lambda: tracker.completed == 1 and len(tracker.held) == 1)
    dispatcher.cancel_job("j1")
    assert tracker.wait(timeout=10)
    assert (tracker.successful, tracker.failed, tracker.failed_paths) == (1, 1, ["/m/a.mkv"])
    assert tracker.held == []
    assert tracker.hold(_items("/m/a.mkv")[0], 1) is False


def test_pause_holds_released_file(make_dispatcher, records):
    dispatcher = make_dispatcher(counted_pool(cpu_workers=1, gpu_workers=0, selected_gpus=[]))
    paused = threading.Event()
    runs = _Runs(a=[_busy(), _done()])
    tracker = _submit(dispatcher, runs, "/m/a.mkv", pause_check=paused.is_set)
    wait_for(_is_held(tracker))
    paused.set()
    wait_for(lambda: not tracker.held)
    time.sleep(0.3)
    assert len(runs.calls) == 1 and len(tracker.check_queue) == 1
    paused.clear()
    assert tracker.wait(timeout=10)
    assert len(runs.calls) == 2


def test_park_snapshot_includes_held(make_dispatcher, records):
    dispatcher = make_dispatcher(counted_pool(cpu_workers=1, gpu_workers=0, selected_gpus=[]))
    tracker = _submit(dispatcher, _Runs(a=[_busy(60)]), "/m/a.mkv")
    wait_for(_is_held(tracker))
    assert dispatcher.request_park("j1")
    snapshot = dispatcher.park_snapshot("j1")
    assert [item["canonical_path"] for item in snapshot["items"]] == ["/m/a.mkv"]
    assert (snapshot["state"]["successful"], snapshot["state"]["failed"], snapshot["state"]["total_items"]) == (0, 0, 1)
    assert dispatcher.detach_parked("j1")
    assert tracker.held == []


def test_a_held_file_that_fell_back_to_the_cpu_both_times_counts_once(make_dispatcher, records):
    gpus = [("nvidia", "cuda:0", {"name": "GPU 0"})]
    dispatcher = make_dispatcher(counted_pool(cpu_workers=0, gpu_workers=1, selected_gpus=gpus))
    answers = [_busy(0), _done()]

    def process(item, *, gpu, **kwargs):
        if gpu is not None:
            raise CodecNotSupportedError("the GPU can't decode this")
        return answers.pop(0)

    tracker = _submit(dispatcher, process, "/m/a.mkv")
    assert tracker.wait(timeout=10)
    assert answers == []
    assert tracker.cpu_fallback_files == 1


def test_a_gpu_fallback_held_for_a_busy_database_is_recorded_by_the_held_run(make_dispatcher, records):
    # The checking stage usually finishes such a file, so no later run on a worker would record it.
    gpus = [("nvidia", "cuda:0", {"name": "GPU 0"})]
    dispatcher = make_dispatcher(counted_pool(cpu_workers=0, gpu_workers=1, selected_gpus=gpus))
    checks = [None, _done()]
    runs = []

    def process(item, *, gpu, **kwargs):
        runs.append(gpu)
        if gpu is not None:
            raise CodecNotSupportedError("the GPU can't decode this")
        return _busy(0)

    with patch("media_preview_generator.jobs.worker.get_gpu_fallback_tracker") as gpu_streak:
        tracker = _submit(dispatcher, process, "/m/a.mkv", check_fn=lambda item, *, cancel_check: checks.pop(0))
        assert tracker.wait(timeout=10)
    (worker,) = dispatcher.worker_pool.workers
    assert checks == [] and runs == ["nvidia", None]
    assert (tracker.successful, tracker.cpu_fallback_files) == (1, 1)
    gpu_streak.return_value.record.assert_called_once_with(
        "cuda:0", worker.gpu_label, fell_back=True, reason="the GPU can't decode this"
    )


def test_a_cpu_rerun_that_has_to_wait_frees_its_worker_and_counts_once(make_dispatcher, records):
    gpus = [("nvidia", "cuda:0", {"name": "GPU 0"})]
    dispatcher = make_dispatcher(counted_pool(cpu_workers=0, gpu_workers=1, selected_gpus=gpus))
    held, runs = [True], []

    def process(item, *, gpu, **kwargs):
        runs.append(gpu)
        if gpu is not None:
            raise CodecNotSupportedError("the GPU can't decode this")
        if held[0]:
            raise another_job_wait(lambda: held[0])
        return _done()

    with patch("media_preview_generator.jobs.worker.get_gpu_fallback_tracker") as gpu_streak:
        tracker = _submit(dispatcher, process, "/m/a.mkv")
        wait_for(_is_held(tracker), timeout=10)
        (worker,) = dispatcher.worker_pool.workers
        assert not dispatcher.worker_pool.has_busy_workers()
        wait = worker.last_task_wait
        assert wait is not None and wait.waits_for == "another job"
        assert (wait.__traceback__, wait.__context__) == (None, None)  # the GPU run's frames aren't kept
        assert records == [] and (tracker.successful, tracker.failed) == (0, 0)
        assert tracker.cpu_fallback_files == 1
        fallback = call("cuda:0", worker.gpu_label, fell_back=True, reason="the GPU can't decode this")
        assert gpu_streak.return_value.record.call_args_list == [fallback]  # each failed GPU try, when it happens

        held[0] = False
        assert tracker.wait(timeout=10)

    assert runs == ["nvidia", None, "nvidia", None]
    assert records == [("/m/a.mkv", "markers_published")]
    assert (tracker.successful, tracker.failed) == (1, 0)
    assert tracker.cpu_fallback_files == 1
    assert gpu_streak.return_value.record.call_args_list == [fallback, fallback]
    assert worker.last_task_wait is None


def test_a_file_held_by_a_worker_is_finished_by_the_checking_stage_without_a_worker(make_dispatcher, records):
    dispatcher = make_dispatcher(counted_pool(cpu_workers=1, gpu_workers=0, selected_gpus=[]))
    answers = [None, _done()]  # a worker has to read it; once held, the check can finish it
    runs = _Runs(a=[_busy()])
    tracker = _submit(dispatcher, runs, "/m/a.mkv", check_fn=lambda item, *, cancel_check: answers.pop(0))
    assert tracker.wait(timeout=10)
    assert answers == [] and len(runs.calls) == 1
    assert (tracker.successful, tracker.failed) == (1, 0)
    assert records == [("/m/a.mkv", "markers_published")]


def test_a_parked_job_counts_a_cpu_fallback_once(make_dispatcher, records):
    gpus = [("nvidia", "cuda:0", {"name": "GPU 0"})]
    dispatcher = make_dispatcher(counted_pool(cpu_workers=0, gpu_workers=1, selected_gpus=gpus))
    answers = [_busy(60), _done()]

    def process(item, *, gpu, **kwargs):
        if gpu is not None:
            raise CodecNotSupportedError("the GPU can't decode this")
        return answers.pop(0)

    tracker = _submit(dispatcher, process, "/m/a.mkv")
    wait_for(_is_held(tracker))
    assert dispatcher.request_park("j1")
    state = dispatcher.park_snapshot("j1")["state"]
    assert dispatcher.detach_parked("j1")
    handlers = KindHandlers(check_fn=lambda item, *, cancel_check: None, process_fn=process, outcome_keys=KEYS)
    resumed = dispatcher.submit_items(
        "j1",
        _items("/m/a.mkv"),
        _config(),
        MagicMock(),
        kind="intro_credits",
        handlers=handlers,
        carried_state=state,
    )
    assert resumed.wait(timeout=10)
    assert answers == []
    assert resumed.cpu_fallback_files == 1


def test_a_released_file_that_needs_a_worker_goes_first_and_leaves_nothing_behind(make_dispatcher, records):
    dispatcher = make_dispatcher(counted_pool(cpu_workers=1, gpu_workers=0, selected_gpus=[]))
    first_queue, busy_worker = threading.Event(), threading.Event()
    order = []

    def process(item, **kwargs):
        order.append(item.canonical_path)
        if order == ["/m/a.mkv"]:
            return _busy()
        if item.canonical_path == "/m/b.mkv":
            first_queue.set()
            assert busy_worker.wait(10)
        return _done()

    tracker = _submit(dispatcher, process, "/m/a.mkv", "/m/b.mkv", "/m/c.mkv", "/m/d.mkv")
    assert first_queue.wait(10)
    wait_for(lambda: not tracker.held and not tracker.check_queue and not tracker.active_checks)
    assert [item.canonical_path for item in tracker.item_queue][0] == "/m/a.mkv"
    busy_worker.set()
    assert tracker.wait(timeout=10)
    assert order[:3] == ["/m/a.mkv", "/m/b.mkv", "/m/a.mkv"]
    wait_for(lambda: not tracker.files)


def test_a_held_file_the_checking_stage_finishes_leaves_nothing_behind(make_dispatcher, records):
    dispatcher = make_dispatcher(counted_pool(cpu_workers=1, gpu_workers=0, selected_gpus=[]))
    answers = [None, _busy(), _done()]  # held by its worker, then by the check, then finished there
    tracker = _submit(dispatcher, _Runs(a=[_busy()]), "/m/a.mkv", check_fn=lambda item, *, cancel_check: answers.pop(0))
    wait_for(_is_held(tracker))
    with dispatcher._trackers_lock:
        tracker.node_record("/m/a.mkv").excluded_nodes["n1"] = "Node 1"
    assert tracker.wait(timeout=10)
    assert answers == []
    wait_for(lambda: not tracker.files and not tracker.node_limited)


def test_a_released_file_goes_first_in_line_under_the_lock_takers_use(make_dispatcher, records):
    dispatcher = make_dispatcher(counted_pool(cpu_workers=1, gpu_workers=0, selected_gpus=[]))
    queued: list[tuple[bool, bool]] = []
    real = JobTracker.queue_item

    def queue_item(self, item, *, front=False):
        queued.append((front, dispatcher._trackers_lock._is_owned()))
        return real(self, item, front=front)

    with patch.object(JobTracker, "queue_item", queue_item):
        tracker = _submit(dispatcher, _Runs(a=[_busy(), _done()]), "/m/a.mkv")
        assert tracker.wait(timeout=10)

    assert [locked for front, locked in queued if front] == [True]
