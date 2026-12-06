"""The results version of each audio stream this app measured and wrote into a local Plex database.

The app writes Plex's own loudness format and version string, so the stored row can't say whether this app or Plex made
it, or which release. Each stream the app writes is recorded here with ``registry.LOUDNESS_VERSION``; only a recorded
stream can be older than the current version. Streams Plex analysed, and streams an earlier release of this app wrote,
have no record and are never redone. The key is Plex's part hash (content-based, so a replaced file gets a new hash),
the stream index and the codec. A record also holds a fingerprint of the loudness values the app wrote: a stream is
older only while Plex's row still matches it, because a row Plex measured again is Plex's now. Reading never fails a job: an unreadable store reads as None and nothing counts as older.
"""

from __future__ import annotations

import hashlib
import sqlite3
import threading
from collections.abc import Iterable, Mapping
from contextlib import closing
from datetime import UTC, datetime

from loguru import logger

from .plex_db import MEASUREMENT_FIELDS, VERSION_FIELD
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
    fingerprint TEXT,
    PRIMARY KEY (part_hash, stream_index, codec)
)
"""


Key = tuple[str, int, str]


def fingerprint(fields: Mapping[str, str]) -> str | None:
    """A short hash of a stream's loudness values.

    Args:
        fields: The ``ln:`` fields the app wrote, or the ones Plex's row holds now.

    Returns:
        The hash; None when a loudness value is missing, so a row without a full measurement matches nothing.
    """
    names = sorted(MEASUREMENT_FIELDS | {VERSION_FIELD})
    if any(name not in fields for name in names):
        return None
    return hashlib.sha256("\n".join(f"{name}={fields[name]}" for name in names).encode()).hexdigest()


def _connect(path: str | None) -> sqlite3.Connection:
    conn = sqlite3.connect(path or db_path(), timeout=_TIMEOUT_S)
    conn.execute(_SCHEMA)
    columns = {row[1] for row in conn.execute("PRAGMA table_info(measured_streams)")}
    if "fingerprint" not in columns:
        conn.execute("ALTER TABLE measured_streams ADD COLUMN fingerprint TEXT")
    return conn


def record(
    part_hash: str | None,
    stream_index: int,
    codec: str,
    version: int,
    path: str | None = None,
    *,
    fingerprint: str | None = None,
) -> bool:
    """Remember the results version a stream was just measured with.

    Args:
        part_hash: Plex's hash of the part.
        stream_index: The stream's index in the file.
        codec: The stream's codec.
        version: ``registry.LOUDNESS_VERSION`` of the measuring release.
        path: The store file; defaults to ``undecodable.db_path()``.
        fingerprint: ``fingerprint()`` of the values written. Without it the stream is never redone.

    Returns:
        True when stored; False for a part without a hash or when the store can't be written.
    """
    if not part_hash:
        return False
    try:
        with _lock, closing(_connect(path)) as conn:
            conn.execute(
                "INSERT OR REPLACE INTO measured_streams VALUES (?, ?, ?, ?, ?, ?)",
                (part_hash, stream_index, codec, version, datetime.now(UTC).isoformat(), fingerprint),
            )
            conn.commit()
    except (sqlite3.Error, OSError) as exc:
        logger.warning("Couldn't remember the results version of stream {} ({}): {}", stream_index, codec, exc)
        return False
    return True


def read_records(path: str | None = None) -> dict[Key, tuple[int, str | None]] | None:
    """The recorded ``(version, fingerprint)`` of every stream, or None when the store can't be read."""
    try:
        with _lock, closing(_connect(path)) as conn:
            rows = conn.execute(
                "SELECT part_hash, stream_index, codec, results_version, fingerprint FROM measured_streams"
            ).fetchall()
    except (sqlite3.Error, OSError) as exc:
        logger.debug("Loudness results-version store unreadable: {}", exc)
        return None
    return {(h, i, c): (v, f) for h, i, c, v, f in rows}


def read_versions(path: str | None = None) -> dict[Key, int] | None:
    """The recorded version of every ``(part_hash, stream_index, codec)``, or None when the store can't be read."""
    records = read_records(path)
    return None if records is None else {key: version for key, (version, _) in records.items()}


def forget(keys: Iterable[Key], path: str | None = None) -> None:
    """Drop the records of streams that are no longer the app's to redo (Plex measured them again, or no decoder can)."""
    try:
        with _lock, closing(_connect(path)) as conn:
            conn.executemany(
                "DELETE FROM measured_streams WHERE part_hash = ? AND stream_index = ? AND codec = ?", list(keys)
            )
            conn.commit()
    except (sqlite3.Error, OSError) as exc:
        logger.debug("Couldn't drop loudness results-version records: {}", exc)


def forget_older(version: int, path: str | None = None) -> None:
    """Drop every record below ``version``: after a redo that ended clean, what is left is a file or server that is
    gone, which no redo can reach."""
    try:
        with _lock, closing(_connect(path)) as conn:
            conn.execute("DELETE FROM measured_streams WHERE results_version < ?", (version,))
            conn.commit()
    except (sqlite3.Error, OSError) as exc:
        logger.debug("Couldn't drop loudness results-version records: {}", exc)


def count_older(version: int, path: str | None = None) -> int | None:
    """How many streams a redo could measure again: recorded below ``version`` with a fingerprint to check against
    Plex's row. None when the store can't be read."""
    try:
        with _lock, closing(_connect(path)) as conn:
            row = conn.execute(
                "SELECT COUNT(*) FROM measured_streams WHERE results_version < ? AND fingerprint IS NOT NULL",
                (version,),
            ).fetchone()
    except (sqlite3.Error, OSError) as exc:
        logger.debug("Loudness results-version store unreadable: {}", exc)
        return None
    return int(row[0])
