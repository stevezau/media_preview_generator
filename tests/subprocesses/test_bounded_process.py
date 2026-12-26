"""``run_bounded``: every GPU and ffprobe question gets an answer or an error within its time limit."""

from __future__ import annotations

import os
import subprocess
import sys
import threading

import pytest

from media_preview_generator.subprocesses import bounded_process
from media_preview_generator.subprocesses.bounded_process import run_bounded


class UnkillableProcess:
    """Stuck in a read it can't be killed out of: it holds its pipes until ``release`` is set."""

    def __init__(self) -> None:
        self.killed = False
        self.returncode = None
        self.release = threading.Event()

    def kill(self) -> None:
        self.killed = True

    def communicate(self, timeout: float | None = None) -> tuple[str, str]:
        if not self.release.wait(timeout):
            raise subprocess.TimeoutExpired("stuck", timeout)
        return "", ""


def test_one_that_cant_die_is_left_to_a_reaper_and_counted_until_collected(monkeypatch):
    stuck = UnkillableProcess()
    monkeypatch.setattr(bounded_process, "KILL_WAIT_S", 0.01)
    monkeypatch.setattr(bounded_process.subprocess, "Popen", lambda *args, **kwargs: stuck)

    with pytest.raises(subprocess.TimeoutExpired):
        run_bounded(["nvidia-smi"], timeout=0.01, reaper_name="test-reaper")

    assert stuck.killed
    assert bounded_process.stuck_processes("test-reaper") == 1
    reapers = [thread for thread in threading.enumerate() if thread.name == "test-reaper"]
    stuck.release.set()
    for thread in reapers:
        thread.join(timeout=5)
    assert bounded_process.stuck_processes("test-reaper") == 0


@pytest.fixture
def a_pipe_on_stdin():
    """The test runner's own stdin may already be /dev/null, which would hide an inherited one."""
    saved = os.dup(0)
    read_end, write_end = os.pipe()
    os.dup2(read_end, 0)
    yield
    os.dup2(saved, 0)
    for fd in (saved, read_end, write_end):
        os.close(fd)


def test_the_program_reads_nothing_from_the_apps_terminal(a_pipe_on_stdin):
    """FFmpeg takes a ``q`` on stdin as a request to stop."""
    script = "import os; print(os.readlink('/proc/self/fd/0'))"

    result = run_bounded([sys.executable, "-c", script], timeout=30, text=True)

    assert result.stdout.strip() == "/dev/null"


def test_output_and_a_non_zero_exit_are_returned_not_raised():
    script = "import sys; print('out'); print('err', file=sys.stderr); sys.exit(3)"

    result = run_bounded([sys.executable, "-c", script], timeout=30, text=True)

    assert (result.returncode, result.stdout, result.stderr) == (3, "out\n", "err\n")


def test_a_program_that_isnt_there_raises_os_error(tmp_path):
    with pytest.raises(FileNotFoundError):
        run_bounded([str(tmp_path / "missing")], timeout=30)
