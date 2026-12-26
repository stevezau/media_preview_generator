"""Run and kill a child process without ever waiting on it without limit.

A process stuck in an uninterruptible read on a stalled network mount, or in a hung GPU driver, can't die until that
call returns, and it holds its pipes until then. Collecting it with a plain ``wait()`` or ``communicate()`` -- what
``subprocess.run`` does after its own timeout -- blocks the caller, and whatever worker slot or lock it holds, for as
long as the stall lasts. Such a process goes to a reaper thread instead, and counts as stuck until the reaper collects
it, so callers can stop starting more on what is most likely the same stall.

A leaf module (standard library and loguru only): the Plex database node imports it through the markers probe.
"""

from __future__ import annotations

import contextlib
import subprocess
import threading
from collections.abc import Callable
from typing import Any

from loguru import logger

KILL_WAIT_S = 5.0
PROBE_REAPER = "probe-reaper"
_stuck: dict[str, int] = {}
_stuck_lock = threading.Lock()


def stuck_processes(reaper_name: str) -> int:
    """How many killed processes handed to this reaper are still stuck holding their output."""
    with _stuck_lock:
        return _stuck.get(reaper_name, 0)


def _count_stuck(reaper_name: str, step: int) -> None:
    with _stuck_lock:
        _stuck[reaper_name] = _stuck.get(reaper_name, 0) + step


def kill_and_collect(
    proc: subprocess.Popen,
    *,
    what: str,
    reaper_name: str,
    wait_s: float | None = None,
) -> bool:
    """Kill a process and collect it, waiting at most ``wait_s``.

    One that still holds its output then goes to a daemon reaper thread, and counts in
    ``stuck_processes(reaper_name)`` until the reaper collects it. The count is app-wide, not per mount: telling mounts
    apart needs a stat of the file, which itself blocks on the stalled mount (as the pipeline's own stat already does).

    Args:
        proc: The process, started with pipes.
        what: What it was doing, for the warning (``ffprobe reading x.mkv``).
        reaper_name: The reaper thread's name, which its stuck processes are counted under.
        wait_s: How long it may take to exit and let go of its pipes (``KILL_WAIT_S`` when None).

    Returns:
        True when it was collected here; False when it still held its output.
    """
    proc.kill()
    try:
        proc.communicate(timeout=KILL_WAIT_S if wait_s is None else wait_s)
        return True
    except subprocess.TimeoutExpired:
        pass
    reap_in_background(proc, what=what, reaper_name=reaper_name, collect=proc.communicate)
    return False


def reap_in_background(
    proc: subprocess.Popen,
    *,
    what: str,
    reaper_name: str,
    collect: Callable[[], object],
    warning: str | None = None,
) -> None:
    """Leave a killed process that still holds its output to a daemon thread, counted in
    ``stuck_processes(reaper_name)`` until ``collect`` returns.

    Args:
        proc: The killed process.
        what: What it was doing, for the warning.
        reaper_name: The reaper thread's name.
        collect: Collects the process: ``proc.communicate``, or ``proc.wait`` when other threads read its pipes.
        warning: What to say is wrong, when it isn't that ``what`` still holds its output.
    """
    logger.warning(
        "{}; leaving it to finish on its own", warning or f"{what} still holds its output after being stopped"
    )
    _count_stuck(reaper_name, 1)  # before the reaper starts, so its count-down can never come first
    try:
        threading.Thread(target=_reap, args=(collect, reaper_name), daemon=True, name=reaper_name).start()
    except RuntimeError as exc:
        # Nothing will ever collect it, so nothing could ever count it down: counted, it would stop that kind of
        # process for the rest of the app's run.
        _count_stuck(reaper_name, -1)
        logger.warning("Couldn't start a thread to collect {}: {}", what, exc)


def _reap(collect: Callable[[], object], reaper_name: str) -> None:
    try:
        with contextlib.suppress(OSError, ValueError):
            collect()
    finally:
        _count_stuck(reaper_name, -1)


def run_bounded(
    args: list[str],
    *,
    timeout: float,
    reaper_name: str = PROBE_REAPER,
    what: str | None = None,
    **popen_kwargs: Any,
) -> subprocess.CompletedProcess:
    """``subprocess.run`` with captured output, whose timeout holds even for a process that can't be killed yet.

    Its standard input is closed: FFmpeg reads keys from it, and a stray ``q`` ends the run early.

    Args:
        args: The command.
        timeout: How long it may run.
        reaper_name: As for :func:`kill_and_collect`.
        what: As for :func:`kill_and_collect`; the program's path when None.
        **popen_kwargs: Passed to ``subprocess.Popen`` (``text``, ``encoding``, ``errors``, ``env``).

    Returns:
        The finished process with its output; a non-zero exit code is not raised.

    Raises:
        subprocess.TimeoutExpired: It ran past ``timeout`` and was killed.
        OSError: It couldn't be started.
    """
    proc = subprocess.Popen(
        args, stdin=subprocess.DEVNULL, stdout=subprocess.PIPE, stderr=subprocess.PIPE, **popen_kwargs
    )
    try:
        stdout, stderr = proc.communicate(timeout=timeout)
    except BaseException:
        kill_and_collect(proc, what=what or args[0], reaper_name=reaper_name)
        raise
    return subprocess.CompletedProcess(args, proc.returncode, stdout, stderr)
