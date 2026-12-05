"""Schema 3 to 4: a type's answer becomes a list of spans (markers keyed by start, replaced_decisions holding JSON).
Schema 4 to 5: ``files.original_title``."""

import sqlite3

from media_preview_generator.markers import store as store_mod
from media_preview_generator.markers.models import MarkerType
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
# ``files`` as schemas 3 and 4 shipped it, without ``original_title``.
_PRE_V5_FILES = """CREATE TABLE IF NOT EXISTS files (
    id INTEGER PRIMARY KEY,
    canonical_path TEXT NOT NULL UNIQUE,
    size INTEGER NOT NULL,
    mtime_ns INTEGER NOT NULL,
    duration_ms INTEGER,
    season_key TEXT,
    is_movie INTEGER NOT NULL DEFAULT 0,
    updated_at TEXT NOT NULL,
    missing_since TEXT)"""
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
        elif stmt.startswith("CREATE TABLE IF NOT EXISTS files "):
            stmt = _PRE_V5_FILES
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
        assert store._conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()["value"] == "5"
    finally:
        store.close()

    assert store_mod.BACKUP_SUFFIX == ".pre-v4.bak"
    backup = sqlite3.connect(path + store_mod.BACKUP_SUFFIX)
    try:
        assert backup.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()[0] == "3"
        assert "spans" not in {r[1] for r in backup.execute("PRAGMA table_info(replaced_decisions)")}
    finally:
        backup.close()


def test_a_v4_database_gains_the_original_title_and_keeps_its_rows(tmp_path):
    path = str(tmp_path / "markers.db")
    raw = sqlite3.connect(path)
    for stmt in store_mod._SCHEMA:
        raw.execute(_PRE_V5_FILES if stmt.startswith("CREATE TABLE IF NOT EXISTS files ") else stmt)
    raw.execute("INSERT INTO meta(key, value) VALUES ('schema_version', '4')")
    raw.execute(
        "INSERT INTO files (id, canonical_path, size, mtime_ns, duration_ms, season_key, is_movie, updated_at) "
        "VALUES (1, '/m/Film.mkv', 100, 1, 600000, NULL, 1, '2026-09-01T00:00:00+00:00')"
    )
    raw.commit()
    raw.close()

    store = MarkerStore(path)
    try:
        rec = store.get_file("/m/Film.mkv")
        assert (rec.id, rec.size, rec.duration_ms, rec.is_movie, rec.original_title) == (1, 100, 600000, True, None)
        assert store._conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()["value"] == "5"
    finally:
        store.close()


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
