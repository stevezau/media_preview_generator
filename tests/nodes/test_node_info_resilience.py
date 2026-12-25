"""The worker block when the node's probes are slow or fail: it answers in time and recovers by itself."""

from __future__ import annotations

import threading
import time

from media_preview_generator.nodes.server import info

_GOOD = {"path": "/usr/bin/ffmpeg", "version": "ffmpeg version 7.1"}


def _until(check, timeout: float = 10.0) -> None:
    deadline = time.monotonic() + timeout
    while time.monotonic() < deadline:
        if check():
            return
        time.sleep(0.01)
    raise AssertionError("timed out waiting")


def test_info_answers_while_the_first_gpu_detection_hangs(tmp_path, monkeypatch):
    monkeypatch.setattr(info, "FIRST_DETECTION_WAIT_S", 0.2)
    monkeypatch.setattr(info, "_ffmpeg", lambda: dict(_GOOD))
    release = threading.Event()
    calls = []

    def detect():
        calls.append(1)
        release.wait(30)
        return [("NVIDIA", "cuda:0", {"name": "GPU 0"})]

    worker = info.WorkerInfo(temp_root=str(tmp_path), recheck_s=3600, detect=detect)
    worker.start()
    answered: list[dict] = []
    try:
        reader = threading.Thread(target=lambda: answered.append(worker.block(busy=0)), daemon=True)
        reader.start()
        reader.join(5)

        assert answered, "/v1/info waited for the detection"
        assert answered[0]["gpus"] == []
        assert answered[0]["gpu_error"] == info.STILL_CHECKING_GPUS
        assert answered[0]["gpu_checked_at"] is None

        release.set()
        _until(lambda: worker.block(busy=0)["gpus"])

        assert worker.block(busy=0)["gpu_error"] is None
        assert len(calls) == 1
    finally:
        release.set()
        worker.stop()


def test_a_recheck_that_raises_does_not_end_the_background_checks(tmp_path, monkeypatch):
    monkeypatch.setattr(info, "_ffmpeg", lambda: dict(_GOOD))
    passes = []

    def rescan(quiet=False):
        passes.append(quiet)
        raise RuntimeError("probe crashed outside its handlers")

    worker = info.WorkerInfo(temp_root=str(tmp_path), recheck_s=3600, detect=list)
    monkeypatch.setattr(worker, "rescan", rescan)
    worker.start()
    try:
        _until(lambda: len(passes) == 1)
        worker.note_gpu_error()
        _until(lambda: len(passes) == 2)
    finally:
        worker.stop()


def test_a_vulkan_result_that_cant_be_read_leaves_the_checks_unknown(monkeypatch):
    # One check too many for the list: the zip below the probe raises.
    monkeypatch.setattr(info.vulkan_check, "get_vulkan_checks", lambda gpus, diag: [None, None])

    assert info._vulkan_checks([{"type": "INTEL"}]) == [None]


def test_an_ffmpeg_that_failed_once_is_asked_again_until_it_answers(tmp_path, monkeypatch):
    answers = [{"path": "/usr/bin/ffmpeg", "version": None}, dict(_GOOD)]
    calls = []

    def ffmpeg():
        calls.append(1)
        return answers[min(len(calls), len(answers)) - 1]

    monkeypatch.setattr(info, "_ffmpeg", ffmpeg)
    worker = info.WorkerInfo(temp_root=str(tmp_path), recheck_s=3600, detect=list, ffmpeg_retry_s=0.01)
    worker.start()
    try:
        _until(lambda: worker.block(busy=0).get("ffmpeg") == _GOOD)
        time.sleep(0.1)
    finally:
        worker.stop()

    assert len(calls) == 2, "a good answer is kept"


def test_ffmpeg_is_read_off_the_request_path(tmp_path, monkeypatch):
    release = threading.Event()

    def ffmpeg():
        release.wait(30)
        return dict(_GOOD)

    monkeypatch.setattr(info, "_ffmpeg", ffmpeg)
    worker = info.WorkerInfo(temp_root=str(tmp_path), recheck_s=3600, detect=list)
    worker.start()
    answered: list[dict] = []
    try:
        reader = threading.Thread(target=lambda: answered.append(worker.block(busy=0)), daemon=True)
        reader.start()
        reader.join(5)

        assert answered, "/v1/info waited for ffmpeg -version"
        assert "ffmpeg" not in answered[0]
    finally:
        release.set()
        worker.stop()
