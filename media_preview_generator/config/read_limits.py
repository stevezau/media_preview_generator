"""Limits on how many files under one folder are processed at once (``read_limits`` in settings.json).

A slow disk (a USB drive shared over NFS, say) stalls when every worker reads from it at once. Each limit names a
folder by the path this app sees and a number of files. While that many files under the folder are being processed,
by this app's workers and the nodes' together, the dispatcher passes over the folder's queued files
(:func:`full_folders`, :func:`is_held`) and a free worker takes a file from elsewhere.
"""

from __future__ import annotations

import copy
import posixpath
import threading
import unicodedata
from collections.abc import Collection, Iterable
from dataclasses import dataclass
from typing import Any

from loguru import logger


@dataclass(frozen=True)
class ReadLimit:
    """At most ``max_files`` files under ``path`` are processed at once.

    Attributes:
        path: An absolute folder path as this app sees it (before a node's path mapping), normalized by
            :func:`normalize_path`.
        max_files: How many files under it may be processed at once, at least 1.
    """

    path: str
    max_files: int


def parse_read_limit(row: Any) -> ReadLimit:
    """One stored row, ``{"path": "/folder", "max_files": N}``, as a limit.

    Args:
        row: The row as stored or posted.

    Returns:
        The limit.

    Raises:
        ValueError: The row isn't usable; the message says why, in words for the user.
    """
    if not isinstance(row, dict):
        raise ValueError("each row needs a folder and a number of files")
    path = row.get("path")
    if not isinstance(path, str) or not path.strip().startswith("/"):
        raise ValueError("the folder must be an absolute path, starting with /")
    raw = row.get("max_files")
    # int() alone would take a bool or a float; a string like "²" passes str.isdigit() but int() refuses it.
    if isinstance(raw, bool) or not isinstance(raw, int | str):
        raise ValueError(f"{path.strip()}: the number of files must be a whole number, 1 or more")
    try:
        max_files = int(raw)
    except ValueError:
        raise ValueError(f"{path.strip()}: the number of files must be a whole number, 1 or more") from None
    if max_files < 1:
        raise ValueError(f"{path.strip()}: the number of files must be 1 or more")
    return ReadLimit(normalize_path(path.strip()), max_files)


def parse_read_limits(raw: Any) -> tuple[ReadLimit, ...]:
    """The usable limits in the stored ``read_limits`` value; a bad row is skipped with a warning naming it.

    Args:
        raw: The setting's value as stored, or None when it is missing.

    Returns:
        The usable limits, in their stored order; empty for no limit.
    """
    if raw is None:
        return ()
    if not isinstance(raw, list):
        logger.warning("Ignoring the folder limits in settings.json: expected a list of rows, got {!r}", raw)
        return ()
    limits: list[ReadLimit] = []
    for number, row in enumerate(raw, 1):
        try:
            limits.append(parse_read_limit(row))
        except ValueError as exc:
            logger.warning("Ignoring folder limit row {} ({!r}): {}", number, row, exc)
    return tuple(limits)


def validate_read_limits(raw: Any) -> list[dict[str, Any]]:
    """The posted ``read_limits`` rows cleaned for saving (path trimmed, ``max_files`` an int).

    Args:
        raw: The posted value.

    Returns:
        The rows to store.

    Raises:
        ValueError: A row isn't usable; the message names the row and says why.
    """
    if not isinstance(raw, list):
        raise ValueError("expected a list of folders")
    cleaned = []
    for number, row in enumerate(raw, 1):
        try:
            limit = parse_read_limit(row)
        except ValueError as exc:
            raise ValueError(f"row {number}: {exc}") from None
        cleaned.append({"path": row["path"].strip(), "max_files": limit.max_files})
    return cleaned


class _LiveSetting:
    """The ``read_limits`` setting as it stands, parsed again only when the stored value changes."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._raw: Any = None
        self._limits: tuple[ReadLimit, ...] = ()
        self._unreadable = False

    def read(self) -> tuple[ReadLimit, ...]:
        try:
            from ..web.settings_manager import get_settings_manager

            raw = get_settings_manager().get("read_limits")
        except Exception as exc:
            with self._lock:
                if not self._unreadable:
                    self._unreadable = True
                    logger.warning("Couldn't read the folder limits from settings, so the last ones stay: {}", exc)
                return self._limits
        with self._lock:
            self._unreadable = False
            if raw != self._raw:
                self._raw = copy.deepcopy(raw)
                self._limits = parse_read_limits(raw)
            return self._limits


_live_setting = _LiveSetting()


def current_read_limits() -> tuple[ReadLimit, ...]:
    """The ``read_limits`` setting as it stands. Never raises: an unreadable setting keeps the last limits.

    Reads settings.json through the settings manager, so call it without the dispatcher's or pool's locks held.
    """
    return _live_setting.read()


def normalize_path(path: str) -> str:
    """``path`` spelled one way: ``//``, ``.``, ``..`` and a trailing slash resolved as text (no symlinks followed), in
    Unicode NFC as path mappings compare (``config.paths._normalize_prefix``): an HFS+ source spells names in NFD."""
    normalized = posixpath.normpath(unicodedata.normalize("NFC", path))
    # POSIX keeps a leading "//" as its own root; this app's paths never mean that.
    return "/" + normalized.lstrip("/") if normalized.startswith("//") else normalized


def _normalized(path: str) -> str:
    # normpath costs a few microseconds and the dispatcher can ask about a whole queue: most paths need nothing.
    if "//" in path or "/." in path or path.endswith("/") or not path.isascii():
        return normalize_path(path)
    return path


def _under(path: str, folder: str) -> bool:
    return path == folder or path.startswith(folder + "/") or folder == "/"


def full_folders(
    limits: Iterable[ReadLimit], workers: Iterable[Any], frozen_jobs: Collection[str] = ()
) -> tuple[str, ...]:
    """The folders that already have their ``max_files`` files being read.

    A busy worker stays on its file until the file's run ends, however it ends, so a slot frees then. A frozen job's
    FFmpeg is stopped (**Pause all**, the **Pause schedule**, a schedule's stop time), so its files don't count; when it
    resumes they carry on even if that puts a folder over its limit for a while.

    Args:
        limits: The configured limits (:func:`current_read_limits`).
        workers: Every worker (``Worker``: ``is_busy``, ``current_task``, ``current_job_id``), this app's and the
            nodes'. A file on a node counts by its app-side path.
        frozen_jobs: The jobs whose running files are frozen.

    Returns:
        The full folders' paths; empty when there is no limit or none is full.
    """
    limits = tuple(limits)
    if not limits:
        return ()
    reading = [
        _normalized(str(worker.current_task))
        for worker in workers
        if worker.is_busy and worker.current_task and worker.current_job_id not in frozen_jobs
    ]
    return tuple(limit.path for limit in limits if sum(_under(path, limit.path) for path in reading) >= limit.max_files)


def is_held(path: str, full: Collection[str]) -> bool:
    """Whether a queued file at ``path`` waits: it is under one of the ``full`` folders (:func:`full_folders`).

    Folders match on a boundary: ``/a/b`` holds ``/a/b/x.mkv``, not ``/a/bc/x.mkv``.
    """
    path = _normalized(path)
    return any(_under(path, folder) for folder in full)
