"""Why a node can't use its temp folder: the sentence the node says, and the cause the app picks its advice by."""

from __future__ import annotations

import errno
import os
import tempfile
from typing import NamedTuple

from ..utils import PERMISSION_ERRNOS, is_inside

# The causes, sent as ``temp.problem_kind`` in ``/v1/info``.
TEMP_FULL = "full"
TEMP_READ_ONLY = "read_only"
TEMP_PERMISSION = "permission"
TEMP_MISSING = "missing"
TEMP_OTHER = "other"

# The name each task's folder in the temp root starts with.
TASK_DIR_PREFIX = "mpg-task-"

# What a write into the temp folder fails with when the folder itself is the problem. Ops write only there (the media
# is opened read-only), so one of these from an op is the temp folder's.
_TEMP_FULL_ERRNOS = frozenset({errno.ENOSPC, errno.EDQUOT})
_TEMP_WRITE_ERRNOS = _TEMP_FULL_ERRNOS | {errno.EROFS}
# PERMISSION_ERRNOS say the node's user may not write there (PUID/PGID). Reading a video it may not read fails the same
# way, so one of those is the temp folder's only when it names a file in it and the folder refuses a new folder too.


class TempProblem(NamedTuple):
    """One problem with the temp folder.

    Attributes:
        message: A sentence naming the folder and what happened.
        kind: One of the ``TEMP_*`` causes.
    """

    message: str
    kind: str


def temp_folder_problem(temp_root: str, exc: OSError) -> TempProblem:
    """Why the node can't use its temp folder, from the error a write there raised.

    Args:
        temp_root: The node's temp folder.
        exc: The error.

    Returns:
        The sentence naming the folder, and the cause.
    """
    why = exc.strerror or str(exc) or type(exc).__name__
    if exc.errno in _TEMP_FULL_ERRNOS:
        return TempProblem(f"The node's temp folder {temp_root} is full ({why})", TEMP_FULL)
    if exc.errno == errno.EROFS:
        kind = TEMP_READ_ONLY
    elif exc.errno in PERMISSION_ERRNOS:
        kind = TEMP_PERMISSION
    elif exc.errno == errno.ENOENT:
        kind = TEMP_MISSING
    else:
        kind = TEMP_OTHER
    return TempProblem(f"The node can't write to its temp folder {temp_root} ({why})", kind)


def probe_temp_folder(temp_root: str) -> TempProblem | None:
    """Make and remove a folder in the temp root, as each task's start does.

    Args:
        temp_root: The node's temp folder (made first when it is missing, as a start does).

    Returns:
        None when that works, else why it doesn't (:func:`temp_folder_problem`).
    """
    try:
        os.makedirs(temp_root, exist_ok=True)
        probe = tempfile.mkdtemp(prefix=f"{TASK_DIR_PREFIX}probe-", dir=temp_root)
    except OSError as exc:
        return temp_folder_problem(temp_root, exc)
    try:
        os.rmdir(probe)
    except OSError:
        pass  # It has the task prefix, so the next start's leftover sweep removes it.
    return None


def blames_temp_folder(temp_root: str, code: int | None, written: str | None) -> bool:
    """Whether a failed write is the temp folder's problem, so the node hands the file back instead of failing it.

    Shared with the FFmpeg runner, which words its log line by it (``processing/ffmpeg_runner.py``).

    Args:
        temp_root: The node's temp folder.
        code: The write's errno.
        written: The path the write named, when it named one.

    Returns:
        True when the folder filled up, went read-only, or can't be written by the node's user.
    """
    if code not in _TEMP_WRITE_ERRNOS | PERMISSION_ERRNOS:
        return False
    if written is None:
        blamed = code in _TEMP_WRITE_ERRNOS
    else:
        blamed = is_inside(os.path.realpath(written), os.path.realpath(temp_root))
    # The node's user made the task's folder, so a refusal there is a security policy on one file or FFmpeg's
    # catch-all error (-1) read as EPERM, unless the folder refuses a new folder now too.
    if blamed and code in PERMISSION_ERRNOS:
        blamed = probe_temp_folder(temp_root) is not None
    return blamed
