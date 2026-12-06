"""The results version of each audio stream this app measured and wrote into a local Plex database.

The app writes Plex's own loudness format and version string, so the stored row can't say whether this app or Plex made
it, or which release. Each stream the app writes is recorded here with ``registry.LOUDNESS_VERSION``; only a recorded
stream can be older than the current version. Streams Plex analysed, and streams an earlier release of this app wrote,
have no record and are never redone. The key is Plex's part hash (content-based, so a replaced file gets a new hash),
the stream index and the codec. Reading never fails a job: an unreadable store reads as None and nothing counts as older.
"""

from __future__ import annotations

import sqlite3
import threading
from contextlib import closing
from datetime import UTC, datetime

from loguru import logger

from .undecodable import db_path

_TIMEOUT_S = 30
_lock = threading.Lock()
_SCHEMA = """
CREATE TABLE IF NOT EXISTS measured_streams (
    part_hash TEXT NOT NULL,
    stream_index INTEGER NOT NULL,
    codec TEXT NOT NULL,
    results_version INTEGER NOT NULL,
    recorded_at TEXT NOT NULL,
    PRIMARY KEY (part_hash, stream_index, codec)
)
"""


def record(part_hash: str | None, stream_index: int, codec: str, version: int, path: str | None = None) -> bool:
    """Remember the results version a stream was just measured with.

    Args:
        part_hash: Plex's hash of the part.
        stream_index: The stream's index in the file.
        codec: The stream's codec.
        version: ``registry.LOUDNESS_VERSION`` of the measuring release.
        path: The store file; defaults to ``undecodable.db_path()``.

    Returns:
        True when stored; False for a part without a hash or when the store can't be written.
    """
    if not part_hash:
        return False
    try:
        with _lock, closing(sqlite3.connect(path or db_path(), timeout=_TIMEOUT_S)) as conn:
            conn.execute(_SCHEMA)
            conn.execute(
                "INSERT OR REPLACE INTO measured_streams VALUES (?, ?, ?, ?, ?)",
                (part_hash, stream_index, codec, version, datetime.now(UTC).isoformat()),
            )
            conn.commit()
    except (sqlite3.Error, OSError) as exc:
        logger.warning("Couldn't remember the results version of stream {} ({}): {}", stream_index, codec, exc)
        return False
    return True


def read_versions(path: str | None = None) -> dict[tuple[str, int, str], int] | None:
    """The recorded version of every ``(part_hash, stream_index, codec)``, or None when the store can't be read."""
    try:
        with _lock, closing(sqlite3.connect(path or db_path(), timeout=_TIMEOUT_S)) as conn:
            conn.execute(_SCHEMA)
            rows = conn.execute(
                "SELECT part_hash, stream_index, codec, results_version FROM measured_streams"
            ).fetchall()
    except (sqlite3.Error, OSError) as exc:
        logger.debug("Loudness results-version store unreadable: {}", exc)
        return None
    return {(h, i, c): v for h, i, c, v in rows}


def count_older(version: int, path: str | None = None) -> int | None:
    """How many recorded streams were measured by a version below ``version``; None when the store can't be read."""
    try:
        with _lock, closing(sqlite3.connect(path or db_path(), timeout=_TIMEOUT_S)) as conn:
            conn.execute(_SCHEMA)
            row = conn.execute("SELECT COUNT(*) FROM measured_streams WHERE results_version < ?", (version,)).fetchone()
    except (sqlite3.Error, OSError) as exc:
        logger.debug("Loudness results-version store unreadable: {}", exc)
        return None
    return int(row[0])
