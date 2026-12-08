"""results_versions.store: the SQL both record stores share, for any table and key columns."""

from __future__ import annotations

import sqlite3
from contextlib import closing

import pytest

from media_preview_generator.results_versions import store

SCHEMA = "CREATE TABLE IF NOT EXISTS t (a TEXT NOT NULL, b INTEGER NOT NULL, results_version INTEGER NOT NULL, PRIMARY KEY (a, b))"


@pytest.fixture
def conn(tmp_path):
    with closing(store.connect(str(tmp_path / "x.db"), "t", SCHEMA)) as c:
        c.executemany("INSERT INTO t VALUES (?, ?, ?)", [("x", 1, 1), ("x", 2, 2), ("y", 1, 1)])
        c.commit()
        yield c


def test_count_older_takes_an_extra_condition(conn):
    assert store.count_older(conn, "t", 2) == 2
    assert store.count_older(conn, "t", 2, "a = 'x'") == 1


def test_delete_older(conn):
    store.delete_older(conn, "t", 2)
    assert conn.execute("SELECT a, b FROM t").fetchall() == [("x", 2)]


def test_delete_keys_matches_every_key_column(conn):
    store.delete_keys(conn, "t", ("a", "b"), [("x", 1)])
    assert conn.execute("SELECT a, b FROM t ORDER BY a, b").fetchall() == [("x", 2), ("y", 1)]


def test_a_failed_migration_leaves_no_half_made_table(tmp_path):
    path = str(tmp_path / "x.db")
    with closing(sqlite3.connect(path)) as c:
        c.execute("CREATE TABLE old (a TEXT)")
        c.commit()
    with pytest.raises(sqlite3.Error):
        store.connect(path, "t", SCHEMA, legacy_table="old", copy_sql="INSERT INTO t SELECT nope FROM old")
    with closing(sqlite3.connect(path)) as c:
        assert c.execute("SELECT name FROM sqlite_master WHERE name = 't'").fetchall() == []
