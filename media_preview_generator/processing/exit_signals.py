"""Which signal ended an FFmpeg run, read from its exit code."""

from __future__ import annotations

import signal

# The signals FFmpeg dies of on the file itself. A crash is deterministic: the same file crashes the same way on every
# scan. Any other signal (SIGTERM, SIGINT, SIGHUP, the stall watchdog's or an OOM kill's SIGKILL) stopped it from
# outside, wherever it was. Popen reports a signal as -n; a wrapper shell as 128+n.
# By name: Windows has no SIGBUS, and the Plex database tests import the preview code there too (windows-node.yml).
CRASH_SIGNALS = frozenset(
    getattr(signal, name) for name in ("SIGSEGV", "SIGABRT", "SIGBUS", "SIGFPE", "SIGILL") if hasattr(signal, name)
)
# SIGHUP, SIGINT, SIGKILL and SIGTERM, which stop a run from outside. By number: Windows names only two of them.
_STOP_SIGNALS = frozenset({1, 2, 9, 15})


def exit_signal(returncode: int) -> int | None:
    """The number of the signal that ended FFmpeg, raw as Popen reports it (-n) or as a wrapper shell does (128 + n).

    Only the stop and crash signals are read from 128 + n. FFmpeg's own errors exit with 256 - errno, so 140 is a stale
    network share (ESTALE), not a signal. 134 stands for both a SIGABRT and a full quota (EDQUOT): a caller that has
    the stderr checks whether the folder refused the write first.

    Args:
        returncode: FFmpeg exit code.

    Returns:
        The signal's number, or None when the code reports no signal.
    """
    if returncode < 0:
        return -returncode
    number = returncode - 128
    return number if number in _STOP_SIGNALS or number in CRASH_SIGNALS else None


def signal_label(number: int) -> str:
    """The signal's name (``SIGTERM``), or its number when this platform doesn't name it."""
    try:
        return signal.Signals(number).name
    except ValueError:
        return str(number)


def signal_name(returncode: int) -> str:
    """How a message names what ended a signalled run: :func:`signal_label` of :func:`exit_signal`.

    Args:
        returncode: FFmpeg exit code of a run a signal ended.

    Returns:
        The signal's name or number; the exit code itself when it reports no signal.
    """
    number = exit_signal(returncode)
    return f"exit code {returncode}" if number is None else signal_label(number)
