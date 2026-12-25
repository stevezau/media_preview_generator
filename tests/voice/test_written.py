"""voice.written: the results version of each blob this app wrote, per server."""

from __future__ import annotations

import sqlite3
import threading
from contextlib import closing

import pytest

from media_preview_generator.results_versions import registry
from media_preview_generator.voice import written


@pytest.fixture
def store(tmp_path, monkeypatch):
    monkeypatch.setattr(registry, "VOICE_VERSION", 1)  # the tests bump it to make a record older
    return str(tmp_path / "voice.db")


def _old_store(path: str, rows: list[tuple[str, int, str, str]]) -> None:
    """A voice.db as the release before the per-server table left it."""
    with closing(sqlite3.connect(path)) as conn:
        conn.execute(
            "CREATE TABLE written_parts (part_hash TEXT PRIMARY KEY, results_version INTEGER NOT NULL, "
            "blob_sha256 TEXT NOT NULL, recorded_at TEXT NOT NULL)"
        )
        conn.executemany("INSERT INTO written_parts VALUES (?, ?, ?, ?)", rows)
        conn.commit()


def _tables(path: str) -> set[str]:
    with closing(sqlite3.connect(path)) as conn:
        return {row[0] for row in conn.execute("SELECT name FROM sqlite_master WHERE type = 'table'")}


def test_record_and_read(store):
    assert written.record("plex1", "hash-a", "sha-a", store) is True
    assert written.read_records(store) == {("plex1", "hash-a"): (registry.VOICE_VERSION, "sha-a")}


def test_a_part_without_a_hash_is_not_recorded(store):
    assert written.record("plex1", None, "sha", store) is False
    assert written.read_records(store) == {}


def test_a_newer_write_replaces_the_record(store, monkeypatch):
    written.record("plex1", "hash-a", "sha-1", store)
    monkeypatch.setattr(registry, "VOICE_VERSION", 2)
    written.record("plex1", "hash-a", "sha-2", store)
    assert written.read_records(store) == {("plex1", "hash-a"): (2, "sha-2")}


def test_records_are_per_server(store, monkeypatch):
    written.record("plex1", "hash-a", "sha-a1", store)
    monkeypatch.setattr(registry, "VOICE_VERSION", 2)
    written.record("plex2", "hash-a", "sha-a2", store)
    assert written.read_records(store) == {
        ("plex1", "hash-a"): (1, "sha-a1"),
        ("plex2", "hash-a"): (2, "sha-a2"),
    }


def test_forget_for_one_server_keeps_the_other_servers_record(store):
    written.record("plex1", "hash-a", "sha-a1", store)
    written.record("plex2", "hash-a", "sha-a2", store)
    written.record("", "hash-a", "sha-legacy", store)
    written.forget("plex1", ["hash-a"], store)
    assert set(written.read_records(store)) == {("plex2", "hash-a"), ("", "hash-a")}


def test_forget_only_touches_the_named_parts(store):
    written.record("plex1", "a", "x", store)
    written.record("plex1", "b", "y", store)
    written.forget("plex1", ["a"], store)
    assert set(written.read_records(store)) == {("plex1", "b")}


def test_count_and_forget_older_cover_every_server_and_legacy(store, monkeypatch):
    written.record("plex1", "old1", "sha", store)
    written.record("plex2", "old2", "sha", store)
    written.record("", "old3", "sha", store)
    monkeypatch.setattr(registry, "VOICE_VERSION", 2)
    written.record("plex1", "new", "sha", store)
    assert written.count_older(2, store) == 3
    written.forget_older(2, store)
    assert written.count_older(2, store) == 0
    assert set(written.read_records(store)) == {("plex1", "new")}


def test_sentinel_rows_are_not_counted_as_older(store, monkeypatch):
    """A refusal's sentinel row (empty sha256) names no blob, so a redo has nothing to write again for it."""
    written.record("plex1", "real", "sha", store)
    written.record("", "legacy", "sha", store)
    written.record("plex1", "refused", "", store)
    written.record("plex2", "refused2", "", store)
    monkeypatch.setattr(registry, "VOICE_VERSION", 2)
    assert written.count_older(2, store) == 2
    written.forget_older(2, store)  # still drops every row
    assert written.read_records(store) == {}


def test_old_schema_rows_become_legacy_rows(store):
    _old_store(store, [("h1", 1, "sha-1", "t1"), ("h2", 2, "sha-2", "t2")])
    assert written.read_records(store) == {("", "h1"): (1, "sha-1"), ("", "h2"): (2, "sha-2")}
    assert written.count_older(2, store) == 1


def test_migration_runs_once_and_leaves_old_table(store):
    _old_store(store, [("h1", 1, "sha-1", "t1")])
    written.read_records(store)
    written.forget("", ["h1"], store)  # gone from the new table
    assert written.read_records(store) == {}  # a second connect does not copy it back
    with closing(sqlite3.connect(store)) as conn:
        assert conn.execute("SELECT part_hash, results_version, blob_sha256 FROM written_parts").fetchall() == [
            ("h1", 1, "sha-1")
        ]
        assert [row[1] for row in conn.execute("PRAGMA table_info(written_parts)")] == [
            "part_hash",
            "results_version",
            "blob_sha256",
            "recorded_at",
        ]
    assert {"written_parts", "written_by_server"} <= _tables(store)


def test_a_fresh_store_has_no_old_table(store):
    written.read_records(store)
    assert _tables(store) == {"written_by_server"}


def test_two_connections_racing_on_first_creation_copy_each_row_once(store):
    _old_store(store, [(f"h{i}", 1, f"sha-{i}", "t") for i in range(200)])
    barrier = threading.Barrier(4)
    errors: list[BaseException] = []

    def connect() -> None:
        try:
            barrier.wait()
            with closing(written._connect(store)) as conn:
                assert conn.execute("SELECT COUNT(*) FROM written_by_server").fetchone()[0] == 200
        except BaseException as exc:  # noqa: BLE001 - surfaced below
            errors.append(exc)

    threads = [threading.Thread(target=connect) for _ in range(4)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
    assert len(written.read_records(store)) == 200


def test_the_loser_of_a_creation_race_does_not_copy_again(store, monkeypatch):
    """Both connections saw no table before taking the write lock; the second must re-check inside it."""
    from media_preview_generator.results_versions import store as results_store

    _old_store(store, [("h1", 1, "sha-1", "t1")])
    real, seen = results_store._has_table, set()

    def blind_first_look(conn, table):
        if table == "written_by_server" and id(conn) not in seen:
            seen.add(id(conn))
            return False
        return real(conn, table)

    monkeypatch.setattr(results_store, "_has_table", blind_first_look)
    for _ in range(2):
        with closing(written._connect(store)) as conn:
            assert conn.execute("SELECT COUNT(*) FROM written_by_server").fetchone()[0] == 1
    assert len(seen) == 2


def test_an_unreadable_store_reads_as_none(tmp_path):
    folder = tmp_path / "is-a-folder"
    folder.mkdir()
    assert written.read_records(str(folder)) is None
    assert written.count_older(2, str(folder)) is None
    assert written.record("plex1", "a", "x", str(folder)) is False


def test_the_store_is_voice_db_in_the_config_dir(tmp_path, monkeypatch):
    monkeypatch.setenv("CONFIG_DIR", str(tmp_path))
    assert written.db_path() == str(tmp_path / "voice.db")
