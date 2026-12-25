"""The results version of each part's voice activity this app wrote into a local Plex database.

Plex's blob doesn't say whether this app or Plex made it, or with which release. Each blob the app writes is recorded
here with ``registry.VOICE_VERSION`` and its sha256; only a recorded part can be older than the current version, and
a redo replaces a blob only while Plex still holds the recorded one (``plex_db.write_part(replace_own=...)``). The key
is the server and Plex's part hash (content-based, so a replaced file has no record); two servers holding the same
file each have their own record. Rows from before the server was part of the key (the ``written_parts`` table, which
is left as it was so a rolled-back release keeps working) are copied once as server ``""``: unattributed, because
nothing says which server wrote them. Reading never fails a job: an unreadable store reads as None and nothing counts
as older.
"""

from __future__ import annotations

import os
import sqlite3
import threading
from collections.abc import Iterable, Mapping
from contextlib import closing
from datetime import UTC, datetime

from loguru import logger

from ..results_versions import registry, store
from ..utils import get_config_dir

LEGACY_SERVER = ""
_TABLE = "written_by_server"
_LEGACY_TABLE = "written_parts"
_KEY_COLUMNS = ("server_id", "part_hash")
_lock = threading.Lock()
_SCHEMA = """
CREATE TABLE IF NOT EXISTS written_by_server (
    server_id TEXT NOT NULL,
    part_hash TEXT NOT NULL,
    results_version INTEGER NOT NULL,
    blob_sha256 TEXT NOT NULL,
    recorded_at TEXT NOT NULL,
    PRIMARY KEY (server_id, part_hash)
)
"""
_COPY_LEGACY = (
    f"INSERT INTO {_TABLE} (server_id, part_hash, results_version, blob_sha256, recorded_at) "
    f"SELECT '', part_hash, results_version, blob_sha256, recorded_at FROM {_LEGACY_TABLE}"
)

Key = tuple[str, str]


def db_path() -> str:
    """Where the store lives: ``<CONFIG_DIR>/voice.db``."""
    return os.path.join(get_config_dir(), "voice.db")


def _connect(path: str | None) -> sqlite3.Connection:
    return store.connect(path or db_path(), _TABLE, _SCHEMA, migrate_from=(_LEGACY_TABLE, _COPY_LEGACY))


def lookup(records: Mapping[Key, tuple[int, str]], server_id: str, part_hash: str) -> tuple[int, str] | None:
    """The record a server acts on for a part: its own, else the unattributed legacy one."""
    return records.get((server_id, part_hash)) or records.get((LEGACY_SERVER, part_hash))


def record(server_id: str, part_hash: str | None, blob_sha256: str, path: str | None = None) -> bool:
    """Remember that this app wrote a part's blob on a server with the current results version. An empty
    ``blob_sha256`` is a refusal's sentinel: the part is current for that server and no blob is the app's to replace.

    Args:
        server_id: The server whose Plex database was written.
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
                "INSERT OR REPLACE INTO written_by_server "
                "(server_id, part_hash, results_version, blob_sha256, recorded_at) VALUES (?, ?, ?, ?, ?)",
                (server_id, part_hash, registry.VOICE_VERSION, blob_sha256, datetime.now(UTC).isoformat()),
            )
            conn.commit()
    except (sqlite3.Error, OSError) as exc:
        logger.warning("Couldn't remember the results version of voice activity for part {}: {}", part_hash, exc)
        return False
    return True


def read_records(path: str | None = None) -> dict[Key, tuple[int, str]] | None:
    """The recorded ``(version, blob sha256)`` of every ``(server_id, part_hash)``, or None when the store can't be
    read. Server ``""`` holds the rows from before records were per server."""
    try:
        with _lock, closing(_connect(path)) as conn:
            rows = conn.execute(
                "SELECT server_id, part_hash, results_version, blob_sha256 FROM written_by_server"
            ).fetchall()
    except (sqlite3.Error, OSError) as exc:
        logger.debug("Voice activity results-version store unreadable: {}", exc)
        return None
    return {(server_id, part_hash): (version, sha) for server_id, part_hash, version, sha in rows}


def forget(server_id: str, part_hashes: Iterable[str], path: str | None = None) -> None:
    """Drop one server's records of parts whose blob is no longer the app's to redo. Other servers' records, and the
    unattributed legacy ones, stay."""
    try:
        with _lock, closing(_connect(path)) as conn:
            store.delete_keys(conn, _TABLE, _KEY_COLUMNS, [(server_id, h) for h in part_hashes])
    except (sqlite3.Error, OSError) as exc:
        logger.debug("Couldn't drop voice activity results-version records: {}", exc)


def forget_older(version: int, path: str | None = None) -> None:
    """Drop every record below ``version``, legacy ones included: after a redo that ended clean, what is left is a
    file or server that is gone, which no redo can reach."""
    try:
        with _lock, closing(_connect(path)) as conn:
            store.delete_older(conn, _TABLE, version)
    except (sqlite3.Error, OSError) as exc:
        logger.debug("Couldn't drop voice activity results-version records: {}", exc)


def count_older(version: int, path: str | None = None) -> int | None:
    """How many records a redo could write again: below ``version``, on any server or legacy, leaving out a refusal's
    sentinel row (empty sha256), which names no blob. None when the store can't be read."""
    try:
        with _lock, closing(_connect(path)) as conn:
            return store.count_older(conn, _TABLE, version, "blob_sha256 != ''")
    except (sqlite3.Error, OSError) as exc:
        logger.debug("Voice activity results-version store unreadable: {}", exc)
        return None
