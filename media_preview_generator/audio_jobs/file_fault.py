"""Whether a failed audio analysis says something about the file, which is all Library Health records as "can't".

The voice activity helper and the Plex database node import this, so it must stay free of app imports.
"""

from __future__ import annotations

import errno

# The voice activity helper's exit code when ffmpeg failed on the file.
HELPER_EXIT_FILE_FAULT = 2
# Set on a node's error when ffmpeg failed on the file. The error itself travels under its base class's name, the only
# one an older app knows.
FILE_FAULT = "file_fault"
# FFmpeg exits with 256 - errno (AVERROR in the 8 bits the OS reports). These are the machine's or the share's: an I/O
# error, no memory, a file gone or unreadable to this user, and a stale or dropped network mount. By name: Windows has
# no ESTALE, and the Plex database node imports this there too.
_SYSTEM_ERRNOS = ("EIO", "ENOMEM", "ENOENT", "EACCES", "EPERM", "ESTALE", "ENOTCONN", "ETIMEDOUT")
# A shell or a wrapper such as nice or setpriv can't run the program (126, 127), or FFmpeg handled a SIGTERM or SIGINT
# (255). A shell reports the other stop signals (SIGHUP, SIGINT, SIGKILL, SIGTERM) as 128 + n.
_NOT_THE_FILE_EXITS = frozenset({126, 127, 255, 129, 130, 137, 143}) | {
    256 - getattr(errno, name) for name in _SYSTEM_ERRNOS if hasattr(errno, name)
}


def ffmpeg_failed_on_file(returncode: int) -> bool:
    """Whether an ffmpeg exit code means ffmpeg failed on the file, so the next run fails the same way.

    Args:
        returncode: The exit code as ``Popen`` reports it (negative: the signal that killed it).

    Returns:
        False for success, a signal, a program that couldn't be run and the system's own errors.
    """
    return returncode > 0 and returncode not in _NOT_THE_FILE_EXITS
