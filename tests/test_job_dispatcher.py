"""
Tests for the JobDispatcher multi-job concurrent dispatch system.

Verifies that multiple jobs can share workers, idle workers pick up items
from the next job, and per-job pause/cancel work independently.
"""

import threading
import time
from unittest.mock import MagicMock, patch

import pytest

from media_preview_generator.jobs.dispatcher import (
    JobDispatcher,
    JobTracker,
    reset_dispatcher,
)
from media_preview_generator.jobs.worker import WorkerPool
from media_preview_generator.processing import (
    CodecNotSupportedError,
)
from tests.conftest import _ms, _pi_list_or_passthrough

# ---------------------------------------------------------------------------
# Helpers
# ---------------------------------------------------------------------------


def _make_config(cpu_threads=1, gpu_threads=0):
    config = MagicMock()
    config.cpu_threads = cpu_threads
    config.gpu_threads = gpu_threads
    config.worker_pool_timeout = 5
    return config


def _make_gpu_list(n=1):
    return [("nvidia", f"/dev/nvidia{i}", {"name": f"RTX 4090 #{i}"}) for i in range(n)]


def _fake_process_item(*args, **kwargs):
    # Post-#243 the dispatcher runs a check_only scan pass first. Report
    # NEEDS_GENERATION there so the item flows on to a processing worker
    # (where these tests assert worker/dispatch behaviour); the processing
    # call then returns a normal generated result.
    if kwargs.get("check_only"):
        from media_preview_generator.processing.multi_server import (
            MultiServerResult,
            MultiServerStatus,
        )

        return MultiServerResult(
            canonical_path=kwargs.get("canonical_path", "") or "",
            status=MultiServerStatus.NEEDS_GENERATION,
        )
    time.sleep(0.02)
    return _ms("generated")


# ---------------------------------------------------------------------------
# JobTracker unit tests
# ---------------------------------------------------------------------------


class TestJobTracker:
    def test_record_completion_success(self):
        tracker = JobTracker(
            job_id="job-1",
            items=_pi_list_or_passthrough([("k1", "t1", "movie"), ("k2", "t2", "movie")]),
            config=_make_config(),
            registry=MagicMock(),
        )
        assert tracker.total_items == 2
        assert tracker.completed == 0

        tracker.record_completion(True, "Worker 1", "t1")
        assert tracker.successful == 1
        assert tracker.failed == 0
        assert not tracker.done_event.is_set()

        tracker.record_completion(True, "Worker 2", "t2")
        assert tracker.successful == 2
        assert tracker.done_event.is_set()

    def test_record_completion_failure(self):
        tracker = JobTracker(
            job_id="job-1",
            items=_pi_list_or_passthrough([("k1", "t1", "movie")]),
            config=_make_config(),
            registry=MagicMock(),
        )
        tracker.record_completion(False, "Worker 1", "t1")
        assert tracker.failed == 1
        assert tracker.done_event.is_set()

    def test_cancel_drains_queue(self):
        items = [("k1", "t1", "movie"), ("k2", "t2", "movie"), ("k3", "t3", "movie")]
        tracker = JobTracker(
            job_id="job-1",
            items=_pi_list_or_passthrough(items),
            config=_make_config(),
            registry=MagicMock(),
        )
        # Items now enter the checking queue first (item_queue receives only
        # items the check stage flags as needing FFmpeg).
        assert len(tracker.check_queue) == 3
        assert len(tracker.item_queue) == 0
        tracker.cancel()
        assert len(tracker.check_queue) == 0
        assert len(tracker.item_queue) == 0
        assert tracker.cancelled
        assert tracker.done_event.is_set()
        assert tracker.failed == 3

    def test_is_cancelled_stays_true_after_the_jobs_flag_is_cleared_when_the_tracker_was_cancelled(self):
        # A cancel ends the job's wait while its files may still run; the job's teardown then clears its flag. The
        # files' work reads is_cancelled, so it must not flip back.
        flag = threading.Event()
        tracker = JobTracker(
            job_id="job-1",
            items=_pi_list_or_passthrough([("k1", "t1", "movie")]),
            config=_make_config(),
            registry=MagicMock(),
            callbacks={"cancel_check": flag.is_set},
        )
        assert tracker.is_cancelled() is False
        flag.set()
        assert tracker.is_cancelled() is True
        tracker.cancel()
        flag.clear()
        assert tracker.is_cancelled() is True

    def test_is_cancelled_without_a_cancel_callback_is_true_only_once_the_tracker_is_cancelled(self):
        tracker = JobTracker(
            job_id="job-1",
            items=_pi_list_or_passthrough([("k1", "t1", "movie")]),
            config=_make_config(),
            registry=MagicMock(),
        )
        assert tracker.is_cancelled() is False
        tracker.cancel()
        assert tracker.is_cancelled() is True

    def test_get_result(self):
        tracker = JobTracker(
            job_id="job-1",
            items=_pi_list_or_passthrough([("k1", "t1", "movie")]),
            config=_make_config(),
            registry=MagicMock(),
        )
        tracker.record_completion(True, "W", "t1")
        result = tracker.get_result()
        assert result["completed"] == 1
        assert result["failed"] == 0
        assert result["total"] == 1
        assert result["cancelled"] is False

    def test_callbacks_fire(self):
        progress_calls = []
        item_calls = []

        tracker = JobTracker(
            job_id="job-1",
            items=_pi_list_or_passthrough([("k1", "t1", "movie")]),
            config=_make_config(),
            registry=MagicMock(),
            callbacks={
                "progress_callback": lambda c, t, m, percent_override=None: progress_calls.append((c, t)),
                "on_item_complete": lambda dn, t, s: item_calls.append((dn, t, s)),
            },
        )
        tracker.record_completion(True, "CPU 1", "t1")
        assert len(progress_calls) == 1
        assert progress_calls[0] == (1, 1)
        assert item_calls == [("CPU 1", "t1", True)]


# ---------------------------------------------------------------------------
# JobDispatcher integration tests
# ---------------------------------------------------------------------------


class TestJobDispatcher:
    @pytest.fixture(autouse=True)
    def _reset(self):
        reset_dispatcher()
        yield
        reset_dispatcher()

    @patch("media_preview_generator.processing.multi_server.process_canonical_path")
    def test_single_job_completes(self, mock_process):
        """A single job with multiple items completes via the dispatcher."""
        mock_process.side_effect = _fake_process_item

        pool = WorkerPool(gpu_workers=0, cpu_workers=2, selected_gpus=[])
        dispatcher = JobDispatcher(pool)

        items = [
            ("/key/1", "Movie 1", "movie"),
            ("/key/2", "Movie 2", "movie"),
            ("/key/3", "Movie 3", "movie"),
        ]
        tracker = dispatcher.submit_items(
            job_id="job-1",
            items=_pi_list_or_passthrough(items),
            config=_make_config(),
            registry=MagicMock(),
        )
        completed = tracker.wait(timeout=10)
        assert completed, "Tracker should complete within timeout"
        result = tracker.get_result()
        assert result["completed"] == 3
        assert result["failed"] == 0
        dispatcher.shutdown()

    @patch("media_preview_generator.processing.multi_server.process_canonical_path")
    def test_assigned_item_line_is_debug_not_info(self, mock_process, loguru_caplog):
        # The pickup line (preview or Intro & Credits) already names the file; this line would only duplicate it.
        mock_process.side_effect = _fake_process_item

        pool = WorkerPool(gpu_workers=0, cpu_workers=1, selected_gpus=[])
        dispatcher = JobDispatcher(pool)

        tracker = dispatcher.submit_items(
            job_id="job-1",
            items=_pi_list_or_passthrough([("/key/1", "Movie 1", "movie")]),
            config=_make_config(),
            registry=MagicMock(),
        )
        assert tracker.wait(timeout=10)
        dispatcher.shutdown()

        assigned = [r for r in loguru_caplog.records if "assigned canonical item" in r.message]
        assert assigned and all(r.levelname == "DEBUG" for r in assigned)

    @patch("media_preview_generator.processing.multi_server.process_canonical_path")
    def test_two_jobs_share_workers(self, mock_process):
        """Two jobs submitted concurrently share workers."""
        mock_process.side_effect = _fake_process_item

        pool = WorkerPool(gpu_workers=0, cpu_workers=3, selected_gpus=[])
        dispatcher = JobDispatcher(pool)

        items_a = [("/a/1", "A1", "movie"), ("/a/2", "A2", "movie")]
        items_b = [
            ("/b/1", "B1", "movie"),
            ("/b/2", "B2", "movie"),
            ("/b/3", "B3", "movie"),
        ]

        tracker_a = dispatcher.submit_items(
            job_id="job-a",
            items=_pi_list_or_passthrough(items_a),
            config=_make_config(),
            registry=MagicMock(),
        )
        tracker_b = dispatcher.submit_items(
            job_id="job-b",
            items=_pi_list_or_passthrough(items_b),
            config=_make_config(),
            registry=MagicMock(),
        )

        assert tracker_a.wait(timeout=10)
        assert tracker_b.wait(timeout=10)

        assert tracker_a.get_result()["completed"] == 2
        assert tracker_b.get_result()["completed"] == 3
        dispatcher.shutdown()

    @patch("media_preview_generator.processing.multi_server.process_canonical_path")
    def test_idle_workers_pick_up_next_job(self, mock_process):
        """If job A has 1 item and 3 workers, free workers spill to job B."""
        call_log = []
        active = {"now": 0, "max": 0}
        lock = threading.Lock()

        def tracking_process(*args, canonical_path=None, **kwargs):
            if kwargs.get("check_only"):
                return _fake_process_item(*args, canonical_path=canonical_path, **kwargs)
            with lock:
                call_log.append(canonical_path)
                active["now"] += 1
                active["max"] = max(active["max"], active["now"])
            time.sleep(0.05)
            with lock:
                active["now"] -= 1
            return _ms("generated", canonical_path=canonical_path or "/data/test.mkv")

        mock_process.side_effect = tracking_process

        pool = WorkerPool(gpu_workers=0, cpu_workers=3, selected_gpus=[])
        dispatcher = JobDispatcher(pool)

        tracker_a = dispatcher.submit_items(
            job_id="job-a",
            items=_pi_list_or_passthrough([("/a/1", "A1", "movie")]),
            config=_make_config(),
            registry=MagicMock(),
        )
        tracker_b = dispatcher.submit_items(
            job_id="job-b",
            items=_pi_list_or_passthrough(
                [
                    ("/b/1", "B1", "movie"),
                    ("/b/2", "B2", "movie"),
                    ("/b/3", "B3", "movie"),
                ]
            ),
            config=_make_config(),
            registry=MagicMock(),
        )

        assert tracker_a.wait(timeout=10)
        assert tracker_b.wait(timeout=10)

        assert tracker_a.get_result()["completed"] == 1
        assert tracker_b.get_result()["completed"] == 3

        # All 4 items should be processed; the /a/1 canonical_path must appear.
        # _pi() builds canonical_paths from the first tuple element via
        # f"/data/{key.strip('/').replace('/', '_')}.mkv".
        assert "/data/a_1.mkv" in call_log
        assert set(call_log) == {"/data/a_1.mkv", "/data/b_1.mkv", "/data/b_2.mkv", "/data/b_3.mkv"}
        assert active["max"] >= 2, "free workers must run job B's items alongside job A's, not serially"
        dispatcher.shutdown()

    @patch("media_preview_generator.processing.multi_server.process_canonical_path")
    def test_cancel_one_job_others_continue(self, mock_process):
        """Cancelling one job does not affect other jobs."""
        processing_started = threading.Event()

        def slow_process(*args, **kwargs):
            processing_started.set()
            time.sleep(0.15)
            return _ms("generated")

        mock_process.side_effect = slow_process

        pool = WorkerPool(gpu_workers=0, cpu_workers=2, selected_gpus=[])
        dispatcher = JobDispatcher(pool)

        cancelled = threading.Event()

        tracker_a = dispatcher.submit_items(
            job_id="job-a",
            items=_pi_list_or_passthrough(
                [
                    ("/a/1", "A1", "movie"),
                    ("/a/2", "A2", "movie"),
                    ("/a/3", "A3", "movie"),
                ]
            ),
            config=_make_config(),
            registry=MagicMock(),
            callbacks={"cancel_check": lambda: cancelled.is_set()},
        )
        tracker_b = dispatcher.submit_items(
            job_id="job-b",
            items=_pi_list_or_passthrough([("/b/1", "B1", "movie")]),
            config=_make_config(),
            registry=MagicMock(),
        )

        # Wait for processing to actually start before cancelling — previously
        # a flaky 50 ms sleep could beat the dispatcher on slow CI agents.
        assert processing_started.wait(timeout=5), "expected processing to start"
        cancelled.set()

        assert tracker_a.wait(timeout=10)
        assert tracker_b.wait(timeout=10)

        result_a = tracker_a.get_result()
        result_b = tracker_b.get_result()
        assert result_a["cancelled"]
        assert result_b["completed"] == 1
        assert not result_b["cancelled"]
        dispatcher.shutdown()

    @patch("media_preview_generator.processing.multi_server.process_canonical_path")
    def test_pause_one_job_others_continue(self, mock_process):
        """Pausing one job lets other jobs continue."""
        mock_process.side_effect = _fake_process_item

        pool = WorkerPool(gpu_workers=0, cpu_workers=2, selected_gpus=[])
        dispatcher = JobDispatcher(pool)

        paused = threading.Event()
        paused.set()  # Start paused

        # Job A is paused; Job B should still run
        tracker_a = dispatcher.submit_items(
            job_id="job-a",
            items=_pi_list_or_passthrough([("/a/1", "A1", "movie")]),
            config=_make_config(),
            registry=MagicMock(),
            callbacks={"pause_check": lambda: paused.is_set()},
        )
        tracker_b = dispatcher.submit_items(
            job_id="job-b",
            items=_pi_list_or_passthrough([("/b/1", "B1", "movie"), ("/b/2", "B2", "movie")]),
            config=_make_config(),
            registry=MagicMock(),
        )

        # Job B should finish while A is paused
        assert tracker_b.wait(timeout=10)
        assert tracker_b.get_result()["completed"] == 2

        # Job A should not be done yet
        assert not tracker_a.done_event.is_set()
        assert tracker_a.completed == 0

        # Unpause job A
        paused.clear()
        assert tracker_a.wait(timeout=10)
        assert tracker_a.get_result()["completed"] == 1
        dispatcher.shutdown()

    @patch("media_preview_generator.processing.multi_server.process_canonical_path")
    def test_gpu_fallback_routes_to_correct_job(self, mock_process):
        """GPU codec fallback items route back to the correct job tracker."""
        call_count = {"gpu": 0, "cpu": 0}

        def mixed_process(*args, gpu=None, **kwargs):
            if kwargs.get("check_only"):
                return _fake_process_item(*args, **kwargs)
            if gpu:
                call_count["gpu"] += 1
                raise CodecNotSupportedError("unsupported on GPU")
            call_count["cpu"] += 1
            time.sleep(0.02)
            return _ms("generated")

        mock_process.side_effect = mixed_process

        gpus = _make_gpu_list(1)
        pool = WorkerPool(gpu_workers=1, cpu_workers=0, selected_gpus=gpus)
        dispatcher = JobDispatcher(pool)

        config = _make_config(cpu_threads=0, gpu_threads=1)
        tracker = dispatcher.submit_items(
            job_id="job-fb",
            items=_pi_list_or_passthrough([("/fb/1", "Fallback Movie", "movie")]),
            config=config,
            registry=MagicMock(),
        )

        assert tracker.wait(timeout=10)
        result = tracker.get_result()
        # The item should complete once (via CPU fallback)
        assert result["completed"] == 1
        assert result["failed"] == 0
        assert call_count == {"gpu": 1, "cpu": 1}
        dispatcher.shutdown()

    @patch("media_preview_generator.processing.multi_server.process_canonical_path")
    def test_mixed_success_and_failure(self, mock_process):
        """Items that succeed and fail are tracked correctly per job."""

        def alternating_process(*args, canonical_path=None, **kwargs):
            if kwargs.get("check_only"):
                return _fake_process_item(*args, canonical_path=canonical_path, **kwargs)
            time.sleep(0.02)
            if canonical_path in {"/data/k_2.mkv", "/data/k_4.mkv"}:
                raise RuntimeError("boom")
            return _ms("generated", canonical_path=canonical_path)

        mock_process.side_effect = alternating_process

        pool = WorkerPool(gpu_workers=0, cpu_workers=2, selected_gpus=[])
        dispatcher = JobDispatcher(pool)

        items = [
            ("/k/1", "M1", "movie"),
            ("/k/2", "M2", "movie"),
            ("/k/3", "M3", "movie"),
            ("/k/4", "M4", "movie"),
        ]
        tracker = dispatcher.submit_items(
            job_id="job-mix",
            items=_pi_list_or_passthrough(items),
            config=_make_config(),
            registry=MagicMock(),
        )
        assert tracker.wait(timeout=10)
        result = tracker.get_result()
        assert result["completed"] == 2
        assert result["failed"] == 2
        dispatcher.shutdown()

    @patch("media_preview_generator.processing.multi_server.process_canonical_path")
    def test_submit_after_previous_completes(self, mock_process):
        """A second job can be submitted after the first finishes."""
        mock_process.side_effect = _fake_process_item

        pool = WorkerPool(gpu_workers=0, cpu_workers=1, selected_gpus=[])
        dispatcher = JobDispatcher(pool)

        t1 = dispatcher.submit_items(
            job_id="job-1",
            items=_pi_list_or_passthrough([("/k/1", "M1", "movie")]),
            config=_make_config(),
            registry=MagicMock(),
        )
        assert t1.wait(timeout=10)
        assert t1.get_result()["completed"] == 1

        t2 = dispatcher.submit_items(
            job_id="job-2",
            items=_pi_list_or_passthrough([("/k/2", "M2", "movie"), ("/k/3", "M3", "movie")]),
            config=_make_config(),
            registry=MagicMock(),
        )
        assert t2.wait(timeout=10)
        assert t2.get_result()["completed"] == 2
        dispatcher.shutdown()

    @patch("media_preview_generator.processing.multi_server.process_canonical_path")
    def test_same_priority_jobs_take_turns(self, mock_process):
        """Same-priority jobs alternate, so the second job's files are not stuck behind all of the first's."""
        dispatch_order = []

        def tracking_process(*args, canonical_path=None, **kwargs):
            dispatch_order.append(canonical_path)
            time.sleep(0.02)
            return _ms("generated", canonical_path=canonical_path or "/data/test.mkv")

        mock_process.side_effect = tracking_process

        pool = WorkerPool(gpu_workers=0, cpu_workers=1, selected_gpus=[])
        dispatcher = JobDispatcher(pool)

        tracker_a = dispatcher.submit_items(
            job_id="job-a",
            items=_pi_list_or_passthrough(
                [
                    ("/a/1", "A1", "movie"),
                    ("/a/2", "A2", "movie"),
                    ("/a/3", "A3", "movie"),
                ]
            ),
            config=_make_config(),
            registry=MagicMock(),
        )
        tracker_b = dispatcher.submit_items(
            job_id="job-b",
            items=_pi_list_or_passthrough([("/b/1", "B1", "movie"), ("/b/2", "B2", "movie")]),
            config=_make_config(),
            registry=MagicMock(),
        )

        assert tracker_a.wait(timeout=10)
        assert tracker_b.wait(timeout=10)

        # With 1 worker, job A goes first (submitted first), then the jobs take turns.
        # _pi() builds canonical_paths from f"/data/{key.strip('/').replace('/', '_')}.mkv".
        assert dispatch_order == ["/data/a_1.mkv", "/data/b_1.mkv", "/data/a_2.mkv", "/data/b_2.mkv", "/data/a_3.mkv"]
        dispatcher.shutdown()

    @patch("media_preview_generator.processing.multi_server.process_canonical_path")
    def test_outcome_counts_merged_to_tracker(self, mock_process):
        """Per-task outcome deltas are correctly merged into the tracker."""
        mock_process.side_effect = _fake_process_item

        pool = WorkerPool(gpu_workers=0, cpu_workers=1, selected_gpus=[])
        dispatcher = JobDispatcher(pool)

        tracker = dispatcher.submit_items(
            job_id="job-oc",
            items=_pi_list_or_passthrough([("/k/1", "M1", "movie"), ("/k/2", "M2", "movie")]),
            config=_make_config(),
            registry=MagicMock(),
        )
        assert tracker.wait(timeout=10)
        result = tracker.get_result()
        assert result["completed"] == 2
        assert result["outcome"].get("generated", 0) == 2
        dispatcher.shutdown()

    def test_merge_worker_outcome_aggregates_publishers_per_server(self):
        """D12 — _merge_worker_outcome folds per-task publisher rows into
        a per-server aggregate (server_id → status counts) on the
        tracker. The earlier per-task append path made job.publishers
        grow O(files × servers); the aggregate keeps it bounded by the
        number of registered media servers, regardless of file count."""
        pool = WorkerPool(gpu_workers=0, cpu_workers=1, selected_gpus=[])
        dispatcher = JobDispatcher(pool)
        try:
            tracker = JobTracker(
                job_id="job-agg",
                items=[],
                config=_make_config(),
                registry=MagicMock(),
            )
            with patch.object(
                __import__("media_preview_generator.web.jobs", fromlist=["get_job_manager"]),
                "get_job_manager",
                return_value=MagicMock(),
            ):
                # Two files × two servers — what bloated the row before.
                worker_a = MagicMock()
                worker_a.last_task_outcome_delta.return_value = {"generated": 1}
                worker_a.last_publishers = [
                    {"server_id": "p1", "server_name": "Plex", "server_type": "plex", "status": "published"},
                    {"server_id": "e1", "server_name": "Emby", "server_type": "emby", "status": "published"},
                ]
                dispatcher._merge_worker_outcome(worker_a, tracker)

                worker_b = MagicMock()
                worker_b.last_task_outcome_delta.return_value = {"generated": 1}
                worker_b.last_publishers = [
                    {"server_id": "p1", "server_name": "Plex", "server_type": "plex", "status": "published"},
                    {"server_id": "e1", "server_name": "Emby", "server_type": "emby", "status": "failed"},
                ]
                dispatcher._merge_worker_outcome(worker_b, tracker)

            agg = tracker.publishers_aggregate
            assert set(agg.keys()) == {"p1", "e1"}
            assert agg["p1"]["counts"] == {"published": 2}
            assert agg["e1"]["counts"] == {"published": 1, "failed": 1}
            assert agg["p1"]["server_type"] == "plex"
            assert agg["e1"]["server_name"] == "Emby"
        finally:
            dispatcher.shutdown()

    @patch("media_preview_generator.processing.multi_server.process_canonical_path")
    def test_drain_orphaned_fallback_routes_to_tracker(self, mock_process):
        """Draining orphan fallback items attributes failures to the correct tracker."""

        def gpu_codec_fail(*args, **kwargs):
            raise CodecNotSupportedError("unsupported codec")

        mock_process.side_effect = gpu_codec_fail

        gpus = _make_gpu_list(1)
        config = _make_config(cpu_threads=0, gpu_threads=1)
        pool = WorkerPool(gpu_workers=1, cpu_workers=0, selected_gpus=gpus)
        dispatcher = JobDispatcher(pool)

        tracker = dispatcher.submit_items(
            job_id="job-drain",
            items=_pi_list_or_passthrough([("/d/1", "Drain1", "movie")]),
            config=config,
            registry=MagicMock(),
        )
        assert tracker.wait(timeout=10)
        result = tracker.get_result()
        # With no CPU workers and a GPU codec error the contract is exactly 1 failed, 0 completed.
        assert result["completed"] == 0, f"with no CPU fallback, GPU codec error must NOT mark complete; got {result!r}"
        assert result["failed"] == 1, f"GPU codec error with no fallback should mark exactly 1 failed; got {result!r}"
        dispatcher.shutdown()

    @patch("media_preview_generator.processing.multi_server.process_canonical_path")
    def test_cancel_passes_cancel_check_to_worker(self, mock_process):
        """The check stage and the worker get the tracker's cancel check, which reads the job's."""
        cancel_checks_received = []

        def capturing_process(*args, **kwargs):
            cancel_checks_received.append(kwargs.get("cancel_check"))
            if kwargs.get("check_only"):
                return _fake_process_item(*args, **kwargs)
            return _ms("generated")

        mock_process.side_effect = capturing_process

        pool = WorkerPool(gpu_workers=0, cpu_workers=1, selected_gpus=[])
        dispatcher = JobDispatcher(pool)

        def cancel_fn():
            return False

        tracker = dispatcher.submit_items(
            job_id="job-cc",
            items=_pi_list_or_passthrough([("/cc/1", "CC1", "movie")]),
            config=_make_config(),
            registry=MagicMock(),
            callbacks={"cancel_check": cancel_fn},
        )
        assert tracker.wait(timeout=10)

        assert cancel_checks_received == [tracker.is_cancelled, tracker.is_cancelled]  # check stage, then the worker
        assert tracker.cancel_check is cancel_fn
        dispatcher.shutdown()

    @patch("media_preview_generator.processing.multi_server.process_canonical_path")
    def test_cancelled_fallback_items_are_not_dispatched(self, mock_process):
        """Fallback items from a cancelled job are skipped, not assigned to CPU."""
        call_count = [0]
        cancelled = threading.Event()

        def process_fn(*args, **kwargs):
            call_count[0] += 1
            if call_count[0] == 1:
                cancelled.set()
                raise CodecNotSupportedError("test codec error")
            time.sleep(0.1)
            return _ms("generated")

        mock_process.side_effect = process_fn

        pool = WorkerPool(
            gpu_workers=1,
            cpu_workers=1,
            selected_gpus=[("NVIDIA", None, {"name": "Test GPU"})],
        )
        dispatcher = JobDispatcher(pool)

        tracker = dispatcher.submit_items(
            job_id="job-fb",
            items=_pi_list_or_passthrough([("/fb/1", "FB1", "movie")]),
            config=_make_config(cpu_threads=1),
            registry=MagicMock(),
            callbacks={"cancel_check": lambda: cancelled.is_set()},
        )
        assert tracker.wait(timeout=10)

        result = tracker.get_result()
        assert result["completed"] == 0
        # process_item should only have been called once (GPU), not a second
        # time for CPU fallback -- this is the core assertion.
        assert call_count[0] == 1
        dispatcher.shutdown()


# ---------------------------------------------------------------------------
# First-file progress visibility
# ---------------------------------------------------------------------------


class TestDispatchLoopOrdering:
    """Verify that task assignment happens before status emissions."""

    @patch("media_preview_generator.processing.multi_server.process_canonical_path", _fake_process_item)
    def test_first_worker_update_shows_busy_worker(self):
        """The first worker_callback emission should reflect a busy worker,
        not stale idle data from before task assignment."""
        pool = WorkerPool(cpu_workers=1, gpu_workers=0, selected_gpus=[])
        dispatcher = JobDispatcher(pool)

        # A file is checked on its own thread before a worker gets it, and workers are idle (truthfully) until
        # then. Hold the dispatch tick that starts the check until the check has queued the file, so this tick is
        # the one that assigns it: the ordering under test is assign-then-emit within one tick.
        start_checks = dispatcher._submit_checks

        def start_checks_and_wait_for_them():
            start_checks()
            deadline = time.monotonic() + 10
            while dispatcher._checks_in_flight and time.monotonic() < deadline:
                time.sleep(0.001)

        dispatcher._submit_checks = start_checks_and_wait_for_them

        worker_snapshots = []

        def capture_workers(workers_list):
            worker_snapshots.append([(w["status"], w.get("current_title", "")) for w in workers_list])

        tracker = dispatcher.submit_items(
            job_id="order-test",
            items=_pi_list_or_passthrough([("k1", "File1", "movie")]),
            config=_make_config(),
            registry=MagicMock(),
            callbacks={"worker_callback": capture_workers},
        )
        assert tracker.wait(timeout=10)

        # The very first snapshot should show the worker as processing.
        assert len(worker_snapshots) > 0
        first_statuses = [s for s, _ in worker_snapshots[0]]
        assert "processing" in first_statuses, (
            f"Expected 'processing' in first worker update, got {worker_snapshots[0]}"
        )
        dispatcher.shutdown()


class TestInProgressFraction:
    """Verify that _get_in_progress_fraction reads live worker progress."""

    def test_fraction_from_busy_worker(self):
        """A worker at 50% on job X contributes 0.5 to that job's fraction."""
        pool = WorkerPool(cpu_workers=1, gpu_workers=0, selected_gpus=[])
        dispatcher = JobDispatcher(pool)

        # Manually set up a worker to look busy at 50%
        worker = pool._snapshot_workers()[0]
        worker.is_busy = True
        worker.current_job_id = "frac-job"
        worker.progress_percent = 50.0

        assert dispatcher._get_in_progress_fraction("frac-job") == pytest.approx(0.5)
        assert dispatcher._get_in_progress_fraction("other-job") == pytest.approx(0.0)
        dispatcher.shutdown()

    def test_fraction_zero_when_idle(self):
        """Idle workers contribute nothing."""
        pool = WorkerPool(cpu_workers=1, gpu_workers=0, selected_gpus=[])
        dispatcher = JobDispatcher(pool)
        assert dispatcher._get_in_progress_fraction("any") == pytest.approx(0.0)
        dispatcher.shutdown()


class TestProgressBarMonotonicity:
    """Regression: the bar must not bounce between 12% → 30% → 12% (D37).

    Two emit paths can fire for the same job:

    * ``JobTracker.record_completion`` fires on every completion
      (0.5Hz throttle).
    * ``JobDispatcher._emit_progress_updates`` fires periodically
      (3s throttle) and includes ``in_progress_fraction``.

    Before D37, the completion path emitted ``percent = completed/total``
    while the periodic path emitted ``percent = (completed +
    in_progress_fraction)/total``. With even one busy worker, the second
    value was higher — so the UI bar visibly jumped UP every 3s and
    fell back DOWN on the next completion. This test pins both paths
    to the same formula by wiring an in-flight fraction getter onto
    the tracker at submit time.
    """

    def test_record_completion_includes_in_flight_fraction(self):
        """Both emit paths must agree on the percent for a given (completed, fraction) pair."""
        pool = WorkerPool(cpu_workers=1, gpu_workers=0, selected_gpus=[])
        dispatcher = JobDispatcher(pool)

        # Force a synthetic in-flight worker for "monotone-job".
        worker = pool._snapshot_workers()[0]
        worker.is_busy = True
        worker.current_job_id = "monotone-job"
        worker.progress_percent = 80.0

        progress_calls: list[dict] = []

        def capture(current, total, message, percent_override=None):
            progress_calls.append({"current": current, "percent_override": percent_override})

        from media_preview_generator.jobs.dispatcher import JobTracker

        tracker = JobTracker(
            job_id="monotone-job",
            items=_pi_list_or_passthrough([("k1", "F1", "movie"), ("k2", "F2", "movie")]),
            config=_make_config(),
            registry=MagicMock(),
            callbacks={"progress_callback": capture},
        )
        tracker.in_progress_fraction_getter = lambda: dispatcher._get_in_progress_fraction("monotone-job")
        tracker.total_items = 100  # easier arithmetic

        # Path A: record_completion fires the completion-path emit.
        tracker.completed_when_recording = tracker.completed  # baseline
        tracker.successful = 12
        tracker._last_progress_update = 0.0  # bypass throttle
        tracker.record_completion(True, "CPU 1", "F1")  # successful → 13

        # Path B: dispatcher._emit_progress_updates would compute the same
        # formula. Mirror it inline so the assertion ties the two paths
        # together explicitly.
        in_flight = dispatcher._get_in_progress_fraction("monotone-job")
        path_b_percent = (tracker.completed + in_flight) / tracker.total_items * 100

        # Path A's emit should match Path B's formula. Without the D37
        # wiring, Path A would have emitted 13.0 while Path B emitted
        # 13.8 (12 completed + 0.8 fraction)/100 — visible jump.
        path_a_percent = progress_calls[-1]["percent_override"]
        assert path_a_percent == pytest.approx(path_b_percent), (
            f"Both emit paths must agree. record_completion={path_a_percent}, periodic={path_b_percent}"
        )
        dispatcher.shutdown()


class TestProgressCallbackPercentOverride:
    """Verify that progress_callback accepts percent_override."""

    @patch("media_preview_generator.processing.multi_server.process_canonical_path", _fake_process_item)
    def test_progress_includes_in_flight_work(self):
        """Progress percent should be non-zero while a file is processing,
        not stuck at 0% until the first completion."""
        pool = WorkerPool(cpu_workers=1, gpu_workers=0, selected_gpus=[])
        dispatcher = JobDispatcher(pool)

        progress_calls = []

        def capture_progress(current, total, message, percent_override=None):
            progress_calls.append(
                {
                    "current": current,
                    "total": total,
                    "message": message,
                    "percent_override": percent_override,
                }
            )

        tracker = dispatcher.submit_items(
            job_id="pct-test",
            items=_pi_list_or_passthrough([("k1", "F1", "movie"), ("k2", "F2", "movie")]),
            config=_make_config(),
            registry=MagicMock(),
            callbacks={"progress_callback": capture_progress},
        )
        assert tracker.wait(timeout=10)

        # Every completion callback now carries percent_override so the
        # bar can't bounce between the completion path and the periodic
        # path emitting different percent values for the same instant.
        completions = [c for c in progress_calls if c["current"] > 0]
        assert len(completions) >= 1, "Expected at least one completion callback"
        for c in completions:
            assert c["percent_override"] is not None, (
                "record_completion should pass percent_override so it stays "
                "in lock-step with _emit_progress_updates — see D37."
            )
        dispatcher.shutdown()


class TestReapRetrySkipThroughput:
    """Verify that fast-completing tasks (BIF-exists skips) are reaped
    within _assign_tasks so the worker can immediately receive the next
    item instead of waiting for the next dispatch cycle."""

    @pytest.fixture(autouse=True)
    def _reset(self):
        reset_dispatcher()
        yield
        reset_dispatcher()

    @patch("media_preview_generator.processing.multi_server.process_canonical_path")
    def test_fast_items_complete_quickly(self, mock_process):
        """Items that complete nearly instantly (< 1ms) should not each
        cost a full 5ms dispatch cycle.  With 10 instant items and 1
        worker, total wall time should be well under 100ms."""

        def instant_process(*args, **kwargs):
            return _ms("skipped_bif_exists")

        mock_process.side_effect = instant_process

        pool = WorkerPool(gpu_workers=0, cpu_workers=1, selected_gpus=[])
        dispatcher = JobDispatcher(pool)

        items = [(f"/key/{i}", f"Skip {i}", "movie") for i in range(10)]
        tracker = dispatcher.submit_items(
            job_id="skip-fast",
            items=_pi_list_or_passthrough(items),
            config=_make_config(),
            registry=MagicMock(),
        )
        assert tracker.wait(timeout=5), "Fast-skip items should complete quickly"
        assert tracker.get_result()["completed"] == 10
        dispatcher.shutdown()

    @patch("media_preview_generator.processing.multi_server.process_canonical_path")
    def test_slow_and_fast_items_mixed(self, mock_process):
        """When one worker is busy with a slow item, another worker
        should still cycle through fast items efficiently."""

        def mixed_process(*args, canonical_path=None, **kwargs):
            cp = canonical_path or ""
            if "slow" in cp:
                time.sleep(0.1)
                return _ms("generated", canonical_path=cp)
            return _ms("skipped_bif_exists", canonical_path=cp)

        mock_process.side_effect = mixed_process

        pool = WorkerPool(gpu_workers=0, cpu_workers=2, selected_gpus=[])
        dispatcher = JobDispatcher(pool)

        items = [
            ("/slow/1", "Slow Item", "movie"),
            ("/fast/1", "Fast 1", "movie"),
            ("/fast/2", "Fast 2", "movie"),
            ("/fast/3", "Fast 3", "movie"),
            ("/fast/4", "Fast 4", "movie"),
        ]
        tracker = dispatcher.submit_items(
            job_id="mixed",
            items=_pi_list_or_passthrough(items),
            config=_make_config(),
            registry=MagicMock(),
        )
        assert tracker.wait(timeout=5)
        result = tracker.get_result()
        assert result["completed"] == 5
        dispatcher.shutdown()


class TestPoolReconciliationOnDispatch:
    """Verify that _dispatch_items reconciles the pool with current settings
    even when the pool was originally created with 0 workers."""

    @pytest.fixture(autouse=True)
    def _reset(self):
        reset_dispatcher()
        yield
        reset_dispatcher()

    @patch("media_preview_generator.processing.multi_server.process_canonical_path")
    def test_pool_gains_workers_via_callback(self, mock_process):
        """A pool created with 0 GPU workers should gain workers when the
        worker_pool_callback reconciles with fresh settings."""
        mock_process.return_value = _ms("skipped_bif_exists")

        pool = WorkerPool(gpu_workers=0, cpu_workers=0, selected_gpus=[])
        assert len(pool.workers) == 0

        gpu_info = {
            "name": "Test GPU",
            "workers": 2,
            "ffmpeg_threads": 2,
            "type": "nvidia",
            "device": "/dev/dri/renderD128",
        }
        fresh_gpus = [("nvidia", "/dev/dri/renderD128", gpu_info)]

        pool.reconcile_gpu_workers(fresh_gpus)
        assert len(pool.workers) == 2
        assert all(w.worker_type == "GPU" for w in pool.workers)

        dispatcher = JobDispatcher(pool)
        items = [(f"/key/{i}", f"Item {i}", "movie") for i in range(4)]
        tracker = dispatcher.submit_items(
            job_id="reconciled",
            items=_pi_list_or_passthrough(items),
            config=_make_config(gpu_threads=2, cpu_threads=0),
            registry=MagicMock(),
        )
        assert tracker.wait(timeout=5), "Items should complete after reconciliation"
        assert tracker.get_result()["completed"] == 4
        dispatcher.shutdown()


class TestInflightJobGuard:
    """Verify _start_job_async skips duplicate calls for the same job ID."""

    def test_duplicate_call_is_skipped(self):
        from media_preview_generator.web.routes.job_runner import (
            _inflight_jobs,
            _inflight_lock,
            _start_job_async,
        )

        fake_id = "test-guard-12345"
        calls = []

        with _inflight_lock:
            _inflight_jobs.discard(fake_id)

        original_Thread = threading.Thread

        class SpyThread(original_Thread):
            def __init__(self, *a, **kw):
                calls.append("spawned")
                super().__init__(*a, **kw)

        with patch("media_preview_generator.web.routes.job_runner.threading.Thread", SpyThread):
            with _inflight_lock:
                _inflight_jobs.add(fake_id)

            _start_job_async(fake_id)
            assert len(calls) == 0, "Second call should not spawn a thread"

        with _inflight_lock:
            _inflight_jobs.discard(fake_id)


# ---------------------------------------------------------------------------
# D34 — sub-second worker visibility (state-change throttle bypass)
# ---------------------------------------------------------------------------


class TestEmitWorkerUpdatesStateChangeBypass:
    """D34 hindsight test: ``_emit_worker_updates`` must bypass the 1Hz
    throttle whenever any worker's busy state has flipped since the
    previous emit pass.

    Without the bypass, sub-second tasks (skip-cached BIF exists, frame-
    cache hits) flickered processing→idle inside a single 1-second
    throttle window and the user saw NO worker activity at all (the
    user-flagged "I see progress sometimes but not for this job"
    symptom from incident D34 / commit a64030c).

    Pin point: in ``dispatcher.py``
    ``state_changed = current_busy != self._last_worker_busy_snapshot``
    plus the ``or state_changed`` clause on the throttle check.
    """

    @pytest.fixture(autouse=True)
    def _reset(self):
        reset_dispatcher()
        yield
        reset_dispatcher()

    def _make_dispatcher_with_two_workers(self):
        pool = WorkerPool(cpu_workers=2, gpu_workers=0, selected_gpus=[])
        dispatcher = JobDispatcher(pool)
        return dispatcher, pool

    def _make_tracker(self, dispatcher, callback):
        from media_preview_generator.jobs.dispatcher import JobTracker

        tracker = JobTracker(
            job_id="d34-job",
            items=_pi_list_or_passthrough([("k1", "Item 1", "movie")]),
            config=_make_config(),
            registry=MagicMock(),
            callbacks={"worker_callback": callback},
        )
        # Register on dispatcher so _emit_worker_updates picks it up.
        with dispatcher._trackers_lock:
            dispatcher._trackers["d34-job"] = tracker
        return tracker

    def test_state_change_bypasses_subsecond_throttle(self):
        """Two back-to-back emits with worker.is_busy flipped between them
        must both fire the worker_callback even though the second emit is
        ~0ms after the first (well inside the 1Hz throttle window).

        Then a third emit with NO state change must NOT fire the callback
        because the throttle is still active.

        Real wall-clock timing — no freezing. The two flipped emits run
        back-to-back so the gap is naturally << 1 second.
        """
        dispatcher, pool = self._make_dispatcher_with_two_workers()
        try:
            callback_calls: list[list[dict]] = []
            tracker = self._make_tracker(dispatcher, callback=callback_calls.append)

            workers = pool._snapshot_workers()
            assert len(workers) == 2, "Test needs exactly 2 workers to flip one"
            w0, w1 = workers
            # Establish baseline state on the dispatcher snapshot so the
            # FIRST emit below already counts as a state change (idle
            # snapshot {} → {w0:False, w1:False}). This call also primes
            # tracker._last_worker_update so the SECOND emit's throttle
            # check is genuinely contested.
            w0.is_busy = False
            w1.is_busy = False

            # --- Emit #1: idle baseline. State CHANGED (snapshot was {}
            # before init) so the callback should fire even though
            # _last_worker_update == 0.0 happens to be > 1 second old.
            dispatcher._emit_worker_updates()
            assert len(callback_calls) == 1, "Emit #1 should fire (state change from empty snapshot)"
            time_after_first = tracker._last_worker_update
            assert time_after_first > 0.0, "Emit #1 should have stamped _last_worker_update"

            # --- Emit #2: flip w0 busy → state changed → BYPASS throttle.
            # This is the load-bearing case. Without the bypass the
            # throttle (now - last < 1.0) would suppress this callback.
            w0.is_busy = True
            dispatcher._emit_worker_updates()
            assert len(callback_calls) == 2, "Emit #2 must fire despite sub-second gap because w0.is_busy flipped"
            elapsed_emit2 = tracker._last_worker_update - time_after_first
            assert elapsed_emit2 < 1.0, (
                f"This test only proves the bypass if emit #2 ran within 1s of "
                f"emit #1; got elapsed={elapsed_emit2:.4f}s. Slow CI? Increase parallelism."
            )

            # --- Emit #3: NO state change (snapshot already {w0:True,
            # w1:False}). Throttle still active (< 1s since emit #2). The
            # callback must NOT fire — that's the other half of the
            # contract: throttle is real when state is stable.
            dispatcher._emit_worker_updates()
            assert len(callback_calls) == 2, (
                "Emit #3 must NOT fire — no state change AND throttle still active. "
                "If this fired, the bypass condition is too loose (always-fire)."
            )
        finally:
            dispatcher.shutdown()

    def test_throttle_still_active_when_no_state_change(self):
        """Inverse cell of the matrix: rapid-fire emits with stable busy
        state must respect the 1Hz throttle.

        Guards against an over-eager fix that drops the throttle entirely
        ("just always emit on every loop iteration"). The user-observed
        symptom was missing emits, not surplus emits — surplus emits
        flood SocketIO and rebuild the workers panel ~100x/sec, the
        problem the throttle existed to solve in the first place.
        """
        dispatcher, pool = self._make_dispatcher_with_two_workers()
        try:
            callback_calls: list[list[dict]] = []
            self._make_tracker(dispatcher, callback=callback_calls.append)

            workers = pool._snapshot_workers()
            workers[0].is_busy = True
            workers[1].is_busy = False

            # First emit primes the snapshot AND fires (state changed
            # from {} to current).
            dispatcher._emit_worker_updates()
            assert len(callback_calls) == 1

            # Now emit 5 more times with the same state. The throttle
            # must suppress every one of them.
            for _ in range(5):
                dispatcher._emit_worker_updates()

            assert len(callback_calls) == 1, (
                f"Expected throttle to suppress 5 stable-state emits; got {len(callback_calls)} total callbacks"
            )
        finally:
            dispatcher.shutdown()

    def test_state_change_snapshot_includes_all_workers(self):
        """A flip on ANY worker (not just the first) must trip the
        bypass. Guards against a fix that only watches one worker or
        compares only worker[0].is_busy.
        """
        dispatcher, pool = self._make_dispatcher_with_two_workers()
        try:
            callback_calls: list[list[dict]] = []
            self._make_tracker(dispatcher, callback=callback_calls.append)

            workers = pool._snapshot_workers()
            # Prime: both idle.
            workers[0].is_busy = False
            workers[1].is_busy = False
            dispatcher._emit_worker_updates()
            assert len(callback_calls) == 1, "baseline emit"

            # Flip the SECOND worker only, leave w0 idle.
            workers[1].is_busy = True
            dispatcher._emit_worker_updates()
            assert len(callback_calls) == 2, (
                "Flipping w1 (not w0) must still trigger the bypass — "
                "the snapshot dict compares all worker IDs, not just one."
            )
        finally:
            dispatcher.shutdown()


class TestGetOrCreateDispatcher:
    """The shared dispatcher for callers that don't build their own pool (Intro & Credits jobs)."""

    @pytest.fixture(autouse=True)
    def _reset(self, monkeypatch):
        # This class verifies the legacy embedded-caller fallback, independent
        # of any application SettingsManager another test initialized.
        monkeypatch.setattr("media_preview_generator.web.settings_manager.peek_settings_manager", lambda: None)
        reset_dispatcher()
        yield
        reset_dispatcher()

    @pytest.mark.parametrize(("gpus", "expected_gpu_workers"), [([], 0), (_make_gpu_list(1), 2)])
    def test_creates_pool_sized_from_worker_settings_when_none_exists(self, gpus, expected_gpu_workers):
        from media_preview_generator.jobs import dispatcher as dispatcher_mod

        with patch.object(dispatcher_mod, "WorkerPool") as pool_cls:
            created = dispatcher_mod.get_or_create_dispatcher(_make_config(cpu_threads=3, gpu_threads=2), gpus)

        pool_cls.assert_called_once_with(gpu_workers=expected_gpu_workers, cpu_workers=3, selected_gpus=gpus)
        assert created.worker_pool is pool_cls.return_value
        assert dispatcher_mod.get_dispatcher() is created

    def test_existing_dispatcher_is_reused_and_reconciled_to_the_gpu_selection(self):
        from media_preview_generator.jobs import dispatcher as dispatcher_mod

        pool = MagicMock()
        pool._snapshot_workers.return_value = []
        existing = dispatcher_mod.get_dispatcher(pool)
        gpus = _make_gpu_list(2)
        with patch.object(dispatcher_mod, "WorkerPool") as pool_cls:
            got = dispatcher_mod.get_or_create_dispatcher(_make_config(cpu_threads=3, gpu_threads=2), gpus)

        assert got is existing
        pool_cls.assert_not_called()
        pool.reconcile_gpu_workers.assert_called_once_with(gpus)

    def test_existing_dispatcher_with_no_gpu_selection_is_not_reconciled(self):
        from media_preview_generator.jobs import dispatcher as dispatcher_mod

        pool = MagicMock()
        pool._snapshot_workers.return_value = []
        existing = dispatcher_mod.get_dispatcher(pool)

        assert dispatcher_mod.get_or_create_dispatcher(_make_config(), []) is existing
        pool.reconcile_gpu_workers.assert_not_called()

    def test_reconcile_failure_still_returns_the_dispatcher(self):
        from media_preview_generator.jobs import dispatcher as dispatcher_mod

        pool = MagicMock()
        pool._snapshot_workers.return_value = []
        pool.reconcile_gpu_workers.side_effect = RuntimeError("device vanished")
        existing = dispatcher_mod.get_dispatcher(pool)

        assert dispatcher_mod.get_or_create_dispatcher(_make_config(), _make_gpu_list(1)) is existing

    def test_two_threads_starting_jobs_at_once_share_one_dispatcher_and_build_one_pool(self):
        from media_preview_generator.jobs import dispatcher as dispatcher_mod

        built = []
        both_checking = threading.Barrier(2)

        def slow_pool(**kwargs):
            built.append(kwargs)
            time.sleep(0.05)  # widen the window between "no dispatcher yet" and "dispatcher stored"
            pool = MagicMock()
            pool._snapshot_workers.return_value = []
            return pool

        results = []

        def start_job():
            both_checking.wait()
            results.append(dispatcher_mod.get_or_create_dispatcher(_make_config(cpu_threads=1), []))

        with patch.object(dispatcher_mod, "WorkerPool", side_effect=slow_pool):
            threads = [threading.Thread(target=start_job) for _ in range(2)]
            for t in threads:
                t.start()
            for t in threads:
                t.join(timeout=5)

        assert len(results) == 2 and results[0] is results[1]
        assert len(built) == 1, f"a second WorkerPool was built and leaked: {built}"


def _recording_tracker(job_id: str, total: int, callback) -> JobTracker:
    tracker = JobTracker(
        job_id=job_id,
        items=_pi_list_or_passthrough([(f"k{i}", f"t{i}", "movie") for i in range(total)]),
        config=_make_config(),
        registry=MagicMock(),
        callbacks={"progress_callback": callback},
    )
    tracker.work_started = True  # completions follow a pick; before one the banner says it is waiting for a worker
    return tracker


class TestProgressNeverEndsOnAStaleCount:
    """A slower thread's older count must never land after a newer one (job 6f150bfe ended on 3 of 4, "2/4")."""

    @staticmethod
    def _run_overtake(stale_emit):
        """Hold a non-final progress callback open, fire the job's final completion, then let the held one finish.

        Args:
            stale_emit: Called with the tracker at 2 of 4; must take it to 3 of 4 and emit that.

        Returns:
            Every (current, total, message, percent) the callback stored from the held emit onwards, in order.
        """
        stored = []
        armed = threading.Event()
        entered = threading.Event()
        release = threading.Event()

        def callback_that_is_slow_once(current, total, message, percent_override=None):
            if armed.is_set() and not entered.is_set():
                entered.set()
                release.wait(timeout=5)
            stored.append((current, total, message, percent_override))

        tracker = _recording_tracker("stale-job", 4, callback_that_is_slow_once)
        for title in ("t0", "t1"):
            tracker.record_completion(True, "CPU 1", title)
        stored.clear()
        armed.set()

        stale = threading.Thread(target=stale_emit, args=(tracker,))
        stale.start()
        assert entered.wait(timeout=5), "the non-final emit never reached the callback"
        final = threading.Thread(target=tracker.record_completion, args=(True, "CPU 2", "t3"))
        final.start()
        final.join(timeout=0.3)  # unserialised, the final emit overtakes here; serialised, it waits its turn
        release.set()
        stale.join(timeout=5)
        final.join(timeout=5)
        assert not stale.is_alive() and not final.is_alive()
        assert tracker.done_event.is_set()
        return stored

    _IN_ORDER = [
        (3, 4, "Checking existing previews… 3/4", 75.0),
        (4, 4, "Checking existing previews… 4/4", 100.0),
    ]

    def test_final_count_is_stored_last_when_an_earlier_completion_callback_finishes_late(self):
        def third_completion(tracker):
            tracker._last_progress_update = 0.0  # not throttled: this is the emit that gets held
            tracker.record_completion(True, "CPU 1", "t2")

        assert self._run_overtake(third_completion) == self._IN_ORDER

    def test_final_count_is_stored_last_when_a_periodic_emit_finishes_late(self):
        pool = WorkerPool(cpu_workers=1, gpu_workers=0, selected_gpus=[])
        dispatcher = JobDispatcher(pool)

        def third_completion_then_periodic_emit(tracker):
            tracker._last_progress_update = time.time()  # the completion's own emit is throttled away
            tracker.record_completion(True, "CPU 1", "t2")
            tracker._last_progress_update = 0.0
            dispatcher._trackers[tracker.job_id] = tracker
            dispatcher._emit_progress_updates()

        try:
            stored = self._run_overtake(third_completion_then_periodic_emit)
        finally:
            dispatcher.shutdown()

        assert stored == self._IN_ORDER

    def test_emitted_counts_never_go_backwards_and_each_message_matches_its_count(self):
        import itertools
        import random

        total = 240
        emitted = []
        ticks = itertools.count(step=10)

        def jittery_callback(current, total_items, message, percent_override=None):
            time.sleep(random.uniform(0, 0.001))  # widen the gap between reading the count and storing it
            emitted.append((current, total_items, message))

        tracker = _recording_tracker("monotonic-job", total, jittery_callback)
        pool = WorkerPool(cpu_workers=1, gpu_workers=0, selected_gpus=[])
        dispatcher = JobDispatcher(pool)
        dispatcher._trackers[tracker.job_id] = tracker
        stop = threading.Event()

        def complete(count):
            for i in range(count):
                tracker.record_completion(True, "CPU", f"t{i}")

        def periodic():
            while not stop.is_set():
                dispatcher._emit_progress_updates()

        # Every time.time() read is 10 s later than the last, so neither emit path is ever throttled.
        with patch("media_preview_generator.jobs.dispatcher.time") as fake_time:
            fake_time.time.side_effect = lambda: next(ticks)
            completers = [threading.Thread(target=complete, args=(total // 8,)) for _ in range(8)]
            ticker = threading.Thread(target=periodic)
            ticker.start()
            for t in completers:
                t.start()
            for t in completers:
                t.join(timeout=30)
            stop.set()
            ticker.join(timeout=30)
        dispatcher.shutdown()

        counts = [c for c, _t, _m in emitted]
        assert counts == sorted(counts), "a progress emit carried an older count than the one before it"
        assert emitted[-1] == (total, total, f"Checking existing previews… {total}/{total}")
        mismatched = [(c, m) for c, t, m in emitted if not m.endswith(f" {c}/{t}")]
        assert not mismatched, f"message and count disagree: {mismatched[:3]}"

    def test_progress_callback_may_read_the_tracker_without_deadlocking(self):
        results = []

        def reading_callback(current, total, message, percent_override=None):
            results.append(tracker.get_result()["completed"])  # takes the counts lock

        tracker = _recording_tracker("reentrant-job", 1, reading_callback)
        worker = threading.Thread(target=tracker.record_completion, args=(True, "CPU 1", "t0"), daemon=True)
        worker.start()
        worker.join(timeout=5)

        assert not worker.is_alive(), "the progress callback ran with the counts lock held"
        assert results == [1]


class TestDispatcherProgressLogSkipsRepeats:
    """The 5 s "Dispatcher progress" line is only worth a line when the count moved (4,270 of 7,292 were repeats)."""

    @pytest.fixture
    def dispatcher(self):
        pool = WorkerPool(cpu_workers=1, gpu_workers=0, selected_gpus=[])
        dispatcher = JobDispatcher(pool)
        yield dispatcher
        dispatcher.shutdown()

    @staticmethod
    def _progress_lines(caplog) -> list[str]:
        return [r.message for r in caplog.records if r.message.startswith("Dispatcher progress")]

    @staticmethod
    def _add_tracker(dispatcher, job_id: str, total: int = 4) -> JobTracker:
        tracker = _recording_tracker(job_id, total, None)
        dispatcher._trackers[job_id] = tracker
        return tracker

    def test_unchanged_count_is_logged_once(self, dispatcher, loguru_caplog):
        self._add_tracker(dispatcher, "aaaaaaaa-job")

        dispatcher._log_progress()
        dispatcher._log_progress()

        assert self._progress_lines(loguru_caplog) == ["Dispatcher progress: job aaaaaaaa 0/4 (0%)"]

    def test_changed_count_is_logged_again(self, dispatcher, loguru_caplog):
        tracker = self._add_tracker(dispatcher, "aaaaaaaa-job")

        dispatcher._log_progress()
        tracker.record_completion(True, "CPU 1", "t0")
        dispatcher._log_progress()
        dispatcher._log_progress()

        assert self._progress_lines(loguru_caplog) == [
            "Dispatcher progress: job aaaaaaaa 0/4 (0%)",
            "Dispatcher progress: job aaaaaaaa 1/4 (25%)",
        ]

    def test_changed_total_is_logged_again(self, dispatcher, loguru_caplog):
        tracker = self._add_tracker(dispatcher, "aaaaaaaa-job")

        dispatcher._log_progress()
        tracker.total_items = 8
        dispatcher._log_progress()

        assert self._progress_lines(loguru_caplog) == [
            "Dispatcher progress: job aaaaaaaa 0/4 (0%)",
            "Dispatcher progress: job aaaaaaaa 0/8 (0%)",
        ]

    def test_each_job_is_tracked_on_its_own(self, dispatcher, loguru_caplog):
        self._add_tracker(dispatcher, "aaaaaaaa-job")
        moving = self._add_tracker(dispatcher, "bbbbbbbb-job")

        dispatcher._log_progress()
        moving.record_completion(True, "CPU 1", "t0")
        dispatcher._log_progress()

        assert self._progress_lines(loguru_caplog) == [
            "Dispatcher progress: job aaaaaaaa 0/4 (0%)",
            "Dispatcher progress: job bbbbbbbb 0/4 (0%)",
            "Dispatcher progress: job bbbbbbbb 1/4 (25%)",
        ]

    def test_a_finished_job_leaves_nothing_behind_for_a_later_job_with_the_same_id(self, dispatcher, loguru_caplog):
        first = self._add_tracker(dispatcher, "aaaaaaaa-job")
        dispatcher._log_progress()
        first.cancel()
        first._done_at = time.time() - 61
        dispatcher._cleanup_done_trackers()
        assert "aaaaaaaa-job" not in dispatcher._trackers
        remembered = [
            name for name, value in vars(dispatcher).items() if isinstance(value, dict) and "aaaaaaaa-job" in value
        ]
        assert remembered == [], f"dispatcher still holds per-job state in {remembered}"

        self._add_tracker(dispatcher, "aaaaaaaa-job")
        dispatcher._log_progress()

        assert self._progress_lines(loguru_caplog) == [
            "Dispatcher progress: job aaaaaaaa 0/4 (0%)",
            "Dispatcher progress: job aaaaaaaa 0/4 (0%)",
        ]


def test_concurrent_first_submits_start_one_dispatch_loop():
    """Job threads submitting at once must not each start their own dispatch loop."""
    real_thread = threading.Thread
    pool = MagicMock()
    pool._snapshot_workers.return_value = []
    dispatcher = JobDispatcher(pool)
    started = []

    class _Thread:
        def __init__(self, *args, **kwargs):
            pass

        def is_alive(self):
            return bool(started)

        def start(self):
            time.sleep(0.02)
            started.append(1)

    with patch("media_preview_generator.jobs.dispatcher.threading.Thread", _Thread):
        callers = [real_thread(target=dispatcher._ensure_dispatch_running) for _ in range(8)]
        for c in callers:
            c.start()
        for c in callers:
            c.join()

    assert len(started) == 1


class TestDispatchLoopWakesOnEvents:
    """While a worker is busy the loop sleeps for ``BUSY_WAIT_S``; every event that needs a pass must wake it sooner."""

    @pytest.fixture
    def idle_loop(self):
        """A dispatcher whose one busy worker holds a file, with the loop asleep and a 30 s busy wait."""
        gate = threading.Event()

        def process(**kwargs):
            if kwargs.get("check_only"):
                from media_preview_generator.processing.multi_server import MultiServerResult, MultiServerStatus

                return MultiServerResult(
                    canonical_path=kwargs["canonical_path"], status=MultiServerStatus.NEEDS_GENERATION
                )
            if "busy" in kwargs["canonical_path"]:
                gate.wait(30)
            return _ms("generated", canonical_path=kwargs["canonical_path"])

        with (
            patch("media_preview_generator.jobs.dispatcher.BUSY_WAIT_S", 30.0),
            patch("media_preview_generator.processing.multi_server.process_canonical_path", side_effect=process),
        ):
            pool = WorkerPool(cpu_workers=2, gpu_workers=0, selected_gpus=[])
            dispatcher = JobDispatcher(pool)
            passes: list[float] = []
            handle_cancellations = dispatcher._handle_cancellations

            def count_pass():
                passes.append(time.monotonic())
                handle_cancellations()

            dispatcher._handle_cancellations = count_pass
            tracker = dispatcher.submit_items(
                job_id="busy-job",
                items=_pi_list_or_passthrough([("busy", "Busy", "movie")]),
                config=_make_config(cpu_threads=2),
                registry=MagicMock(),
            )
            deadline = time.monotonic() + 10
            while not pool.has_busy_workers() and time.monotonic() < deadline:
                time.sleep(0.01)
            assert pool.has_busy_workers()
            # Settled: no pass for 0.3 s means the loop is asleep in the 30 s wait.
            settle_deadline = time.monotonic() + 10
            while time.monotonic() < settle_deadline and (not passes or time.monotonic() - passes[-1] < 0.3):
                time.sleep(0.05)
            assert passes and time.monotonic() - passes[-1] >= 0.3, "the loop never went to sleep"
            yield dispatcher, tracker, passes
            gate.set()
            dispatcher.shutdown()

    @staticmethod
    def _loop_ran_since(passes: list[float], count: int) -> bool:
        deadline = time.monotonic() + 2
        while time.monotonic() < deadline:
            if len(passes) > count:
                return True
            time.sleep(0.01)
        return False

    def test_new_job_wakes_the_loop_when_submitted(self, idle_loop):
        dispatcher, _, passes = idle_loop
        before = len(passes)

        second = dispatcher.submit_items(
            job_id="second-job",
            items=_pi_list_or_passthrough([("quick", "Quick", "movie")]),
            config=_make_config(cpu_threads=2),
            registry=MagicMock(),
        )

        assert self._loop_ran_since(passes, before)
        assert second.wait(timeout=5), "a file submitted beside a busy worker must start without waiting out the sleep"

    def test_cancel_wakes_the_loop_when_called(self, idle_loop):
        dispatcher, tracker, passes = idle_loop
        before = len(passes)

        dispatcher.cancel_job("busy-job")

        assert self._loop_ran_since(passes, before)
        assert tracker.is_cancelled()

    def test_park_wakes_the_loop_when_requested(self, idle_loop):
        dispatcher, _, passes = idle_loop
        before = len(passes)

        assert dispatcher.request_park("busy-job")

        assert self._loop_ran_since(passes, before)

    def test_shutdown_wakes_the_loop_when_called(self, idle_loop):
        dispatcher, _, _ = idle_loop
        loop_thread = dispatcher._dispatch_thread

        stopper = threading.Thread(target=dispatcher.shutdown, daemon=True)
        stopper.start()
        loop_thread.join(timeout=2)

        assert not loop_thread.is_alive(), "shutdown must not wait out the busy sleep"
