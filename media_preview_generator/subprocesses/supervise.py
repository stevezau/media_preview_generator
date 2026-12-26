"""Run one long process (an ffmpeg, or the voice activity helper) under the job's pause, cancel and time limit.

The Plex database node imports this through loudness analysis, so it must import no feature package.
"""

from __future__ import annotations

import os
import signal
import subprocess
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass
from typing import IO

from loguru import logger

from ..media.ffprobe import refuse_if_stalled
from ..utils import dies_with_caller, niced
from .bounded_process import kill_and_collect, reap_in_background, stuck_processes
from .freeze import Freeze

MIN_TIMEOUT_S = 600.0
MAX_TIMEOUT_S = 4 * 3600.0
POLL_S = 0.5
KILL_WAIT_S = 5.0


@dataclass(frozen=True)
class Analysis:
    """What names one feature's analysis process in its messages and errors."""

    label: str  # "Loudness analysis"
    process: str  # names the process before the file name, in the warning about one that won't die
    plural: str  # "ffmpegs"
    start_failure: str  # says it couldn't be started, before the file name
    reaper: str
    failed: type[Exception]
    cancelled: type[Exception]
    timed_out: type[Exception]
    # A ``timed_out`` that is also an ``ffprobe.StalledMountError``: the file wasn't looked at.
    stalled: type[Exception]


def timeout_for(duration_ms: int | None) -> float:
    """Three times the file's length, kept between ``MIN_TIMEOUT_S`` and ``MAX_TIMEOUT_S``."""
    return min(MAX_TIMEOUT_S, max(MIN_TIMEOUT_S, 3 * (duration_ms or 0) / 1000))


def run(
    args: list[str],
    *,
    analysis: Analysis,
    name: str,
    stdout: int | IO[bytes],
    readers: Callable[[subprocess.Popen], list[threading.Thread]],
    timeout_s: float,
    cancel_check: Callable[[], bool] | None,
    pause_check: Callable[[], bool] | Freeze | None,
    nice_level: int,
    poll_s: float,
    kill_wait_s: float,
    kill_group_on_failure: bool = False,
) -> tuple[int, bool]:
    """Start ``args`` in its own process group and wait for it.

    Args:
        args: The command line.
        analysis: The feature's names and error classes.
        name: The file, for messages.
        stdout: Where stdout goes (``subprocess.PIPE`` or a file); stderr is always a pipe.
        readers: Builds the unstarted threads that read the process's pipes.
        timeout_s: Unpaused seconds allowed before the process is killed.
        cancel_check: Returns True when the job was cancelled.
        pause_check: Holds the process where it is while paused; no new one starts during a pause.
        nice_level: The ``nice`` increment the process runs at (0 for none).
        poll_s: Seconds between looks at the pause, the cancel and the time limit.
        kill_wait_s: Seconds allowed for the readers to finish, and for a killed process to exit.
        kill_group_on_failure: Kill what is left of the group after a non-zero exit, for a process with children of
            its own.

    Returns:
        The exit code, and whether every reader reached the end of its pipe. When one didn't, the pipes are left open.

    Raises:
        Exception: ``analysis.cancelled`` when the job was cancelled, ``analysis.timed_out`` past ``timeout_s``,
            ``analysis.stalled`` when earlier processes are still stuck, ``analysis.failed`` when it couldn't start.
    """
    freeze = Freeze.of(pause_check)

    def stop_if_cancelled() -> None:
        if cancel_check and cancel_check():
            raise analysis.cancelled(f"{analysis.label} of {name} cancelled")

    stop_if_cancelled()
    freeze.hold(cancel_check=cancel_check, name=name)
    stop_if_cancelled()
    refuse_if_stalled(stuck_processes(analysis.reaper), f"Not analysing {name}", analysis.plural, analysis.stalled)
    run_args = niced(args, nice_level)
    threads: list[threading.Thread] = []

    def keep_readers(proc: subprocess.Popen) -> list[threading.Thread]:
        threads.extend(readers(proc))
        return threads

    proc = watch(
        run_args,
        stdout=stdout,
        readers=keep_readers,
        wait=lambda proc, seconds: proc.wait(timeout=seconds),
        start_error=lambda exc: analysis.failed(
            f"{analysis.start_failure} {name}: {exc.strerror or type(exc).__name__}"
        ),
        cancelled=lambda: analysis.cancelled(f"{analysis.label} of {name} cancelled"),
        timed_out=lambda: analysis.timed_out(f"{analysis.label} of {name} timed out after {timeout_s:.0f} s"),
        what=f"{analysis.process} {name}",
        reaper_name=analysis.reaper,
        name=name,
        freeze=freeze,
        deadline=freeze.clock() + timeout_s,
        cancel_check=cancel_check,
        poll_s=poll_s,
        kill_wait_s=kill_wait_s,
    )
    if kill_group_on_failure and proc.returncode != 0:
        _kill_group(proc)
    drained = _join(threads, kill_wait_s)
    if drained:
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                stream.close()
    stop_if_cancelled()
    return proc.returncode, drained


def watch(
    args: list[str],
    *,
    stdout: int | IO[bytes],
    readers: Callable[[subprocess.Popen], list[threading.Thread]],
    wait: Callable[[subprocess.Popen, float], object],
    start_error: Callable[[OSError], Exception],
    cancelled: Callable[[], Exception],
    timed_out: Callable[[], Exception],
    what: str,
    reaper_name: str,
    name: str,
    freeze: Freeze,
    deadline: float,
    cancel_check: Callable[[], bool] | None,
    poll_s: float,
    kill_wait_s: float,
    pass_fds: tuple[int, ...] = (),
) -> subprocess.Popen:
    """Start ``args`` in its own process group and wait for it, killing it when the wait ends any other way.

    The caller has already done its checks for before a start (pause, cancel, stalled mount).

    Args:
        args: The command line.
        stdout: Where stdout goes; stderr is always a pipe.
        readers: Called once the process runs; builds the unstarted threads that read its pipes (none when ``wait``
            reads them), which the kill joins.
        wait: Waits for the process at most the seconds given; raises ``subprocess.TimeoutExpired`` while it runs.
        start_error: Makes the error for a process that couldn't be started.
        cancelled: Makes the error for a cancelled job.
        timed_out: Makes the error for a process still running past ``deadline``.
        what: What the process was doing, for the warning about one that won't die.
        reaper_name: The reaper thread's name, which its stuck processes are counted under.
        name: The file, for the pause's log lines.
        freeze: Holds the process where it is while paused.
        deadline: When, on ``freeze``'s clock, the process is killed.
        cancel_check: Returns True when the job was cancelled.
        poll_s: Seconds between looks at the pause, the cancel and the time limit.
        kill_wait_s: Seconds allowed for the readers to finish, and for a killed process to exit.
        pass_fds: Descriptors the process inherits besides its standard ones.

    Returns:
        The process, once ``wait`` returned.
    """
    # Its own session, so a pause or a kill reaches the whole group and never the app's. It dies with this process.
    run_args, preexec = dies_with_caller(args)
    try:
        proc = subprocess.Popen(
            run_args,
            stdin=subprocess.DEVNULL,  # FFmpeg reads keys from it, and a stray "q" ends the run early
            stdout=stdout,
            stderr=subprocess.PIPE,
            start_new_session=True,
            pass_fds=pass_fds,
            preexec_fn=preexec,
        )
    except OSError as exc:
        raise start_error(exc) from exc
    threads: list[threading.Thread] = []
    try:
        threads = readers(proc)
        for thread in threads:
            thread.start()
        while True:
            try:
                wait(proc, poll_s)
                return proc
            except subprocess.TimeoutExpired:
                freeze.hold(proc, cancel_check=cancel_check, name=name)
                if cancel_check and cancel_check():
                    raise cancelled() from None
                if freeze.clock() > deadline:
                    raise timed_out() from None
    except BaseException:
        _kill_group(proc)
        if threads:
            proc.kill()  # with no process group to kill (Windows), the readers would otherwise not end
        if _join(threads, kill_wait_s):
            kill_and_collect(proc, what=what, reaper_name=reaper_name, wait_s=kill_wait_s)
        else:
            # A reader still owns its pipe, so communicate() would read the same pipe from two threads.
            reap_in_background(proc, what=what, reaper_name=reaper_name, collect=proc.wait)
        raise


def _kill_group(proc: subprocess.Popen) -> None:
    """Kill the process's whole session, so its children die with it."""
    try:
        os.killpg(proc.pid, signal.SIGKILL)
    except (OSError, AttributeError) as exc:
        logger.debug("Couldn't kill the analysis process group: {}", exc)


def _join(threads: list[threading.Thread], wait_s: float) -> bool:
    """Join the started readers within one shared ``wait_s``; True when none is still running."""
    stop = time.monotonic() + wait_s
    for thread in threads:
        if thread.is_alive():
            thread.join(timeout=max(0.0, stop - time.monotonic()))
    return not any(thread.is_alive() for thread in threads)
