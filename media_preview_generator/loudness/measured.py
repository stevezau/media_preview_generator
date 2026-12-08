"""The results version of each audio stream this app measured and wrote into a local Plex database.

The app writes Plex's own loudness format and version string, so the stored row can't say whether this app or Plex made
it, or which release. Each stream the app writes is recorded here with ``registry.LOUDNESS_VERSION``; only a recorded
stream can be older than the current version. Streams Plex analysed, and streams an earlier release of this app wrote,
have no record and are never redone. The key is the server, Plex's part hash (content-based, so a replaced file gets a
new hash), the stream index and the codec; two servers holding the same file each have their own record. Rows from
before the server was part of the key (the ``measured_streams`` table, left as it was so a rolled-back release keeps
working) are copied once as server ``""``: unattributed, because nothing says which server wrote them. A record also
holds a fingerprint of the loudness values the app wrote: a stream is older only while Plex's row still matches it,
because a row Plex measured again is Plex's now. Reading never fails a job: an unreadable store reads as None and
nothing counts as older.
"""

from __future__ import annotations

import hashlib
import sqlite3
import threading
from collections.abc import Iterable, Mapping
from contextlib import closing
from datetime import UTC, datetime

from loguru import logger

from ..results_versions import store
from .plex_db import MEASUREMENT_FIELDS, VERSION_FIELD
from .undecodable import db_path

LEGACY_SERVER = ""
# A record's fingerprint when a server refused to redo a stream a legacy record names: no values hash to it.
NEVER_MATCHES = ""
_TABLE = "measured_streams_by_server"
_LEGACY_TABLE = "measured_streams"
_KEY_COLUMNS = ("server_id", "part_hash", "stream_index", "codec")
_lock = threading.Lock()
_SCHEMA = """
CREATE TABLE IF NOT EXISTS measured_streams_by_server (
    server_id TEXT NOT NULL,
    part_hash TEXT NOT NULL,
    stream_index INTEGER NOT NULL,
    codec TEXT NOT NULL,
    results_version INTEGER NOT NULL,
    recorded_at TEXT NOT NULL,
    fingerprint TEXT,
    PRIMARY KEY (server_id, part_hash, stream_index, codec)
)
"""
_COPY_LEGACY = (
    f"INSERT INTO {_TABLE} (server_id, part_hash, stream_index, codec, results_version, recorded_at, fingerprint) "
    f"SELECT '', part_hash, stream_index, codec, results_version, recorded_at, fingerprint FROM {_LEGACY_TABLE}"
)

Key = tuple[str, str, int, str]
StreamKey = tuple[str, int, str]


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


def _add_fingerprint_column(path: str) -> None:
    """Give the table of a release from before fingerprints its column, so the one-time copy can read it."""
    with closing(sqlite3.connect(path, timeout=store.TIMEOUT_S)) as conn:
        if conn.execute("SELECT 1 FROM sqlite_master WHERE name = ?", (_TABLE,)).fetchone():
            return
        columns = {row[1] for row in conn.execute(f"PRAGMA table_info({_LEGACY_TABLE})")}
        if columns and "fingerprint" not in columns:
            try:
                conn.execute(f"ALTER TABLE {_LEGACY_TABLE} ADD COLUMN fingerprint TEXT")
                conn.commit()
            except sqlite3.OperationalError as exc:
                if "duplicate column" not in str(exc):  # another worker added it first
                    raise


def _connect(path: str | None) -> sqlite3.Connection:
    path = path or db_path()
    _add_fingerprint_column(path)
    return store.connect(path, _TABLE, _SCHEMA, migrate_from=(_LEGACY_TABLE, _COPY_LEGACY))


def lookup(
    records: Mapping[Key, tuple[int, str | None]], server_id: str, part_hash: str, stream_index: int, codec: str
) -> tuple[int, str | None, bool] | None:
    """The record a server acts on for a stream: its own, else the unattributed legacy one.

    Returns:
        ``(version, fingerprint, is_legacy)``; None when neither exists.
    """
    own = records.get((server_id, part_hash, stream_index, codec))
    if own is not None:
        return own[0], own[1], False
    legacy = records.get((LEGACY_SERVER, part_hash, stream_index, codec))
    if legacy is not None:
        return legacy[0], legacy[1], True
    return None


def record(
    server_id: str,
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
        server_id: The server whose Plex database was written.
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
                "INSERT OR REPLACE INTO measured_streams_by_server VALUES (?, ?, ?, ?, ?, ?, ?)",
                (server_id, part_hash, stream_index, codec, version, datetime.now(UTC).isoformat(), fingerprint),
            )
            conn.commit()
    except (sqlite3.Error, OSError) as exc:
        logger.warning("Couldn't remember the results version of stream {} ({}): {}", stream_index, codec, exc)
        return False
    return True


def read_records(path: str | None = None) -> dict[Key, tuple[int, str | None]] | None:
    """The recorded ``(version, fingerprint)`` of every ``(server_id, part_hash, stream_index, codec)``, or None when
    the store can't be read. Server ``""`` holds the rows from before records were per server."""
    try:
        with _lock, closing(_connect(path)) as conn:
            rows = conn.execute(
                "SELECT server_id, part_hash, stream_index, codec, results_version, fingerprint "
                "FROM measured_streams_by_server"
            ).fetchall()
    except (sqlite3.Error, OSError) as exc:
        logger.debug("Loudness results-version store unreadable: {}", exc)
        return None
    return {(s, h, i, c): (v, f) for s, h, i, c, v, f in rows}


def read_versions(path: str | None = None) -> dict[Key, int] | None:
    """The recorded version of every ``(server_id, part_hash, stream_index, codec)``, or None when the store can't be
    read."""
    records = read_records(path)
    return None if records is None else {key: version for key, (version, _) in records.items()}


def forget(server_id: str, keys: Iterable[StreamKey], path: str | None = None) -> None:
    """Drop one server's records of streams that are no longer the app's to redo (Plex measured them again, or no
    decoder can). Other servers' records, and the unattributed legacy ones, stay."""
    try:
        with _lock, closing(_connect(path)) as conn:
            store.delete_keys(conn, _TABLE, _KEY_COLUMNS, [(server_id, *key) for key in keys])
    except (sqlite3.Error, OSError) as exc:
        logger.debug("Couldn't drop loudness results-version records: {}", exc)


def forget_older(version: int, path: str | None = None) -> None:
    """Drop every record below ``version``, legacy ones included: after a redo that ended clean, what is left is a
    file or server that is gone, which no redo can reach."""
    try:
        with _lock, closing(_connect(path)) as conn:
            store.delete_older(conn, _TABLE, version)
    except (sqlite3.Error, OSError) as exc:
        logger.debug("Couldn't drop loudness results-version records: {}", exc)


def count_older(version: int, path: str | None = None) -> int | None:
    """How many records a redo could measure again: below ``version``, on any server or legacy, with a fingerprint to
    check against Plex's row (a refusal's sentinel names no values). None when the store can't be read."""
    try:
        with _lock, closing(_connect(path)) as conn:
            return store.count_older(conn, _TABLE, version, "fingerprint IS NOT NULL AND fingerprint != ''")
    except (sqlite3.Error, OSError) as exc:
        logger.debug("Loudness results-version store unreadable: {}", exc)
        return None
