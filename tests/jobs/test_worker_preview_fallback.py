"""A preview file whose CPU retry never finishes is counted failed once, with the reason on its row."""

from __future__ import annotations

import threading
from unittest.mock import MagicMock, patch

import pytest

from media_preview_generator.jobs.worker import (
    Worker,
    is_job_thread_for,
    logging_for_job,
    register_job_thread,
    unregister_job_thread,
)
from media_preview_generator.processing.ffmpeg_exits import CancellationError, CodecNotSupportedError
from media_preview_generator.processing.types import ProcessableItem


def _config():
    config = MagicMock()
    config.regenerate_thumbnails = False
    config.server_id_filter = None
    config.library_ids_by_server = None
    config.webhook_source = None
    config.webhook_deleted_paths = None
    return config


@pytest.mark.parametrize(
    ("cancel_requested", "effects", "devices", "reason"),
    [
        (True, [CodecNotSupportedError("hevc")], ["cuda:0"], "cancelled before CPU fallback"),
        (
            False,
            [CodecNotSupportedError("hevc"), CancellationError("stop")],
            ["cuda:0", None],
            "cancelled during CPU fallback",
        ),
        (
            False,
            [CodecNotSupportedError("hevc"), RuntimeError("disk gone")],
            ["cuda:0", None],
            "CPU fallback failed: disk gone",
        ),
    ],
    ids=["cancelled-before-retry", "retry-cancelled", "retry-raises"],
)
def test_preview_cpu_retry_that_never_finishes_counts_once_as_failed(
    cancel_requested, effects, devices, reason, loguru_caplog
):
    worker = Worker(1, "GPU", gpu="NVIDIA", gpu_device="cuda:0", gpu_index=0)
    ran: list[str | None] = []
    remaining = list(effects)

    def process(**kwargs):
        ran.append(kwargs["gpu_device_path"])
        raise remaining.pop(0)

    with (
        patch("media_preview_generator.processing.multi_server.process_canonical_path", side_effect=process),
        patch("media_preview_generator.jobs.worker.notify_file_result") as rows,
    ):
        worker.assign_task(
            ProcessableItem(canonical_path="/m/a.mkv", server_id="s1"),
            _config(),
            MagicMock(),
            job_id="j1",
            cancel_check=lambda: cancel_requested,
        )
        worker.current_thread.join(timeout=10)

    assert ran == devices
    retries = [r.getMessage() for r in loguru_caplog.records if "is retrying on CPU" in r.getMessage()]
    # Only a preview's retry line goes on to say what to check.
    assert ["The file still gets a preview" in line for line in retries] == [True] * (len(devices) - 1)
    assert (worker.completed, worker.failed) == (0, 1)
    assert worker.last_task_outcome_delta()["failed"] == 1
    assert sum(worker.last_task_outcome_delta().values()) == 1
    (row,) = rows.call_args_list
    assert (row.args[0], row.args[1].value, row.args[2]) == ("/m/a.mkv", "failed", reason)


@pytest.mark.parametrize("before", [None, "other-job"], ids=["unregistered-thread", "registered-thread"])
def test_logging_for_job_puts_the_thread_back_as_it_was(before):
    ident = threading.get_ident()
    if before:
        register_job_thread(before)
    try:
        with logging_for_job("j1"):
            assert is_job_thread_for(ident, "j1")
        assert not is_job_thread_for(ident, "j1")
        assert is_job_thread_for(ident, "other-job") is bool(before)
    finally:
        unregister_job_thread()
