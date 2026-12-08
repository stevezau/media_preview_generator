"""The results version of each part's voice activity this app wrote into a local Plex database.

Plex's blob doesn't say whether this app or Plex made it, or with which release. Each blob the app writes is recorded
here with ``registry.VOICE_VERSION`` and its sha256; only a recorded part can be older than the current version, and
a redo replaces a blob only while Plex still holds the recorded one (``plex_db.write_part(replace_own=...)``). The key
is Plex's part hash, which is content-based, so a replaced file has no record. Reading never fails a job: an
unreadable store reads as None and nothing counts as older.
"""

from __future__ import annotations

import os
import sqlite3
import threading
from collections.abc import Iterable
from contextlib import closing
from datetime import UTC, datetime

from loguru import logger

from ..results_versions import registry

_TIMEOUT_S = 30
_lock = threading.Lock()
_SCHEMA = """
CREATE TABLE IF NOT EXISTS written_parts (
    part_hash TEXT PRIMARY KEY,
    results_version INTEGER NOT NULL,
    blob_sha256 TEXT NOT NULL,
    recorded_at TEXT NOT NULL
)
"""


def db_path() -> str:
    """Where the store lives: ``<CONFIG_DIR>/voice.db``."""
    return os.path.join(os.environ.get("CONFIG_DIR", "/config"), "voice.db")


def _connect(path: str | None) -> sqlite3.Connection:
    conn = sqlite3.connect(path or db_path(), timeout=_TIMEOUT_S)
    conn.execute(_SCHEMA)
    return conn


def record(part_hash: str | None, blob_sha256: str, path: str | None = None) -> bool:
    """Remember that this app wrote a part's blob with the current results version.

    Args:
        part_hash: Plex's hash of the part.
        blob_sha256: The sha256 of the blob written.
        path: The store file; defaults to ``db_path()``.

    Returns:
        True when stored; False for a part without a hash or when the store can't be written.
    """
    if not part_hash:
        return False
    try:
        with _lock, closing(_connect(path)) as conn:
            conn.execute(
                "INSERT OR REPLACE INTO written_parts VALUES (?, ?, ?, ?)",
                (part_hash, registry.VOICE_VERSION, blob_sha256, datetime.now(UTC).isoformat()),
            )
            conn.commit()
    except (sqlite3.Error, OSError) as exc:
        logger.warning("Couldn't remember the results version of voice activity for part {}: {}", part_hash, exc)
        return False
    return True


def read_records(path: str | None = None) -> dict[str, tuple[int, str]] | None:
    """The recorded ``(version, blob sha256)`` of every part, or None when the store can't be read."""
    try:
        with _lock, closing(_connect(path)) as conn:
            rows = conn.execute("SELECT part_hash, results_version, blob_sha256 FROM written_parts").fetchall()
    except (sqlite3.Error, OSError) as exc:
        logger.debug("Voice activity results-version store unreadable: {}", exc)
        return None
    return {part_hash: (version, sha) for part_hash, version, sha in rows}


def forget(part_hashes: Iterable[str], path: str | None = None) -> None:
    """Drop the records of parts whose blob is no longer the app's to redo."""
    try:
        with _lock, closing(_connect(path)) as conn:
            conn.executemany("DELETE FROM written_parts WHERE part_hash = ?", [(h,) for h in part_hashes])
            conn.commit()
    except (sqlite3.Error, OSError) as exc:
        logger.debug("Couldn't drop voice activity results-version records: {}", exc)


def forget_older(version: int, path: str | None = None) -> None:
    """Drop every record below ``version``: after a redo that ended clean, what is left is a file or server that is
    gone, which no redo can reach."""
    try:
        with _lock, closing(_connect(path)) as conn:
            conn.execute("DELETE FROM written_parts WHERE results_version < ?", (version,))
            conn.commit()
    except (sqlite3.Error, OSError) as exc:
        logger.debug("Couldn't drop voice activity results-version records: {}", exc)


def count_older(version: int, path: str | None = None) -> int | None:
    """How many parts a redo could write again: recorded below ``version``. None when the store can't be read."""
    try:
        with _lock, closing(_connect(path)) as conn:
            row = conn.execute("SELECT COUNT(*) FROM written_parts WHERE results_version < ?", (version,)).fetchone()
    except (sqlite3.Error, OSError) as exc:
        logger.debug("Voice activity results-version store unreadable: {}", exc)
        return None
    return int(row[0])
