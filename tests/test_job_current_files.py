"""``progress.current_files``: one entry per file being worked on, kept across a reload."""

from __future__ import annotations

import threading
from concurrent.futures import ThreadPoolExecutor

from media_preview_generator.web.job_models import Job, JobProgress
from media_preview_generator.web.jobs import JobManager


def test_concurrent_duplicate_paths_remove_one_slot_at_a_time(tmp_path) -> None:
    manager = JobManager(config_dir=str(tmp_path))
    entry = manager.create_job(kind="loudness", library_name="Concurrent tracks")
    barrier = threading.Barrier(3)
    release = threading.Event()
    first_done = threading.Event()

    def slot(first: bool) -> None:
        manager.update_progress(entry.id, file_started="/media/same.mkv")
        barrier.wait(timeout=5)
        if not first:
            assert release.wait(5)
        manager.update_progress(entry.id, file_finished="/media/same.mkv")
        if first:
            first_done.set()

    try:
        with ThreadPoolExecutor(max_workers=2) as executor:
            tasks = [executor.submit(slot, first) for first in (True, False)]
            barrier.wait(timeout=5)
            assert first_done.wait(5)
            assert entry.progress.current_files == ["/media/same.mkv"]
            release.set()
            for task in tasks:
                task.result(timeout=5)
        assert entry.progress.current_files == []
    finally:
        release.set()
        manager.close()


def test_progress_deserializes_old_and_new_snapshots() -> None:
    assert Job(id="old", progress={"percent": 25}).progress.current_files == []
    snapshot = JobProgress(current_files=["/media/one.mkv", "/media/two.mkv"]).to_dict()
    restored = Job(id="new", progress=snapshot)
    assert restored.progress.current_files == ["/media/one.mkv", "/media/two.mkv"]
