"""Schema 3 to 4: a type's answer becomes a list of spans (markers keyed by start, replaced_decisions holding JSON)."""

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
