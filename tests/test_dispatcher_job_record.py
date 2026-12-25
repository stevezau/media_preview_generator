"""What the dispatcher writes about a job: the running tallies on its record, and the checkpoint of a parked job."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from media_preview_generator.jobs.dispatcher import JobDispatcher
from media_preview_generator.jobs.job_tracker import JobTracker
from media_preview_generator.nodes.executor import (
    REQUEUE_NODE_NOT_STARTED,
    REQUEUE_NODE_UNAVAILABLE,
    REQUEUE_NOT_VISIBLE,
    NodeRequeue,
)
from media_preview_generator.processing.ffmpeg_exits import CodecNotSupportedError
from media_preview_generator.web.jobs import JobManager
from tests.conftest import _pi
from tests.helpers.pools import counted_pool

# Every field of a parked job's saved state, as a job with each of them set saves it. Older and newer builds read these.
_SAVED = {
    "successful": 2,
    "failed": 1,
    "failed_paths": ["/m/gone.mkv"],
    "node_failures": {"/m/gone.mkv": "node NAS unavailable"},
    "node_drops": {"/m/a.mkv": ["NAS"]},
    "node_start_failures": {"/m/b.mkv": 4},
    "dropped_on": {"/m/a.mkv": "n1", "/m/b.mkv": "n2"},
    "excluded_nodes": {"/m/b.mkv": {"n3": "Attic"}},
    "outcome_counts": {"generated": 2, "failed": 1},
    "publishers_aggregate": {"plex-1": {"server_id": "plex-1"}},
    "cpu_fallback_files": 1,
    "slow_path_files": 1,
    "slow_path_interval": 6,
    "total_items": 5,
}


def _config():
    return MagicMock(cpu_threads=1, gpu_threads=0, scan_workers=1, regenerate_thumbnails=False)


def test_the_slow_path_tally_reaches_the_job_record_while_the_job_runs(tmp_path):
    # The push is wrapped in a DEBUG-logged except: only a real JobManager shows a wrong name or argument order.
    manager = JobManager(str(tmp_path))
    job = manager.create_job(library_name="Movies")
    pool = counted_pool(gpu_workers=0, cpu_workers=1, selected_gpus=[])
    worker = pool.workers[0]
    dispatcher = JobDispatcher(pool)
    tracker = JobTracker(job.id, [_pi("a")], _config(), MagicMock(), callbacks={"progress_callback": MagicMock()})
    worker.last_task_slow_path_interval = 6  # what a file that needed a full decode leaves on its worker

    with patch("media_preview_generator.web.jobs.get_job_manager", return_value=manager):
        dispatcher._merge_worker_outcome(worker, tracker)
        tracker.record_completion(True, worker.display_name, "a", canonical_path="/data/a.mkv")

    progress = manager.get_job(job.id).progress
    assert (progress.slow_path_files, progress.slow_path_interval) == (1, 6)
    manager.close()


def _node_only_pool():
    """A pool where no worker off the failing nodes runs the kind (a start counts), and no file is out of workers."""
    pool = MagicMock()
    pool._snapshot_workers.return_value = []
    pool.runs_kind_outside.return_value = False
    pool.can_run_outside.return_value = True
    return pool


def _parked_state(dispatcher, tracker):
    dispatcher._trackers[tracker.job_id] = tracker
    assert dispatcher.request_park(tracker.job_id)
    return dispatcher.park_snapshot(tracker.job_id)["state"]


def test_a_resumed_job_parks_again_with_the_same_saved_state():
    dispatcher = JobDispatcher(_node_only_pool())
    tracker = JobTracker("job", [_pi("a"), _pi("b")], _config(), MagicMock(), carried_state=_SAVED)

    state = _parked_state(dispatcher, tracker)

    counts = state.pop("outcome_counts")
    assert {key: count for key, count in counts.items() if count} == _SAVED["outcome_counts"]
    assert state == {key: value for key, value in _SAVED.items() if key != "outcome_counts"}


@pytest.fixture
def parked_after_node_trouble():
    """A job whose files were each given back a different way, and one of them then failed for good."""
    dispatcher = JobDispatcher(_node_only_pool())
    paths = ("/m/drop.mkv", "/m/start.mkv", "/m/hidden.mkv", "/m/gpu.mkv", "/m/done.mkv")
    items = [_pi(path, canonical_path=path) for path in paths]
    drop, start, hidden, gpu, done = items
    tracker = JobTracker("job", items, _config(), MagicMock())
    tracker.check_queue.clear()
    tracker.active_processing = len(items)
    worker = MagicMock(media_title="", group_resource="gpu:x", gpu_label="GPU X")
    worker.last_task_handed_off = CodecNotSupportedError("no hevc")
    for item, reason in (
        (drop, REQUEUE_NODE_UNAVAILABLE),
        (start, REQUEUE_NODE_NOT_STARTED),
        (hidden, REQUEUE_NOT_VISIBLE),
        (done, REQUEUE_NODE_UNAVAILABLE),
    ):
        dispatcher._requeue_or_fail(worker, tracker, item, NodeRequeue(reason, "n1", "NAS", "why"))
    dispatcher._requeue_for_another_gpu(worker, tracker, gpu)
    tracker.item_queue.remove(done)
    with patch("media_preview_generator.jobs.file_results.notify_file_result"):
        dispatcher._record_failed_item(tracker, done, "", "gave up")
    return _parked_state(dispatcher, tracker)


def test_the_checkpoint_keeps_each_unfinished_files_node_history_and_only_that(parked_after_node_trouble):
    state = parked_after_node_trouble

    assert state["node_drops"] == {"/m/drop.mkv": ["NAS"]}
    assert state["node_start_failures"] == {"/m/start.mkv": 1}
    assert state["dropped_on"] == {"/m/drop.mkv": "n1", "/m/start.mkv": "n1"}
    assert state["excluded_nodes"] == {"/m/hidden.mkv": {"n1": "NAS"}}


def test_the_checkpoint_has_no_field_for_waits_or_refused_gpus(parked_after_node_trouble):
    assert set(parked_after_node_trouble) == set(_SAVED)
