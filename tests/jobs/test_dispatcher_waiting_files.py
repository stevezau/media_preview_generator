"""A preview file that has to wait (``FileMustWait``) leaves its worker to the job's other files."""

from __future__ import annotations

import threading
import time
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from media_preview_generator.jobs.dispatcher import JobDispatcher
from media_preview_generator.jobs.job_tracker import JobTracker
from media_preview_generator.jobs.routing import Requirement
from media_preview_generator.jobs.worker import Worker
from media_preview_generator.processing.ffmpeg_exits import CodecNotSupportedError
from media_preview_generator.processing.file_waits import FileMustWait
from media_preview_generator.processing.publish_results import (
    MultiServerResult,
    MultiServerStatus,
    PublisherResult,
    PublisherStatus,
)
from tests.helpers.dispatch_builders import QUADRO, dispatch_config, named_pool, queued_items
from tests.helpers.pools import counted_pool
from tests.helpers.waiting import wait_for

pytest_plugins = ("tests.helpers.dispatcher",)

PROCESS = "media_preview_generator.processing.multi_server.process_canonical_path"
WAITING, OTHER = "/m/waiting.mkv", "/m/other.mkv"


def _made(path, status=MultiServerStatus.PUBLISHED, **extra):
    row = PublisherStatus.PUBLISHED if status is MultiServerStatus.PUBLISHED else PublisherStatus.SKIPPED_OUTPUT_EXISTS
    source = "extracted" if status is MultiServerStatus.PUBLISHED else "output_existed"
    return MultiServerResult(path, status, [PublisherResult("s1", "S1", "a", row, frame_source=source)], **extra)


class _Pipeline:
    """``process_canonical_path``: files need a worker, and the first run of ``WAITING`` has to wait."""

    def __init__(self, wait: FileMustWait, *, checks=()):
        self.wait = wait
        self.checks = list(checks)
        self.runs: list[str] = []
        self.kwargs: list[dict] = []

    def __call__(self, canonical_path, *, check_only=False, **kwargs):
        if check_only:
            if canonical_path == WAITING and self.checks:
                return self.checks.pop(0)
            return MultiServerResult(canonical_path, MultiServerStatus.NEEDS_GENERATION)
        self.runs.append(canonical_path)
        self.kwargs.append(kwargs)
        if canonical_path == WAITING and self.runs.count(WAITING) == 1:
            raise self.wait
        return _made(canonical_path)


@pytest.fixture
def outside():
    """The job's surroundings: its Files-panel rows as ``(path, outcome, worker)``, and the GPU fallback tracker."""
    rows: list[tuple] = []
    gpu = MagicMock()

    def note(path, outcome, _reason, worker, **_kwargs):
        rows.append((path, getattr(outcome, "value", outcome), worker))

    with (
        patch("media_preview_generator.jobs.worker.notify_file_result", side_effect=note),
        patch("media_preview_generator.jobs.file_results.notify_file_result", side_effect=note),
        patch("media_preview_generator.jobs.worker.get_gpu_fallback_tracker", return_value=gpu),
        patch("media_preview_generator.web.jobs.get_job_manager"),
    ):
        yield SimpleNamespace(rows=rows, gpu=gpu)


def _submit(dispatcher, *paths):
    return dispatcher.submit_items("j1", queued_items(*paths), dispatch_config(), MagicMock())


def _one_gpu_worker():
    return counted_pool(cpu_workers=0, gpu_workers=1, selected_gpus=[("NVIDIA", "cuda:0", {"name": "TITAN"})])


def test_other_files_run_meanwhile_and_the_file_is_then_finished_once(make_dispatcher, outside):
    ready = MagicMock(return_value=False)
    resume = MagicMock(return_value=_made(WAITING, slow_path_interval=6))
    pipeline = _Pipeline(FileMustWait("Plex", ready, 60, resume=resume, result=_made(WAITING)))
    with patch(PROCESS, side_effect=pipeline):
        dispatcher = make_dispatcher(_one_gpu_worker())
        tracker = _submit(dispatcher, WAITING, OTHER)
        wait_for(lambda: tracker.completed == 1 and tracker.held)
        assert pipeline.runs == [WAITING, OTHER]
        assert not dispatcher.worker_pool.has_busy_workers()
        assert tracker.progress_message() == "1 file waiting for Plex · 1/2 completed"
        resume.assert_not_called()

        ready.return_value = True
        assert tracker.wait(timeout=10)
        dispatcher.shutdown()

    assert pipeline.runs == [WAITING, OTHER], "what was done isn't done again"
    resume.assert_called_once()
    assert set(resume.call_args.kwargs) == {
        "cancel_check", "pause_check", "phase_callback", "progress_callback", "ffmpeg_threads_override",
    }  # fmt: skip
    assert (tracker.successful, tracker.failed) == (2, 0)
    assert tracker.outcome_counts["generated"] == 2
    assert tracker.publishers_aggregate["s1"]["counts"] == {"published": 2}
    assert (tracker.slow_path_files, tracker.slow_path_interval) == (1, 6)
    assert [(path, outcome) for path, outcome, _worker in outside.rows] == [
        (OTHER, "generated"),
        (WAITING, "generated"),
    ]
    assert outside.gpu.record.call_count == 2, "each file counts once for the GPU that decoded it"
    assert tracker.files == {}


def test_the_row_credits_the_worker_that_made_the_preview(make_dispatcher, outside):
    """What is left of a file needs no GPU, so another kind of worker can finish it."""
    ready = MagicMock(return_value=False)
    pipeline = _Pipeline(
        FileMustWait("Plex", ready, 60, resume=MagicMock(return_value=_made(WAITING)), result=_made(WAITING))
    )
    with patch(PROCESS, side_effect=pipeline):
        dispatcher = make_dispatcher(_one_gpu_worker())
        tracker = _submit(dispatcher, WAITING)
        wait_for(lambda: tracker.held)
        maker = dispatcher.worker_pool.workers[0].display_name
        dispatcher.worker_pool.workers[0].display_name = "Somebody else"
        ready.return_value = True
        assert tracker.wait(timeout=10)
        dispatcher.shutdown()

    assert outside.rows == [(WAITING, "generated", maker)]


def test_a_file_another_job_was_making_is_checked_again_and_needs_no_worker(make_dispatcher, outside):
    ready = MagicMock(return_value=False)
    needs = MultiServerResult(WAITING, MultiServerStatus.NEEDS_GENERATION)
    pipeline = _Pipeline(
        FileMustWait("another job", ready, 60), checks=[needs, _made(WAITING, MultiServerStatus.SKIPPED)]
    )
    with patch(PROCESS, side_effect=pipeline):
        dispatcher = make_dispatcher(_one_gpu_worker())
        tracker = _submit(dispatcher, WAITING)
        wait_for(lambda: tracker.held)
        assert tracker.progress_message() == "1 file waiting for another job · 0/1 completed"
        ready.return_value = True
        assert tracker.wait(timeout=10)
        dispatcher.shutdown()

    assert pipeline.runs == [WAITING]
    assert (tracker.successful, tracker.failed) == (1, 0)
    assert tracker.outcome_counts["skipped_bif_exists"] == 1
    assert tracker.files == {}


@pytest.mark.parametrize("requirement", [None, Requirement("Dolby Vision Profile 5", needs=True)], ids=["any", "gpu"])
def test_a_file_the_other_job_didnt_finish_goes_ahead_of_the_files_already_in_line(
    make_dispatcher, outside, requirement
):
    ready, other_runs, let_other_end = MagicMock(return_value=False), threading.Event(), threading.Event()
    pipeline = _Pipeline(FileMustWait("another job", ready, 60))

    def process(canonical_path, *, check_only=False, **kwargs):
        if canonical_path == OTHER and not check_only:
            other_runs.set()
            assert let_other_end.wait(10)
        return pipeline(canonical_path, check_only=check_only, **kwargs)

    with (
        patch(PROCESS, side_effect=process),
        patch.object(JobDispatcher, "_routing_can_matter", return_value=True),
        patch("media_preview_generator.jobs.dispatch_checks.file_requirement", return_value=requirement),
    ):
        dispatcher = make_dispatcher(_one_gpu_worker())
        tracker = _submit(dispatcher, WAITING, OTHER, "/m/last.mkv")
        assert other_runs.wait(10)
        wait_for(lambda: tracker.held and len(tracker.item_queue) == 1)
        ready.return_value = True
        wait_for(lambda: len(tracker.item_queue) == 2)
        let_other_end.set()
        assert tracker.wait(timeout=10)
        dispatcher.shutdown()

    assert pipeline.runs == [WAITING, OTHER, WAITING, "/m/last.mkv"]


def test_the_check_removes_what_a_replaced_file_left_behind(make_dispatcher, outside):
    """Another job made the previews meanwhile, so the file never reaches a worker, which would remove them."""
    checks = []

    def process(canonical_path, *, check_only=False, **kwargs):
        checks.append((check_only, kwargs["deleted_paths"]))
        return _made(canonical_path, MultiServerStatus.SKIPPED)

    with patch(PROCESS, side_effect=process):
        dispatcher = make_dispatcher(_one_gpu_worker())
        config = dispatch_config(webhook_deleted_paths=["/m/old/waiting.mkv"])
        tracker = dispatcher.submit_items("j1", queued_items(WAITING), config, MagicMock())
        assert tracker.wait(timeout=10)
        dispatcher.shutdown()

    assert checks == [(True, ["/m/old/waiting.mkv"])]


def test_the_file_goes_on_at_the_limit_although_nothing_said_it_could(make_dispatcher, outside):
    pipeline = _Pipeline(FileMustWait("another job", lambda: False, 0.2))
    with patch(PROCESS, side_effect=pipeline):
        dispatcher = make_dispatcher(_one_gpu_worker())
        tracker = _submit(dispatcher, WAITING)
        assert tracker.wait(timeout=10)
        dispatcher.shutdown()

    assert pipeline.runs == [WAITING, WAITING]
    assert tracker.outcome_counts["generated"] == 1


def test_a_cancelled_job_doesnt_wait_for_the_file(make_dispatcher, outside):
    resume = MagicMock()
    with patch(PROCESS, side_effect=_Pipeline(FileMustWait("Plex", lambda: False, 60, resume=resume))):
        dispatcher = make_dispatcher(_one_gpu_worker())
        tracker = _submit(dispatcher, WAITING)
        wait_for(lambda: tracker.held)
        tracker.cancel()
        assert tracker.wait(timeout=10)
        dispatcher.shutdown()

    resume.assert_not_called()
    assert tracker.failed_paths == [WAITING]


def test_a_rerun_on_the_cpu_waits_in_place(make_dispatcher, outside):
    """Put aside, the file would start again on the GPU that couldn't decode it."""
    pipeline = _Pipeline(CodecNotSupportedError("no NVDEC for this"))
    with patch(PROCESS, side_effect=pipeline):
        dispatcher = make_dispatcher(_one_gpu_worker())
        tracker = _submit(dispatcher, WAITING)
        assert tracker.wait(timeout=10)
        dispatcher.shutdown()

    assert [kwargs["may_wait"] for kwargs in pipeline.kwargs] == [True, False]


def test_a_gpu_that_refused_the_file_can_still_finish_it():
    """What is left needs no GPU, so the first GPU's refusal must not turn it into a CPU fallback."""
    dispatcher = JobDispatcher(named_pool("quadro", "intel"))
    refused_by, made_by = dispatcher.worker_pool.workers
    (item,) = queued_items(WAITING)
    tracker = JobTracker("j1", [], dispatch_config(), MagicMock())
    dispatcher._trackers["j1"] = tracker
    tracker.file_record(WAITING).gpu_errors = {f"gpu:{QUADRO}": CodecNotSupportedError("no NVDEC for this")}
    made_by.last_task_wait = FileMustWait("Plex", lambda: True, 60, resume=MagicMock(), result=_made(WAITING))

    dispatcher._hold_file(made_by, tracker, item, 60)
    tracker.release_held(time.monotonic())
    with patch.object(Worker, "assign_task", autospec=True) as assign:
        dispatcher._assign_tasks()

    assert assign.call_args.args[:2] == (refused_by, item)
    assert assign.call_args.kwargs["resumes"] is made_by.last_task_wait
    assert assign.call_args.kwargs["gpu_error"] is None
    assert not assign.call_args.kwargs["gpus_refused"]
