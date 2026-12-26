"""The FFmpeg decode test behind every GPU row: what the log says when a GPU fails it."""

from __future__ import annotations

import os
import subprocess

import pytest
from loguru import logger

from media_preview_generator.gpu import detect
from media_preview_generator.subprocesses import bounded_process


@pytest.fixture
def records():
    """Every log record of the test, with its exception."""
    seen = []
    sink = logger.add(lambda message: seen.append(message.record), level="DEBUG")
    yield seen
    logger.remove(sink)


class TestATracebackIsLogged:
    def test_when_the_decode_test_hits_an_unexpected_error(self, monkeypatch, records):
        def missing_ffmpeg(cmd, **_):
            raise FileNotFoundError(cmd[0])

        monkeypatch.setattr(bounded_process, "run_bounded", missing_ffmpeg)

        assert detect._test_hwaccel_functionality("videotoolbox") is False

        (warning,) = [r for r in records if r["level"].name == "WARNING"]
        assert warning["exception"].type is FileNotFoundError
        # loguru prints the traceback after the message.
        assert "The app log has the traceback." in warning["message"]

    def test_when_a_denied_device_cant_be_inspected(self, monkeypatch, records):
        node = "/dev/dri/renderD128"
        real_stat = os.stat

        def stale_handle(path, **kwargs):
            if path == node:
                raise OSError("stale file handle")
            return real_stat(path, **kwargs)

        monkeypatch.setattr(detect, "_check_device_access", lambda _path: (False, "permission_denied"))
        monkeypatch.setattr(os, "stat", stale_handle)

        error, detail = detect._build_gpu_error_detail("VAAPI", node)

        assert error == f"VAAPI device {node} permission denied"
        assert "--device /dev/dri:/dev/dri" in detail
        (record,) = [r for r in records if "could not inspect" in r["message"]]
        assert record["exception"].type is OSError


def test_a_hang_names_the_card_that_was_tested(monkeypatch, records):
    def hang(cmd, timeout, **_):
        raise subprocess.TimeoutExpired(cmd, timeout)

    monkeypatch.setattr(bounded_process, "run_bounded", hang)

    assert detect._test_hwaccel_functionality("cuda", cuda_device_index="1") is False

    assert any("timed out after 20s on cuda:1." in r["message"] for r in records)


@pytest.mark.parametrize(
    ("hwaccel", "kwargs", "device"),
    [("cuda", {"cuda_device_index": "1"}, "cuda:1"), ("vaapi", {}, "the default device")],
)
def test_a_failed_test_logs_ffmpegs_own_last_lines_as_warnings(monkeypatch, records, hwaccel, kwargs, device):
    stderr = "".join(f"line {i}\n" for i in range(20)).encode() + b"Cannot load libnvcuvid.so.1\n"
    monkeypatch.setattr(bounded_process, "run_bounded", lambda *a, **k: subprocess.CompletedProcess([], 1, b"", stderr))

    assert detect._test_hwaccel_functionality(hwaccel, **kwargs) is False

    warnings = [r["message"] for r in records if r["level"].name == "WARNING"]
    assert f"test failed on {device} (exit code 1)" in warnings[0]
    assert warnings[-1].strip() == "Cannot load libnvcuvid.so.1"
    assert not any(line.strip() == "line 5" for line in warnings)
