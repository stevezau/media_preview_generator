"""A stopped loudness ffmpeg takes its process group with it, and one that keeps its output is left to finish."""

from __future__ import annotations

import os
import time

import pytest

from media_preview_generator.loudness import analyze
from media_preview_generator.subprocesses import supervise
from tests.helpers.waiting import wait_for
from tests.loudness.fake_ffmpeg import fake_ffmpeg


def _cancel_once(monkeypatch, tmp_path, body: str) -> float:
    """Run a fake ffmpeg that writes ``child`` once it has started its child, cancel then, and time it."""
    ffmpeg = fake_ffmpeg(tmp_path, body)
    monkeypatch.setattr(analyze, "_POLL_S", 0.05)
    started = time.monotonic()
    with pytest.raises(analyze.LoudnessCancelled):
        analyze.run(ffmpeg, "/m/a.mkv", 1, duration_ms=None, nice_level=0, cancel_check=(tmp_path / "child").exists)
    return time.monotonic() - started


def _running(pid: int) -> bool:
    try:
        with open(f"/proc/{pid}/stat") as stat:
            return stat.read().rsplit(")", 1)[1].split()[0] != "Z"
    except FileNotFoundError:
        return False


def test_ffmpeg_doesnt_read_the_apps_terminal(tmp_path):
    """FFmpeg takes a ``q`` on stdin as a request to stop."""
    ffmpeg = fake_ffmpeg(tmp_path, f"readlink /proc/self/fd/0 > {tmp_path}/stdin\nexit 1")
    saved = os.dup(0)
    read_end, write_end = os.pipe()  # the test runner's own stdin may already be /dev/null
    try:
        os.dup2(read_end, 0)
        with pytest.raises(analyze.LoudnessError):
            analyze.run(ffmpeg, "/m/a.mkv", 1, duration_ms=None, nice_level=0)
    finally:
        os.dup2(saved, 0)
        for fd in (saved, read_end, write_end):
            os.close(fd)

    assert (tmp_path / "stdin").read_text().strip() == "/dev/null"


def test_a_cancel_kills_ffmpegs_whole_process_group(monkeypatch, tmp_path):
    body = f"sleep 30 >/dev/null 2>&1 &\necho $! > {tmp_path}/pid\nmv {tmp_path}/pid {tmp_path}/child\nexec sleep 30"

    _cancel_once(monkeypatch, tmp_path, body)

    pid = int((tmp_path / "child").read_text())
    wait_for(lambda: not _running(pid), what=f"process {pid} of the group to end after the cancel")


def test_output_held_outside_the_group_is_left_to_finish_without_holding_the_caller(monkeypatch, tmp_path):
    monkeypatch.setattr(analyze, "KILL_WAIT_S", 0.3)
    # A session of its own, out of the group kill's reach, holding both pipes as a stalled mount would.
    # The holder itself says it is ready, so the kill can't come before it has left the group.
    holder = f"echo $$ > {tmp_path}/pid; mv {tmp_path}/pid {tmp_path}/child; exec sleep 30"
    body = f"setsid sh -c '{holder}' &\nexec sleep 30"
    before = supervise.stuck_processes(analyze.REAPER)
    collected: list = []
    monkeypatch.setattr(supervise, "kill_and_collect", lambda proc, **kwargs: collected.append(proc))
    try:
        assert _cancel_once(monkeypatch, tmp_path, body) < 3.0
        # communicate() would read the pipes the readers still own, so ffmpeg is only waited for.
        assert collected == []
        wait_for(lambda: supervise.stuck_processes(analyze.REAPER) <= before, what="the stuck ffmpeg to be reaped")
        assert supervise.stuck_processes(analyze.REAPER) == before
    finally:
        if (tmp_path / "child").exists():
            os.kill(int((tmp_path / "child").read_text()), 9)
