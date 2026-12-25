"""The temp files and folders preview writes work through, and the removal of those an interrupted write left behind."""

from __future__ import annotations

import hashlib
import os
import re
import shutil
import stat
import time
from collections.abc import Callable
from pathlib import Path

from loguru import logger

# A write touches its temp files and folders as it goes and finishes in seconds, so one untouched this long was left by
# a crash. Younger ones may belong to another worker writing in the same folder right now.
STALE_WRITE_TEMP_SECONDS = 3600

# Names :func:`bif_temp_path` gives, with the 32-hex part each write adds, or without it.
BIF_TEMP_NAME = re.compile(r"\.[0-9a-f]{16}(?:\.[0-9a-f]{32})?\.bif-tmp")


def bif_temp_path(bif_filename: str) -> str:
    """Return the fixed temp path for a BIF, the stem every write adds its own unique part to.

    The unique part keeps concurrent publishers of a shared Plex bundle from removing or replacing one another's
    temp file. The names stay short even when an Emby sidecar approaches the filesystem limit.

    Args:
        bif_filename: The BIF's final path.

    Returns:
        The temporary path beside it.
    """
    folder, name = os.path.split(bif_filename)
    digest = hashlib.sha1(name.encode("utf-8", "surrogateescape"), usedforsecurity=False).hexdigest()[:16]
    return os.path.join(folder, f".{digest}.bif-tmp")


def is_stale_write(last_change: float) -> bool:
    """Whether a temp file or folder last changed at ``last_change`` (epoch seconds) can't belong to a running write."""
    return last_change < time.time() - STALE_WRITE_TEMP_SECONDS


def remove_stale_temps(
    folder: Path,
    *,
    files: Callable[[str], object] | None = None,
    folders: Callable[[str], object] | None = None,
) -> list[Path]:
    """Remove the temp files and folders directly in ``folder`` that no write can still be using.

    Each is checked right before it is removed: a regular file or a real folder (a link is never followed or removed)
    with a temp's exact name, untouched for an hour.

    Args:
        folder: The folder an adapter writes through temp names in.
        files: Whether a name is that of a temp file; ``None`` removes no files.
        folders: Whether a name is that of a temp folder; ``None`` removes no folders.

    Returns:
        The paths removed. One that can't be removed is logged and left.
    """
    try:
        with os.scandir(folder) as entries:
            names = [entry.name for entry in entries]
    except OSError:
        return []
    removed: list[Path] = []
    for name in names:
        path = folder / name
        if files is not None and files(name) and _is_stale_file(path):
            remove: Callable[[Path], None] = os.unlink
        elif folders is not None and folders(name) and _is_stale_folder(path):
            remove = shutil.rmtree
        else:
            continue
        try:
            remove(path)
        except FileNotFoundError:
            continue
        except OSError as exc:
            logger.warning("Couldn't remove {}, left by an interrupted preview write ({}); leaving it", path, exc)
            continue
        removed.append(path)
    return removed


def _is_stale_file(path: Path) -> bool:
    """Whether ``path`` (not followed) is a regular file no write can still be using."""
    try:
        info = os.lstat(path)
    except OSError:
        return False
    return stat.S_ISREG(info.st_mode) and is_stale_write(info.st_mtime)


def _is_stale_folder(path: Path) -> bool:
    """Whether ``path`` (not followed) is a folder in which nothing has changed for an hour.

    The inode change time counts beside the modified time: renaming the live sheets to ``.old`` keeps their own,
    possibly years old, modified times.
    """

    def unreadable(exc: OSError) -> None:
        raise exc

    try:
        if not stat.S_ISDIR(os.lstat(path).st_mode):
            return False
        last_change = 0.0
        for parent, subfolders, filenames in os.walk(path, onerror=unreadable):
            for name in (os.curdir, *subfolders, *filenames):
                info = os.lstat(os.path.join(parent, name))
                last_change = max(last_change, info.st_mtime, info.st_ctime)
    except OSError:
        return False
    return is_stale_write(last_change)
