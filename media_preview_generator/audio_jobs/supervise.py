"""Run one audio analysis process (ffmpeg, or the voice activity helper) under the job's pause, cancel and time limit.

The Plex database node imports this through loudness analysis, so it must not import ``kind`` or ``runner``.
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

from ..bounded_process import count_stuck, kill_and_collect, stuck_processes
from ..markers.freeze import Freeze
from ..utils import dies_with_caller, niced

MIN_TIMEOUT_S = 600.0
MAX_TIMEOUT_S = 4 * 3600.0
POLL_S = 0.5
KILL_WAIT_S = 5.0
# Killed processes still stuck reading (a stalled mount) before no new one is started, as for ffprobe.
MAX_STUCK = 2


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
        Exception: ``analysis.cancelled`` when the job was cancelled, ``analysis.timed_out`` past ``timeout_s`` or
            when ``MAX_STUCK`` earlier processes are still stuck, ``analysis.failed`` when it couldn't start.
    """
    freeze = Freeze.of(pause_check)

    def stop_if_cancelled() -> None:
        if cancel_check and cancel_check():
            raise analysis.cancelled(f"{analysis.label} of {name} cancelled")

    stop_if_cancelled()
    freeze.hold(cancel_check=cancel_check, name=name)
    stop_if_cancelled()
    stuck = stuck_processes(analysis.reaper)
    if stuck >= MAX_STUCK:
        # A timeout, so it isn't recorded against the file, and a node relays it as the same error.
        raise analysis.timed_out(
            f"Not analyzing {name}: {stuck} earlier {analysis.plural} are still stuck reading their files"
        )
    # Its own session, so a pause or a kill reaches the whole group and never the app's. It dies with this process.
    run_args, preexec = dies_with_caller(niced(args, nice_level))
    try:
        proc = subprocess.Popen(
            run_args,
            stdin=subprocess.DEVNULL,  # FFmpeg reads keys from it, and a stray "q" ends the run early
            stdout=stdout,
            stderr=subprocess.PIPE,
            start_new_session=True,
            preexec_fn=preexec,
        )
    except OSError as exc:
        raise analysis.failed(f"{analysis.start_failure} {name}: {exc.strerror or type(exc).__name__}") from exc
    threads: list[threading.Thread] = []
    deadline = freeze.clock() + timeout_s
    try:
        threads = readers(proc)
        for thread in threads:
            thread.start()
        while True:
            try:
                proc.wait(timeout=poll_s)
                break
            except subprocess.TimeoutExpired:
                freeze.hold(proc, cancel_check=cancel_check, name=name)
                stop_if_cancelled()
                if freeze.clock() > deadline:
                    raise analysis.timed_out(f"{analysis.label} of {name} timed out after {timeout_s:.0f} s") from None
    except BaseException:
        _kill_group(proc)
        proc.kill()
        what = f"{analysis.process} {name}"
        if _join(threads, kill_wait_s):
            kill_and_collect(proc, what=what, reaper_name=analysis.reaper, wait_s=kill_wait_s)
        else:
            # A reader still owns its pipe, so communicate() would read the same pipe from two threads.
            _reap_without_reading(proc, what, analysis.reaper)
        raise
    if kill_group_on_failure and proc.returncode != 0:
        _kill_group(proc)
    drained = _join(threads, kill_wait_s)
    if drained:
        for stream in (proc.stdout, proc.stderr):
            if stream is not None:
                stream.close()
    stop_if_cancelled()
    return proc.returncode, drained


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


def _reap_without_reading(proc: subprocess.Popen, what: str, reaper: str) -> None:
    """Collect a killed process in the background with ``wait()``: the readers already own its pipes."""
    logger.warning("{} still holds its output after being stopped; leaving it to finish on its own", what)
    count_stuck(reaper, 1)

    def reap() -> None:
        try:
            proc.wait()
        finally:
            count_stuck(reaper, -1)

    try:
        threading.Thread(target=reap, daemon=True, name=reaper).start()
    except RuntimeError as exc:
        count_stuck(reaper, -1)
        logger.warning("Couldn't start a thread to collect {}: {}", what, exc)
