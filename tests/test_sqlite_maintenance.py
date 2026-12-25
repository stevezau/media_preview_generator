"""The read-only open and the missing-column helper; a damaged cache is set aside, an unavailable one is left alone."""

from __future__ import annotations

import sqlite3
from contextlib import closing

import pytest

from media_preview_generator import sqlite_maintenance
from media_preview_generator.sqlite_maintenance import set_aside_if_corrupt

_GARBAGE = b"this is not a database, " * 200


def test_a_garbage_file_is_renamed_with_its_contents_kept(tmp_path, loguru_caplog):
    db = tmp_path / "cache.db"
    db.write_bytes(_GARBAGE)

    set_aside_if_corrupt(str(db), "Cache DB")

    (kept,) = tmp_path.iterdir()
    assert kept.name.startswith("cache.db.corrupt-")
    assert kept.read_bytes() == _GARBAGE
    assert "Cache DB" in loguru_caplog.text


def test_the_write_ahead_log_moves_with_a_damaged_file(tmp_path, monkeypatch):
    """A new database must not replay the old one's log."""
    monkeypatch.setattr(sqlite_maintenance, "_is_damaged", lambda db_path: True)
    for name in ("cache.db", "cache.db-wal", "cache.db-shm"):
        (tmp_path / name).write_bytes(name.encode())

    set_aside_if_corrupt(str(tmp_path / "cache.db"), "Cache DB")

    kept = {path.name: path.read_bytes() for path in tmp_path.iterdir()}
    stamped = min(kept, key=len)
    assert stamped.startswith("cache.db.corrupt-")
    assert kept == {stamped: b"cache.db", f"{stamped}-wal": b"cache.db-wal", f"{stamped}-shm": b"cache.db-shm"}


def test_a_healthy_file_and_a_missing_one_are_left_alone(tmp_path):
    db = tmp_path / "cache.db"
    with sqlite3.connect(db) as conn:
        conn.execute("CREATE TABLE t (x)")
    before = db.read_bytes()

    set_aside_if_corrupt(str(db), "Cache DB")
    set_aside_if_corrupt(str(tmp_path / "none.db"), "Cache DB")

    assert [path.name for path in tmp_path.iterdir()] == ["cache.db"]
    assert db.read_bytes() == before


def test_a_locked_file_stays(tmp_path, monkeypatch):
    """A lock is an ``OperationalError``, a subclass of the error a damaged file raises."""
    monkeypatch.setattr(sqlite_maintenance, "_BUSY_TIMEOUT_S", 0.05)
    db = tmp_path / "cache.db"
    holder = sqlite3.connect(db, isolation_level=None)
    holder.execute("CREATE TABLE t (x)")
    holder.execute("BEGIN EXCLUSIVE")
    try:
        with pytest.raises(sqlite3.OperationalError):
            sqlite3.connect(db, timeout=0.05).execute("PRAGMA quick_check(1)")

        set_aside_if_corrupt(str(db), "Cache DB")
    finally:
        holder.close()

    assert [path.name for path in tmp_path.iterdir()] == ["cache.db"]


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
