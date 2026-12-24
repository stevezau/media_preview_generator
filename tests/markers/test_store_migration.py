"""markers.db migrations: schema steps (3 to 4 lists spans per type), the version bump, races and rollbacks."""

import os
import sqlite3
from contextlib import contextmanager
from unittest.mock import patch

import pytest

from media_preview_generator.markers import store as store_mod
from media_preview_generator.markers.decide import (
    KNOWN_PICTURES_REASON,
    KNOWN_TITLES_REASON,
    LISTED_TITLES_REASON,
    DecisionStatus,
    TypeDecision,
)
from media_preview_generator.markers.models import Marker, MarkerType
from media_preview_generator.markers.store import MarkerStore

T = MarkerType
LOCKED_AT = "2026-09-02T10:00:00+00:00"

# The two tables that changed, as schema 3 shipped them.
_V3_MARKERS = """CREATE TABLE markers (
    file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    type TEXT NOT NULL,
    start_ms INTEGER NOT NULL,
    end_ms INTEGER NOT NULL,
    decided_by TEXT NOT NULL,
    locked INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    locked_at TEXT,
    PRIMARY KEY (file_id, type))"""
_V3_REPLACED = """CREATE TABLE replaced_decisions (
    file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    type TEXT NOT NULL,
    start_ms INTEGER,
    end_ms INTEGER,
    decided_by TEXT NOT NULL DEFAULT '[]',
    duration_ms INTEGER NOT NULL,
    seen_at TEXT NOT NULL,
    PRIMARY KEY (file_id, type))"""


def _schema_3_database(path: str) -> None:
    raw = sqlite3.connect(path)
    for stmt in store_mod._SCHEMA:
        if stmt.startswith("CREATE TABLE IF NOT EXISTS markers "):
            stmt = _V3_MARKERS
        elif stmt.startswith("CREATE TABLE IF NOT EXISTS replaced_decisions "):
            stmt = _V3_REPLACED
        raw.execute(stmt)
    raw.execute("INSERT INTO meta(key, value) VALUES ('schema_version', '3')")
    raw.execute(
        "INSERT INTO files (id, canonical_path, size, mtime_ns, duration_ms, season_key, is_movie, updated_at) "
        "VALUES (1, '/m/Film.mkv', 100, 1, 600000, NULL, 1, '2026-09-01T00:00:00+00:00')"
    )
    raw.execute(
        "INSERT INTO markers VALUES (1, 'credits', 500000, 600000, '[\"user\"]', 1, '2026-09-01T00:00:00+00:00', ?)",
        (LOCKED_AT,),
    )
    raw.execute(
        "INSERT INTO markers VALUES (1, 'intro', 1000, 30000, '[\"chapters\"]', 0, '2026-09-01T00:00:00+00:00', NULL)"
    )
    raw.execute("INSERT INTO replaced_decisions VALUES (1, 'intro', 2000, 31000, '[\"chapters\"]', 600000, 'then')")
    raw.execute("INSERT INTO replaced_decisions VALUES (1, 'credits', NULL, NULL, '[]', 600000, 'then')")
    raw.commit()
    raw.close()


def test_a_v3_database_upgrades_with_every_row_lock_and_a_backup(tmp_path):
    path = str(tmp_path / "markers.db")
    _schema_3_database(path)

    store = MarkerStore(path)
    try:
        markers = store.get_markers(1)
        assert [(m.start_ms, m.end_ms, m.locked) for m in markers[T.CREDITS]] == [(500000, 600000, True)]
        assert [(m.start_ms, m.end_ms, m.locked) for m in markers[T.INTRO]] == [(1000, 30000, False)]
        assert store.locked_at(1) == {T.CREDITS: LOCKED_AT}
        held = {d.type: d for d in store.replaced_in_place(1)}
        assert held[T.INTRO].spans == ((2000, 31000),)
        assert held[T.CREDITS].spans == ()
        assert store._conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()["value"] == "4"
    finally:
        store.close()

    assert store_mod.BACKUP_SUFFIX == ".pre-v4.bak"
    backup = sqlite3.connect(path + store_mod.BACKUP_SUFFIX)
    try:
        assert backup.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == "3"
        assert "spans" not in {r[1] for r in backup.execute("PRAGMA table_info(replaced_decisions)")}
    finally:
        backup.close()


def _schema_4_database_without_original_title(path: str) -> None:
    raw = sqlite3.connect(path)
    for stmt in store_mod._SCHEMA:
        raw.execute(stmt.replace(",\n        original_title TEXT", ""))
    raw.execute("INSERT INTO meta(key, value) VALUES ('schema_version', '4')")
    raw.execute(
        "INSERT INTO files (id, canonical_path, size, mtime_ns, duration_ms, season_key, is_movie, updated_at) "
        "VALUES (1, '/m/Film.mkv', 100, 1, 600000, NULL, 1, '2026-09-01T00:00:00+00:00')"
    )
    raw.commit()
    assert "original_title" not in {r[1] for r in raw.execute("PRAGMA table_info(files)")}
    raw.close()


def _columns(store: MarkerStore) -> list[str]:
    return [r["name"] for r in store._conn.execute("PRAGMA table_info(files)")]


def test_a_v4_database_gains_the_original_title_and_keeps_its_rows(tmp_path):
    path = str(tmp_path / "markers.db")
    _schema_4_database_without_original_title(path)

    store = MarkerStore(path)
    try:
        rec = store.get_file("/m/Film.mkv")
        assert (rec.id, rec.size, rec.duration_ms, rec.is_movie, rec.original_title) == (1, 100, 600000, True, None)
        assert store._conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()["value"] == "4"
        assert store_mod.SCHEMA_VERSION == 4
    finally:
        store.close()


def test_a_database_without_the_shared_cards_gains_them_once_and_keeps_its_shares(tmp_path):
    path = str(tmp_path / "markers.db")
    raw = sqlite3.connect(path)
    for stmt in store_mod._SCHEMA:
        raw.execute(stmt.replace(",\n        card_ends TEXT", ""))
    raw.execute("INSERT INTO meta(key, value) VALUES ('schema_version', '4')")
    for i in (1, 2):
        raw.execute(
            "INSERT INTO files (id, canonical_path, size, mtime_ns, duration_ms, season_key, is_movie, updated_at) "
            "VALUES (?, ?, 100, 1, 600000, NULL, 0, '2026-09-01T00:00:00+00:00')",
            (i, f"/m/S01E0{i}.mkv"),
        )
    raw.execute(
        "INSERT INTO season_end_pictures (file_a, file_b, start_ms, end_ms, offset_ms, check_version, share) "
        "VALUES (1, 2, 0, 26000, 0, 5, 0.5)"
    )
    raw.commit()
    assert "card_ends" not in {r[1] for r in raw.execute("PRAGMA table_info(season_end_pictures)")}
    raw.close()

    MarkerStore(path).close()
    store = MarkerStore(path)
    try:
        assert store.get_end_picture(store_mod.EndPictureKey(1, 2, 0, 26_000, 0), 5) == store_mod.CachedShare(0.5, None)
    finally:
        store.close()


def test_a_database_from_before_the_flag_learns_which_intros_other_episodes_told(tmp_path):
    path = str(tmp_path / "markers.db")
    raw = sqlite3.connect(path)
    for stmt in store_mod._SCHEMA:
        raw.execute(stmt.replace("told_by_others INTEGER NOT NULL DEFAULT 0,", ""))
    raw.execute("INSERT INTO meta(key, value) VALUES ('schema_version', '4')")
    reasons = (KNOWN_TITLES_REASON, KNOWN_PICTURES_REASON, LISTED_TITLES_REASON)
    for file_id, reason in enumerate(reasons, start=1):
        raw.execute(
            "INSERT INTO files (id, canonical_path, size, mtime_ns, duration_ms, season_key, is_movie, updated_at) "
            "VALUES (?, ?, 100, 1, 600000, '/m', 0, '2026-09-01T00:00:00+00:00')",
            (file_id, f"/m/S01E0{file_id}.mkv"),
        )
        raw.execute(
            "INSERT INTO decisions (file_id, type, status, reason, settings_fingerprint, decided_at) "
            "VALUES (?, 'intro', 'decided', ?, 'f', '2026-09-01T00:00:00+00:00')",
            (file_id, f"{reason}; single source (season_audio)"),
        )
    raw.commit()
    raw.close()

    for _opened in range(2):
        store = MarkerStore(path)
        try:
            told = [store.get_decisions(file_id)[MarkerType.INTRO].told_by_others for file_id in (1, 2, 3)]
        finally:
            store.close()
        assert told == [True, True, False]


def test_opening_a_database_twice_adds_the_original_title_once(tmp_path):
    path = str(tmp_path / "markers.db")
    _schema_4_database_without_original_title(path)

    first = MarkerStore(path)
    first.close()
    second = MarkerStore(path)
    try:
        assert _columns(second).count("original_title") == 1
        assert second.get_file("/m/Film.mkv").id == 1
    finally:
        second.close()


def test_an_original_title_is_stored_and_a_listing_without_one_keeps_it(tmp_path):
    identity = store_mod.FileIdentity("/m/Film.mkv", 100, 1)
    store = MarkerStore(str(tmp_path / "markers.db"))
    try:
        first = store.upsert_file(identity, duration_ms=600000, season_key=None, is_movie=True)
        assert first.original_title is None
        named = store.upsert_file(
            identity, duration_ms=600000, season_key=None, is_movie=True, original_title="PREZIDENTKA"
        )
        assert named.original_title == "PREZIDENTKA"
        again = store.upsert_file(identity, duration_ms=600000, season_key=None, is_movie=True)
        assert again.original_title == "PREZIDENTKA"
        replaced = store.upsert_file(
            store_mod.FileIdentity("/m/Film.mkv", 200, 2), duration_ms=600000, season_key=None, is_movie=True
        )
        assert replaced.original_title == "PREZIDENTKA"
    finally:
        store.close()


def test_a_database_from_before_use_ours_only_gains_its_table(tmp_path):
    path = str(tmp_path / "markers.db")
    _schema_4_database_without_original_title(path)
    raw = sqlite3.connect(path)
    raw.execute("DROP TABLE file_use_ours")
    raw.commit()
    raw.close()

    store = MarkerStore(path)
    try:
        assert store.get_file("/m/Film.mkv").id == 1
        assert store.is_use_ours(1) is False
        store.set_use_ours(1, True)
        assert store.is_use_ours(1) is True
        assert store._conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()["value"] == "4"
    finally:
        store.close()


def test_shares_table_added_without_schema_bump(tmp_path):
    path = str(tmp_path / "markers.db")
    _schema_4_database_without_original_title(path)
    raw = sqlite3.connect(path)
    raw.execute("DROP TABLE IF EXISTS theintrodb_shares")
    raw.commit()
    raw.close()

    store = MarkerStore(path)
    try:
        assert store.share_rows(1) == {}
        assert store._conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()["value"] == "4"
    finally:
        store.close()


def _schema_4_database_without_share_identity(path: str, *, with_shares: bool = True) -> None:
    raw = sqlite3.connect(path)
    for stmt in store_mod._SCHEMA:
        if "theintrodb_shares" in stmt and not with_shares:
            continue
        for column in (
            "episode_tvdb TEXT",
            "mapping TEXT",
            "tidb_tvdb TEXT",
            "tidb_season INTEGER",
            "tidb_episode INTEGER",
        ):
            stmt = stmt.replace(f",\n        {column}", "")
        raw.execute(stmt)
    raw.execute("INSERT INTO meta(key, value) VALUES ('schema_version', '4')")
    raw.execute(
        "INSERT INTO files (id, canonical_path, size, mtime_ns, duration_ms, season_key, is_movie, updated_at) "
        "VALUES (1, '/m/Show/S01E01.mkv', 100, 1, 600000, NULL, 0, '2026-09-01T00:00:00+00:00')"
    )
    if with_shares:
        raw.execute(
            "INSERT INTO theintrodb_shares (file_id, type, status, kind, tvdb, season, episode, log_title, start_ms, "
            "end_ms, ready_at, updated_at) VALUES (1, 'intro', 'waiting', 'episode', '5', 1, 1, 'Show', 1000, 30000, "
            "'2026-09-01T00:00:00+00:00', '2026-09-01T00:00:00+00:00')"
        )
    raw.commit()
    raw.close()


def test_a_v4_db_without_share_identity_columns_gains_them_on_open(tmp_path):
    path = str(tmp_path / "markers.db")
    _schema_4_database_without_share_identity(path)
    raw = sqlite3.connect(path)
    assert "episode_tvdb" not in {r[1] for r in raw.execute("PRAGMA table_info(theintrodb_shares)")}
    raw.close()

    store = MarkerStore(path)
    try:
        columns = {r["name"] for r in store._conn.execute("PRAGMA table_info(theintrodb_shares)")}
        assert {"episode_tvdb", "mapping", "tidb_tvdb", "tidb_season", "tidb_episode"} <= columns
        row = store.share_rows(1)[MarkerType.INTRO]
        assert (row.tvdb, row.start_ms, row.episode_tvdb, row.identity_complete) == ("5", 1000, None, False)
        indexes = {r["name"] for r in store._conn.execute("PRAGMA index_list(theintrodb_shares)")}
        assert "idx_theintrodb_shares_tidb" in indexes
        assert store._conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()["value"] == "4"
    finally:
        store.close()


def test_a_v4_db_without_the_shares_table_gets_the_full_table(tmp_path):
    path = str(tmp_path / "markers.db")
    _schema_4_database_without_share_identity(path, with_shares=False)

    store = MarkerStore(path)
    try:
        columns = {r["name"] for r in store._conn.execute("PRAGMA table_info(theintrodb_shares)")}
        assert {"episode_tvdb", "mapping", "tidb_tvdb", "tidb_season", "tidb_episode"} <= columns
        indexes = {r["name"] for r in store._conn.execute("PRAGMA index_list(theintrodb_shares)")}
        assert "idx_theintrodb_shares_tidb" in indexes
    finally:
        store.close()


def test_open_refuses_a_newer_schema_version_before_any_ddl(tmp_path, monkeypatch):
    """The version check must run off sqlite_master before any DDL -- build a DB with only the
    `meta` table (never the full app schema) so a mutant that applies `_SCHEMA` before checking the
    version would leave behind tables this test can catch. Also: the connection must be closed on
    refusal (LOW), and the database must not have been switched to WAL before the check (LOW)."""
    path = str(tmp_path / "markers.db")
    raw = sqlite3.connect(path)
    raw.execute("CREATE TABLE meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)")
    raw.execute("INSERT INTO meta(key, value) VALUES ('schema_version', ?)", (str(store_mod.SCHEMA_VERSION + 1),))
    raw.commit()
    raw.close()

    captured: list[sqlite3.Connection] = []
    real_connect = store_mod.sqlite3.connect

    def spy_connect(*args, **kwargs):
        conn = real_connect(*args, **kwargs)
        captured.append(conn)
        return conn

    monkeypatch.setattr(store_mod.sqlite3, "connect", spy_connect)

    with pytest.raises(RuntimeError, match="newer version"):
        MarkerStore(path)

    assert len(captured) == 1
    with pytest.raises(sqlite3.ProgrammingError):
        captured[0].execute("SELECT 1")  # the connection was closed, not left open on the failure path

    raw = sqlite3.connect(path)
    tables = {r[0] for r in raw.execute("SELECT name FROM sqlite_master WHERE type='table'").fetchall()}
    journal_mode = raw.execute("PRAGMA journal_mode").fetchone()[0]
    raw.close()
    assert tables == {"meta"}
    assert journal_mode == "delete"  # never switched to WAL before the refusal
    assert not (tmp_path / "markers.db-wal").exists()


# The two tables schema 1 shipped, written out so the migration is tested against what an existing install really
# has -- not against today's `_SCHEMA` with its columns removed.
_V1_MARKERS = """CREATE TABLE markers (
    file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    type TEXT NOT NULL,
    start_ms INTEGER NOT NULL,
    end_ms INTEGER NOT NULL,
    decided_by TEXT NOT NULL,
    locked INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    PRIMARY KEY (file_id, type))"""
_V1_DECISIONS = """CREATE TABLE decisions (
    file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    type TEXT NOT NULL,
    status TEXT NOT NULL,
    reason TEXT NOT NULL,
    proposed_start_ms INTEGER,
    proposed_end_ms INTEGER,
    settings_fingerprint TEXT NOT NULL,
    decided_at TEXT NOT NULL,
    PRIMARY KEY (file_id, type))"""


# The tables before schema 4 keyed ``markers`` by type alone and kept one ``replaced_decisions`` marker per type.
_PRE_V4_MARKERS = """CREATE TABLE markers (
    file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    type TEXT NOT NULL,
    start_ms INTEGER NOT NULL,
    end_ms INTEGER NOT NULL,
    decided_by TEXT NOT NULL,
    locked INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    locked_at TEXT,
    PRIMARY KEY (file_id, type))"""
_PRE_V4_REPLACED = """CREATE TABLE replaced_decisions (
    file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
    type TEXT NOT NULL,
    start_ms INTEGER,
    end_ms INTEGER,
    decided_by TEXT NOT NULL DEFAULT '[]',
    duration_ms INTEGER NOT NULL,
    seen_at TEXT NOT NULL,
    PRIMARY KEY (file_id, type))"""


# `files` before schema 3 added `missing_since`.
_PRE_V3_FILES = """CREATE TABLE files (
    id INTEGER PRIMARY KEY,
    canonical_path TEXT NOT NULL UNIQUE,
    size INTEGER NOT NULL,
    mtime_ns INTEGER NOT NULL,
    duration_ms INTEGER,
    season_key TEXT,
    is_movie INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL)"""


def _schema_1_database(path, version="1"):
    """A markers.db as schema 1 left it: no `markers.locked_at`, no `decisions.decided_by`, and none of the tables
    added later without a version bump (`replaced_decisions`, `replaced_versions`)."""
    raw = sqlite3.connect(path)
    for stmt in store_mod._SCHEMA:
        if stmt.startswith(
            (
                "CREATE TABLE IF NOT EXISTS markers ",
                "CREATE TABLE IF NOT EXISTS decisions ",
                "CREATE TABLE IF NOT EXISTS replaced_decisions ",
                "CREATE TABLE IF NOT EXISTS replaced_versions ",
            )
        ):
            continue
        raw.execute(_PRE_V3_FILES if stmt.startswith("CREATE TABLE IF NOT EXISTS files ") else stmt)
    raw.execute(_V1_MARKERS)
    raw.execute(_V1_DECISIONS)
    raw.execute("INSERT INTO meta(key, value) VALUES ('schema_version', ?)", (version,))
    raw.commit()
    raw.close()


def test_open_upgrades_an_older_schema_version(tmp_path):
    path = str(tmp_path / "markers.db")
    _schema_1_database(path, version="0")  # every step of the chain runs, including the empty 0 -> 1
    s = MarkerStore(path)
    try:
        row = s._conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
        assert row["value"] == str(store_mod.SCHEMA_VERSION)
    finally:
        s.close()


def test_a_schema_1_database_gains_the_lock_and_proposal_columns_and_keeps_its_rows(tmp_path):
    """The columns added after schema 1 must reach an existing install: `_SCHEMA` is CREATE TABLE IF NOT EXISTS, so without
    `_MIGRATIONS[1]` this database keeps the schema-1 tables and every read of the new columns raises."""
    path = str(tmp_path / "markers.db")
    _schema_1_database(path)
    raw = sqlite3.connect(path)
    raw.execute(
        "INSERT INTO files (id, canonical_path, size, mtime_ns, duration_ms, season_key, is_movie, updated_at) "
        "VALUES (1, '/m/Show/S01E01.mkv', 100, 1, 600000, NULL, 0, '2026-09-01T00:00:00+00:00')"
    )
    raw.execute(
        "INSERT INTO markers (file_id, type, start_ms, end_ms, decided_by, locked, updated_at) "
        "VALUES (1, 'intro', 1000, 30000, '[\"user\"]', 1, '2026-09-01T00:00:00+00:00')"
    )
    raw.execute(
        "INSERT INTO decisions (file_id, type, status, reason, proposed_start_ms, proposed_end_ms, "
        "settings_fingerprint, decided_at) VALUES (1, 'credits', 'needs_review', 'sources disagree', 500000, 600000, "
        "'fp', '2026-09-01T00:00:00+00:00')"
    )
    raw.commit()
    raw.close()

    s = MarkerStore(path)
    try:
        version = s._conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()["value"]
        assert version == str(store_mod.SCHEMA_VERSION)
        assert s.get_locked(1) == {T.INTRO: (Marker(T.INTRO, 1000, 30000, ("user",), locked=True),)}
        assert s.locked_at(1) == {}  # a lock from before the column has no date, and that must not read as "today"
        decision = s.get_decisions(1)[T.CREDITS]
        assert (decision.proposed_start_ms, decision.proposed_end_ms) == (500000, 600000)
        assert decision.decided_by == ()  # the column's default, not a crash
        # The upgraded database still takes a new lock and a new proposal, with both new columns.
        s.save_user_markers(1, [Marker(T.CREDITS, 500_000, 600_000, ("user",))], settings_fingerprint="fp")
        assert set(s.locked_at(1)) == {T.CREDITS}
        s.save_decisions(
            1,
            {
                T.PREVIEW: TypeDecision(
                    T.PREVIEW, DecisionStatus.NO_EVIDENCE, (), Marker(T.PREVIEW, 1, 2, ("skipdb",)), "r"
                )
            },
            settings_fingerprint="fp",
        )
        assert s.get_decisions(1)[T.PREVIEW].decided_by == ("skipdb",)
    finally:
        s.close()


def test_a_schema_2_database_gains_the_missing_mark_and_keeps_its_rows(tmp_path):
    """`files.missing_since` must reach an existing install: without `_MIGRATIONS[2]` every read of a file raises."""
    path = str(tmp_path / "markers.db")
    raw = sqlite3.connect(path)
    for stmt in store_mod._SCHEMA:
        if stmt.startswith("CREATE TABLE IF NOT EXISTS markers "):
            stmt = _PRE_V4_MARKERS
        elif stmt.startswith("CREATE TABLE IF NOT EXISTS replaced_decisions "):
            stmt = _PRE_V4_REPLACED
        raw.execute(_PRE_V3_FILES if stmt.startswith("CREATE TABLE IF NOT EXISTS files ") else stmt)
    raw.execute("INSERT INTO meta(key, value) VALUES ('schema_version', '2')")
    raw.execute(
        "INSERT INTO files (id, canonical_path, size, mtime_ns, duration_ms, season_key, is_movie, updated_at) "
        "VALUES (1, '/m/Show/S01E01.mkv', 100, 1, 600000, '/m/Show', 0, '2026-09-01T00:00:00+00:00')"
    )
    raw.execute(
        "INSERT INTO decisions (file_id, type, status, reason, proposed_start_ms, proposed_end_ms, "
        "settings_fingerprint, decided_at) VALUES (1, 'credits', 'needs_review', 'sources disagree', 500000, 600000, "
        "'fp', '2026-09-01T00:00:00+00:00')"
    )
    raw.commit()
    raw.close()

    s = MarkerStore(path)
    try:
        assert s._conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()["value"] == "4"
        # The database as it was before, for a downgrade: copied once, next to it.
        backup = sqlite3.connect(path + store_mod.BACKUP_SUFFIX)
        try:
            assert backup.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == "2"
            assert backup.execute("SELECT canonical_path FROM files").fetchall() == [("/m/Show/S01E01.mkv",)]
            assert "missing_since" not in {r[1] for r in backup.execute("PRAGMA table_info(files)")}
        finally:
            backup.close()
        rec = s.get_file("/m/Show/S01E01.mkv")
        assert (rec.id, rec.size, rec.missing_since) == (1, 100, None)
        assert s.mark_missing(rec) is True
        assert s.get_file(rec.canonical_path).missing_since is not None
    finally:
        s.close()


def test_the_pre_v4_copy_is_made_once_and_never_for_a_new_or_current_database(tmp_path):
    fresh = str(tmp_path / "fresh" / "markers.db")
    MarkerStore(fresh).close()
    MarkerStore(fresh).close()  # schema 4 already
    assert not os.path.exists(fresh + store_mod.BACKUP_SUFFIX)

    path = str(tmp_path / "old" / "markers.db")
    os.makedirs(os.path.dirname(path))
    _schema_1_database(path)
    MarkerStore(path).close()
    first = os.path.getmtime(path + store_mod.BACKUP_SUFFIX)
    MarkerStore(path).close()
    assert os.path.getmtime(path + store_mod.BACKUP_SUFFIX) == first
    assert not os.path.exists(path + store_mod.BACKUP_SUFFIX + ".partial")


def _losing_the_open_race(path, winner):
    """Patch ``_tx`` so ``winner()`` runs once in the window between reading the version and BEGIN IMMEDIATE."""
    entered: list[str] = []
    real_tx = MarkerStore._tx

    @contextmanager
    def other_opens_it_first(self):
        if not entered:
            entered.append("opened")
            winner()
        with real_tx(self) as conn:
            yield conn

    return patch.object(MarkerStore, "_tx", other_opens_it_first), entered


def test_a_second_process_opening_the_same_schema_1_store_migrates_nothing(tmp_path):
    """Two app processes on one CONFIG_DIR: the loser of the race must not re-run `_MIGRATIONS[1]`.

    Its bare `ALTER TABLE markers ADD COLUMN locked_at` would raise "duplicate column name" out of
    `__init__`, so which migrations to run is decided inside the transaction, not before it.
    """
    path = str(tmp_path / "markers.db")
    _schema_1_database(path)
    patched, entered = _losing_the_open_race(path, lambda: MarkerStore(path).close())

    with patched:
        loser = MarkerStore(path)
    try:
        assert entered == ["opened"], "the race window was never entered"
        assert loser._conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()["value"] == str(
            store_mod.SCHEMA_VERSION
        )
        columns = {r[1] for r in loser._conn.execute("PRAGMA table_info(markers)").fetchall()}
        assert "locked_at" in columns  # the winner's migration stands; the loser neither repeated nor undid it
    finally:
        loser.close()


def test_losing_the_race_to_a_newer_build_is_still_refused(tmp_path):
    """The other cell of the same race: the winner was a NEWER build, not this one.

    The outer read saw a version this build supports, so only the read inside the transaction can catch
    it — without that second refusal this build would go on to operate a schema it doesn't know.
    """
    path = str(tmp_path / "markers.db")
    _schema_1_database(path)
    newer = str(store_mod.SCHEMA_VERSION + 1)

    def a_newer_build_wins():
        raw = sqlite3.connect(path)
        raw.execute("UPDATE meta SET value=? WHERE key='schema_version'", (newer,))
        raw.commit()
        raw.close()

    patched, entered = _losing_the_open_race(path, a_newer_build_wins)

    with patched, pytest.raises(RuntimeError, match=f"schema {newer}"):
        MarkerStore(path)

    assert entered == ["opened"], "the race window was never entered"
    raw = sqlite3.connect(path)
    try:
        # Refused, so nothing of this build's schema was written over the newer one.
        assert raw.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == newer
        columns = {r[1] for r in raw.execute("PRAGMA table_info(markers)").fetchall()}
        assert "locked_at" not in columns
    finally:
        raw.close()


def test_a_failed_migration_leaves_the_schema_version_where_it_was(tmp_path, monkeypatch):
    """The migration and the version write share one transaction: a half-migrated database must never record 2."""
    path = str(tmp_path / "markers.db")
    _schema_1_database(path)
    monkeypatch.setattr(
        store_mod,
        "_MIGRATIONS",
        {1: ("ALTER TABLE markers ADD COLUMN locked_at TEXT", "ALTER TABLE nope ADD COLUMN x TEXT")},
    )
    with pytest.raises(sqlite3.OperationalError):
        MarkerStore(path)
    raw = sqlite3.connect(path)
    try:
        assert raw.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == "1"
        columns = {r[1] for r in raw.execute("PRAGMA table_info(markers)").fetchall()}
        assert "locked_at" not in columns  # the first ALTER rolled back with the second
    finally:
        raw.close()


def test_migration_runs_and_bumps_version(tmp_path, monkeypatch):
    """A real ALTER TABLE migration must actually run (not just an empty-migrations bump), and
    it must run BEFORE `_SCHEMA` -- a `_SCHEMA` index on the migration's new column would fail with
    "no such column" if a mutant applied `_SCHEMA` first, so its existence proves the ordering."""
    path = str(tmp_path / "markers.db")
    raw = sqlite3.connect(path)
    for stmt in store_mod._SCHEMA:
        raw.execute(stmt)
    raw.execute("INSERT INTO meta(key, value) VALUES ('schema_version', '0')")
    raw.commit()
    raw.close()

    monkeypatch.setattr(store_mod, "_MIGRATIONS", {0: ("ALTER TABLE evidence ADD COLUMN probe TEXT",)})
    monkeypatch.setattr(
        store_mod, "_SCHEMA", (*store_mod._SCHEMA, "CREATE INDEX IF NOT EXISTS idx_probe ON evidence(probe)")
    )
    s = MarkerStore(path)
    try:
        version = s._conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()["value"]
        assert version == str(store_mod.SCHEMA_VERSION)
        cols = {c[1] for c in s._conn.execute("PRAGMA table_info(evidence)").fetchall()}
        assert "probe" in cols
        index_exists = s._conn.execute("SELECT 1 FROM sqlite_master WHERE type='index' AND name='idx_probe'").fetchone()
        assert index_exists is not None
    finally:
        s.close()


def test_migration_failure_leaves_version_and_schema_unchanged(tmp_path, monkeypatch):
    """A migration whose SECOND statement fails must roll back the first statement too, and
    leave schema_version unbumped; fixing the migration and reopening must then succeed cleanly."""
    path = str(tmp_path / "markers.db")
    raw = sqlite3.connect(path)
    for stmt in store_mod._SCHEMA:
        raw.execute(stmt)
    raw.execute("INSERT INTO meta(key, value) VALUES ('schema_version', '0')")
    raw.commit()
    raw.close()

    monkeypatch.setattr(
        store_mod,
        "_MIGRATIONS",
        {0: ("ALTER TABLE evidence ADD COLUMN probe TEXT", "THIS IS NOT VALID SQL")},
    )
    with pytest.raises(sqlite3.OperationalError):
        MarkerStore(path)

    raw = sqlite3.connect(path)
    version = raw.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0]
    cols = {c[1] for c in raw.execute("PRAGMA table_info(evidence)").fetchall()}
    raw.close()
    assert version == "0"
    assert "probe" not in cols

    monkeypatch.setattr(store_mod, "_MIGRATIONS", {0: ("ALTER TABLE evidence ADD COLUMN probe TEXT",)})
    s = MarkerStore(path)
    try:
        row = s._conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
        assert row["value"] == str(store_mod.SCHEMA_VERSION)
        cols2 = {c[1] for c in s._conn.execute("PRAGMA table_info(evidence)").fetchall()}
        assert "probe" in cols2
    finally:
        s.close()
