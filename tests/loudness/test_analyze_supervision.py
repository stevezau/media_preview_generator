"""A stopped loudness ffmpeg takes its process group with it, and one that keeps its output is left to finish."""

from __future__ import annotations

import os
import time

import pytest

from media_preview_generator.audio_jobs import supervise
from media_preview_generator.loudness import analyze


def _cancel_once(monkeypatch, tmp_path, body: str) -> float:
    """Run a fake ffmpeg that writes ``child`` once it has started its child, cancel then, and time it."""
    script = tmp_path / "ffmpeg"
    script.write_text("#!/bin/sh\n" + body + "\n")
    script.chmod(0o755)
    monkeypatch.setattr(analyze, "_POLL_S", 0.05)
    started = time.monotonic()
    with pytest.raises(analyze.LoudnessCancelled):
        analyze.run(
            str(script), "/m/a.mkv", 1, duration_ms=None, nice_level=0, cancel_check=(tmp_path / "child").exists
        )
    return time.monotonic() - started


def _running(pid: int) -> bool:
    try:
        with open(f"/proc/{pid}/stat") as stat:
            return stat.read().rsplit(")", 1)[1].split()[0] != "Z"
    except FileNotFoundError:
        return False


def test_ffmpeg_doesnt_read_the_apps_terminal(tmp_path):
    """FFmpeg takes a ``q`` on stdin as a request to stop."""
    script = tmp_path / "ffmpeg"
    script.write_text(f"#!/bin/sh\nreadlink /proc/self/fd/0 > {tmp_path}/stdin\nexit 1\n")
    script.chmod(0o755)
    saved = os.dup(0)
    read_end, write_end = os.pipe()  # the test runner's own stdin may already be /dev/null
    try:
        os.dup2(read_end, 0)
        with pytest.raises(analyze.LoudnessError):
            analyze.run(str(script), "/m/a.mkv", 1, duration_ms=None, nice_level=0)
    finally:
        os.dup2(saved, 0)
        for fd in (saved, read_end, write_end):
            os.close(fd)

    assert (tmp_path / "stdin").read_text().strip() == "/dev/null"


def test_a_cancel_kills_ffmpegs_whole_process_group(monkeypatch, tmp_path):
    body = f"sleep 30 >/dev/null 2>&1 &\necho $! > {tmp_path}/pid\nmv {tmp_path}/pid {tmp_path}/child\nexec sleep 30"

    _cancel_once(monkeypatch, tmp_path, body)

    pid = int((tmp_path / "child").read_text())
    deadline = time.monotonic() + 3
    while _running(pid) and time.monotonic() < deadline:
        time.sleep(0.02)
    assert not _running(pid), f"process {pid} of the group outlived the cancel"


def test_output_held_outside_the_group_is_left_to_finish_without_holding_the_caller(monkeypatch, tmp_path):
    monkeypatch.setattr(analyze, "KILL_WAIT_S", 0.3)
    # A session of its own, out of the group kill's reach, holding both pipes as a stalled mount would.
    body = f"setsid sleep 30 &\necho $! > {tmp_path}/pid\nmv {tmp_path}/pid {tmp_path}/child\nexec sleep 30"
    before = supervise.stuck_processes(analyze.REAPER)
    collected: list = []
    monkeypatch.setattr(supervise, "kill_and_collect", lambda proc, **kwargs: collected.append(proc))
    try:
        assert _cancel_once(monkeypatch, tmp_path, body) < 3.0
        # communicate() would read the pipes the readers still own, so ffmpeg is only waited for.
        assert collected == []
        deadline = time.monotonic() + 3
        while supervise.stuck_processes(analyze.REAPER) > before and time.monotonic() < deadline:
            time.sleep(0.02)
        assert supervise.stuck_processes(analyze.REAPER) == before
    finally:
        if (tmp_path / "child").exists():
            os.kill(int((tmp_path / "child").read_text()), 9)
