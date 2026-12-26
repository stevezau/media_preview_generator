"""How a stopped voice activity helper is collected."""

from __future__ import annotations

import sys
import threading
import time

import pytest

from media_preview_generator.subprocesses import supervise
from media_preview_generator.voice import analyze


def _helper(monkeypatch, body: str) -> None:
    monkeypatch.setattr(analyze, "_helper_command", lambda *a: [sys.executable, "-c", "import sys, time\n" + body])
    monkeypatch.setattr(analyze, "_POLL_S", 0.05)


def test_the_stderr_reader_is_done_before_a_cancelled_helper_is_collected(monkeypatch):
    # Two threads reading one pipe: the reader dies with a ValueError when communicate() closes it under it.
    _helper(monkeypatch, "for i in range(20):\n    print('progress', i, file=sys.stderr, flush=True)\ntime.sleep(60)")
    seen: list[float] = []
    reading_at_collection: list[bool] = []
    collect = supervise.kill_and_collect

    def slow_progress(seconds: float) -> None:
        seen.append(seconds)
        time.sleep(0.05)

    def spy(proc, **kwargs):
        reading_at_collection.append(any(t.name == "voice-stderr" for t in threading.enumerate()))
        return collect(proc, **kwargs)

    monkeypatch.setattr(supervise, "kill_and_collect", spy)

    with pytest.raises(analyze.VoiceCancelled):
        analyze.run(
            "ffmpeg", "/m/x.mkv", 1, 3, nice_level=0, cancel_check=lambda: bool(seen), on_progress=slow_progress
        )

    assert reading_at_collection == [False]


def test_a_helper_whose_reader_cant_start_is_killed(monkeypatch):
    _helper(monkeypatch, "time.sleep(60)")
    started: list = []
    popen = supervise.subprocess.Popen

    def spy(*args, **kwargs):
        started.append(popen(*args, **kwargs))
        return started[-1]

    real_start = threading.Thread.start

    def start(thread):
        if thread.name == "voice-stderr":
            raise RuntimeError("can't start new thread")
        real_start(thread)

    monkeypatch.setattr(supervise.subprocess, "Popen", spy)
    monkeypatch.setattr(threading.Thread, "start", start)

    with pytest.raises(RuntimeError, match="new thread"):
        analyze.run("ffmpeg", "/m/x.mkv", 1, 3, nice_level=0)

    assert started[0].returncode is not None
