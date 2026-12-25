"""What several SQLite files share: a read-only open, adding the columns an older file lacks, and keeping the file
from growing without bound (incremental auto-vacuum and WAL truncation)."""

from __future__ import annotations

import os
import sqlite3
import urllib.parse
from collections.abc import Mapping

from loguru import logger

READ_TIMEOUT_S = 5.0


def open_readonly(path: str, *, immutable: bool = False) -> sqlite3.Connection:
    """Open a database so that nothing can write to it or upgrade a lock on it.

    Args:
        path: The database file; a missing one isn't created.
        immutable: Only for a file nothing writes: no lock is taken and no ``-wal`` or ``-shm`` file is made beside it.

    Raises:
        sqlite3.Error: The file can't be opened.
    """
    uri = f"file:{urllib.parse.quote(os.path.abspath(path))}?mode=ro{'&immutable=1' if immutable else ''}"
    return sqlite3.connect(uri, uri=True, timeout=READ_TIMEOUT_S)


def add_missing_columns(conn: sqlite3.Connection, table: str, columns: Mapping[str, str]) -> frozenset[str]:
    """Give a table made by an older release the columns it lacks.

    Table, column and declaration are constants of the caller, never user data.

    Args:
        conn: An open connection; the caller owns any transaction.
        table: The table.
        columns: Column name to its declaration (``TEXT NOT NULL DEFAULT ''``).

    Returns:
        The names of the columns added.
    """
    present = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}  # noqa: S608
    missing = {name: declaration for name, declaration in columns.items() if name not in present}
    for name, declaration in missing.items():
        conn.execute(f"ALTER TABLE {table} ADD COLUMN {name} {declaration}")
    return frozenset(missing)


def ensure_incremental_autovacuum(conn: sqlite3.Connection, label: str) -> None:
    """Enable SQLite incremental auto-vacuum, compacting an existing DB on first upgrade.

    Without auto_vacuum the .db file grows monotonically: deleted rows leave freelist pages that are reused for
    future inserts but never returned to the OS. ``auto_vacuum=INCREMENTAL`` is sticky per-database and only takes
    effect on an *existing* DB after a full ``VACUUM``. So a DB still at the default ``NONE`` is flipped to
    INCREMENTAL and vacuumed once; afterwards :func:`reclaim_space` returns freelist pages cheaply.

    Args:
        conn: Open connection with no transaction in progress (VACUUM cannot run inside one).
        label: Human name of the database for log lines (``"Jobs DB"``).
    """
    try:
        current = conn.execute("PRAGMA auto_vacuum").fetchone()
        mode = int(current[0]) if current else 0
    except Exception as exc:
        logger.debug("Could not read auto_vacuum PRAGMA of {}: {}", label, exc)
        return
    if mode == 2:
        return
    try:
        # Checkpoint first so pending WAL pages land in the main file: VACUUM rewrites it, and a large WAL backlog
        # would otherwise stay stranded until the next WAL rotation.
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        conn.execute("PRAGMA auto_vacuum=INCREMENTAL")
        conn.execute("VACUUM")
        conn.execute("PRAGMA wal_checkpoint(TRUNCATE)")
        logger.debug("{}: auto_vacuum set to INCREMENTAL and compacted", label)
    except Exception as exc:
        logger.warning(
            "Could not enable incremental auto_vacuum on {} ({}); "
            "the file may grow monotonically until a manual VACUUM. "
            "This is non-fatal: persistence still works.",
            label,
            exc,
        )


def reclaim_space(conn: sqlite3.Connection, label: str) -> None:
    """Return freelist pages to the OS and truncate the WAL after a bulk delete; best effort.

    Args:
        conn: Open connection with no transaction in progress.
        label: Human name of the database for log lines.
    """
    try:
        # The pragma frees one page per row it yields, so it only finishes once every row is fetched.
        conn.execute("PRAGMA incremental_vacuum").fetchall()
        busy = conn.execute("PRAGMA wal_checkpoint(TRUNCATE)").fetchone()[0]
    except Exception as exc:
        logger.debug("Space reclaim on {} failed: {}", label, exc)
        return
    if busy:
        # A reader on another connection held the WAL past the busy timeout. Automatic checkpoints never truncate,
        # so the WAL stays at its size until the next call here.
        logger.debug("Space reclaim on {}: WAL not truncated, a reader still holds it", label)
