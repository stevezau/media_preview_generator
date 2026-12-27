"""Hands memory the process has freed back to the system.

glibc keeps freed memory in its arenas, one or more per thread that allocated, so a long-running process with many
worker threads stays far larger than what it uses, and on a busy host those pages end up in swap. ``malloc_trim``
releases them. Only Linux with glibc has it; anywhere else this does nothing.
"""

from __future__ import annotations

import ctypes
import platform
import sys
import threading
from pathlib import Path

from loguru import logger

TRIM_INTERVAL_S = 300.0

_lock = threading.Lock()
_stop = threading.Event()
_thread: threading.Thread | None = None


def _supported() -> bool:
    return sys.platform == "linux" and platform.libc_ver()[0] == "glibc"


def _used_mib() -> int | None:
    """This process's resident plus swapped memory, or None when the system doesn't say."""
    try:
        lines = Path("/proc/self/status").read_text().splitlines()
        return sum(int(line.split()[1]) for line in lines if line.startswith(("VmRSS:", "VmSwap:"))) // 1024
    except (OSError, ValueError, IndexError):
        return None


def trim_once() -> bool:
    """Release freed memory now.

    Returns:
        True when the C library was asked to; False where there is no ``malloc_trim`` or it couldn't be called.
    """
    try:
        if not _supported():
            return False
        before = _used_mib()
        ctypes.CDLL(None).malloc_trim(0)
        after = _used_mib()
        numbers = ""
        if before is not None and after is not None:
            numbers = f": {before} MiB resident plus swapped before, {after} after"
        logger.debug("Handed freed memory back to the system{}", numbers)
    except Exception as exc:  # a housekeeping call must never take the process down
        logger.debug("Couldn't hand freed memory back to the system: {}", exc)
        return False
    return True


def _trim_until_stopped(interval_s: float, stop: threading.Event) -> None:
    while not stop.wait(interval_s):
        trim_once()


def start_memory_trim(interval_s: float = TRIM_INTERVAL_S) -> threading.Thread | None:
    """Start the thread that calls :func:`trim_once` every ``interval_s``. One per process.

    Args:
        interval_s: Seconds between trims.

    Returns:
        The thread (the running one on a later call), or None where there is nothing to trim.
    """
    global _thread
    with _lock:
        if _thread is None and _supported():
            _thread = threading.Thread(
                target=_trim_until_stopped, args=(interval_s, _stop), name="memory-trim", daemon=True
            )
            _thread.start()
        return _thread
