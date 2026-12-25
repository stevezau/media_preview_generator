"""The dispatcher's running tallies reach the job record the Jobs page reads."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

from media_preview_generator.jobs.dispatcher import JobDispatcher
from media_preview_generator.jobs.job_tracker import JobTracker
from media_preview_generator.web.jobs import JobManager
from tests.conftest import _pi
from tests.helpers.pools import counted_pool


def test_the_slow_path_tally_reaches_the_job_record_while_the_job_runs(tmp_path):
    # The push is wrapped in a DEBUG-logged except: only a real JobManager shows a wrong name or argument order.
    manager = JobManager(str(tmp_path))
    job = manager.create_job(library_name="Movies")
    pool = counted_pool(gpu_workers=0, cpu_workers=1, selected_gpus=[])
    worker = pool.workers[0]
    dispatcher = JobDispatcher(pool)
    config = MagicMock(cpu_threads=1, gpu_threads=0, scan_workers=1, regenerate_thumbnails=False)
    tracker = JobTracker(job.id, [_pi("a")], config, MagicMock(), callbacks={"progress_callback": MagicMock()})
    worker.last_task_slow_path_interval = 6  # what a file that needed a full decode leaves on its worker

    with patch("media_preview_generator.web.jobs.get_job_manager", return_value=manager):
        dispatcher._merge_worker_outcome(worker, tracker)
        tracker.record_completion(True, worker.display_name, "a", canonical_path="/data/a.mkv")

    progress = manager.get_job(job.id).progress
    assert (progress.slow_path_files, progress.slow_path_interval) == (1, 6)
    manager.close()
