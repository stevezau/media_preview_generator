"""The SQL every results-version record store shares: opening (and migrating) a table, counting and dropping rows.

Each feature keeps its own module (``loudness.measured``, ``voice.written``), its own lock and its own log wording,
because its value columns differ. Table and column names passed here are constants in those modules, never user data,
so they are formatted into the statements; values are always bound.

A column added to one of these tables must be nullable or have a default: the writes name their columns, so a
rolled-back release leaves the new one out and fails on a NOT NULL one.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Iterable, Sequence

TIMEOUT_S = 30


def _has_table(conn: sqlite3.Connection, table: str) -> bool:
    row = conn.execute("SELECT 1 FROM sqlite_master WHERE type = 'table' AND name = ?", (table,)).fetchone()
    return row is not None


def connect(
    path: str,
    table: str,
    schema: str,
    *,
    migrate_from: tuple[str, str] | None = None,
) -> sqlite3.Connection:
    """Open the store, creating ``table`` and, the first time, copying the rows of the table it replaces.

    The copy runs once, inside one ``BEGIN IMMEDIATE`` that re-checks for the table after taking the write lock, so
    two connections racing on first creation copy each row once. The legacy table is never altered or dropped, so a
    rolled-back release keeps working on it, and a re-upgrade doesn't copy again because ``table`` already exists.

    Args:
        path: The database file.
        table: The table the feature reads and writes.
        schema: ``CREATE TABLE IF NOT EXISTS`` for ``table``.
        migrate_from: ``(legacy table, copy SQL)``: the table ``table`` replaces and an
            ``INSERT INTO <table> SELECT ... FROM <legacy table>``, run once with ``table``'s creation when the
            legacy table exists.

    Returns:
        The open connection.

    Raises:
        sqlite3.Error: The file can't be opened, created or migrated; nothing is half-made.
    """
    conn = sqlite3.connect(path, timeout=TIMEOUT_S)
    try:
        if _has_table(conn, table):
            return conn
        if migrate_from is None:
            conn.execute(schema)
            return conn
        legacy_table, copy_sql = migrate_from
        conn.execute("BEGIN IMMEDIATE")
        try:
            if not _has_table(conn, table):
                conn.execute(schema)
                if _has_table(conn, legacy_table):
                    conn.execute(copy_sql)
            conn.commit()
        except BaseException:
            conn.rollback()
            raise
        return conn
    except BaseException:
        conn.close()
        raise


def delete_older(conn: sqlite3.Connection, table: str, version: int) -> None:
    """Drop every row of ``table`` below ``version``, whichever server or key it has."""
    conn.execute(f"DELETE FROM {table} WHERE results_version < ?", (version,))  # noqa: S608
    conn.commit()


def count_older(conn: sqlite3.Connection, table: str, version: int, extra_where: str = "") -> int:
    """How many rows of ``table`` are below ``version``, optionally also matching ``extra_where`` (a constant)."""
    where = f"results_version < ?{f' AND {extra_where}' if extra_where else ''}"
    row = conn.execute(f"SELECT COUNT(*) FROM {table} WHERE {where}", (version,)).fetchone()  # noqa: S608
    return int(row[0])


def delete_keys(conn: sqlite3.Connection, table: str, key_cols: Sequence[str], keys: Iterable[Sequence]) -> None:
    """Drop the rows of ``table`` whose ``key_cols`` equal each of ``keys``; nothing else."""
    where = " AND ".join(f"{col} = ?" for col in key_cols)
    conn.executemany(f"DELETE FROM {table} WHERE {where}", [tuple(key) for key in keys])  # noqa: S608
    conn.commit()
