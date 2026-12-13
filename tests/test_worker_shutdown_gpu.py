"""A stop kills FFmpeg; that is the app ending, not the GPU failing."""

from unittest.mock import MagicMock, patch

import pytest

from media_preview_generator.jobs.worker import Worker
from media_preview_generator.processing import CodecNotSupportedError
from media_preview_generator.processing.generator import _gpu_hand_off
from media_preview_generator.processing.types import ProcessableItem
from tests.conftest import _pi


@pytest.mark.parametrize("rc", [-15, 143])
def test_signal_kill_while_shutting_down_is_not_a_gpu_failure(rc):
    args = (rc, ["Conversion failed!"], ["Conversion failed!"])
    with patch("media_preview_generator.processing.generator.is_shutting_down", return_value=False):
        assert _gpu_hand_off(*args, stopped_part_way=False, hwaccel="cuda") is not None
    with patch("media_preview_generator.processing.generator.is_shutting_down", return_value=True):
        assert _gpu_hand_off(*args, stopped_part_way=False, hwaccel="cuda") is None


def _gpu_worker() -> Worker:
    return Worker(0, "GPU", "NVIDIA", "cuda:0", 0, "RTX")


def _assert_nothing_blamed(worker: Worker, calls: list, tracker: MagicMock) -> None:
    assert len(calls) == 1, "no CPU rerun while the app is stopping"
    tracker.record.assert_not_called()
    assert worker.fallback_active is False
    assert worker.last_task_handed_off is None


def _stop_messages() -> tuple[list[str], int]:
    from loguru import logger

    messages: list[str] = []
    return messages, logger.add(lambda m: messages.append(m.record["message"]), level="INFO")


def test_shutdown_does_not_blame_or_hand_off_the_gpu():
    calls = []

    def process(*args, **kwargs):
        calls.append(kwargs.get("gpu"))
        raise CodecNotSupportedError("FFmpeg was killed (signal 15)", kind="signal")

    worker = _gpu_worker()
    tracker = MagicMock()
    messages, sink = _stop_messages()
    with (
        patch("media_preview_generator.jobs.worker.is_shutting_down", return_value=True),
        patch("media_preview_generator.jobs.worker._notify_file_result"),
        patch("media_preview_generator.jobs.worker.get_gpu_fallback_tracker", return_value=tracker),
        patch("media_preview_generator.processing.multi_server.process_canonical_path", side_effect=process),
    ):
        worker.assign_task(_pi("k", title="Film"), MagicMock(cpu_threads=0), MagicMock())
        worker.current_thread.join(timeout=5)
    from loguru import logger

    logger.remove(sink)
    _assert_nothing_blamed(worker, calls, tracker)
    assert f"{worker.display_name}: /data/k.mkv wasn't finished because the app is stopping" in messages


def test_shutdown_does_not_blame_or_hand_off_the_gpu_for_other_kinds():
    calls = []

    def process(item, *, gpu=None, **kwargs):
        calls.append(gpu)
        raise CodecNotSupportedError("FFmpeg was killed (signal 15)", kind="signal")

    worker = _gpu_worker()
    tracker = MagicMock()
    messages, sink = _stop_messages()
    with (
        patch("media_preview_generator.jobs.worker.is_shutting_down", return_value=True),
        patch("media_preview_generator.jobs.worker._notify_file_result"),
        patch("media_preview_generator.jobs.worker.get_gpu_fallback_tracker", return_value=tracker),
    ):
        worker.assign_task(
            ProcessableItem(canonical_path="/m/t.mkv", server_id="s1", title="t"),
            MagicMock(cpu_threads=0),
            MagicMock(),
            job_id="j",
            process_fn=process,
            outcome_keys=("markers_published",),
        )
        worker.current_thread.join(timeout=5)
    from loguru import logger

    logger.remove(sink)
    _assert_nothing_blamed(worker, calls, tracker)
    assert any(m.endswith("wasn't finished because the app is stopping") for m in messages)
