"""sqlite_maintenance: the read-only open and the missing-column helper."""

from __future__ import annotations

import sqlite3
from contextlib import closing

import pytest

from media_preview_generator import sqlite_maintenance


def test_a_read_only_open_refuses_writes_and_never_creates_the_file(tmp_path):
    path = tmp_path / "a b#c?.db"  # characters a file: URI would read as its own
    with pytest.raises(sqlite3.Error):
        sqlite_maintenance.open_readonly(str(path))
    assert not path.exists()
    with closing(sqlite3.connect(path)) as conn:
        conn.execute("CREATE TABLE t (a TEXT)")
    with closing(sqlite_maintenance.open_readonly(str(path))) as conn:
        assert conn.execute("SELECT COUNT(*) FROM t").fetchone() == (0,)
        with pytest.raises(sqlite3.OperationalError, match="readonly"):
            conn.execute("INSERT INTO t VALUES ('x')")


def test_only_the_missing_columns_are_added(tmp_path):
    with closing(sqlite3.connect(tmp_path / "a.db")) as conn:
        conn.execute("CREATE TABLE t (a TEXT)")
        columns = {"a": "TEXT", "b": "TEXT NOT NULL DEFAULT 'y'"}
        assert sqlite_maintenance.add_missing_columns(conn, "t", columns) == {"b"}
        assert sqlite_maintenance.add_missing_columns(conn, "t", columns) == frozenset()
        conn.execute("INSERT INTO t (a) VALUES ('x')")
        assert conn.execute("SELECT a, b FROM t").fetchall() == [("x", "y")]
