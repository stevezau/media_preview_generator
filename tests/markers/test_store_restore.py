"""A markers.db restored from a backup goes in at the next start, with the live one kept as a snapshot."""

import os
import shutil
import sqlite3

import pytest
from loguru import logger

from media_preview_generator.markers import store_schema
from media_preview_generator.markers.models import FileIdentity
from media_preview_generator.markers.store import get_marker_store, reset_marker_store
from media_preview_generator.markers.store_schema import (
    PRE_RESTORE_SUFFIX,
    RESTORE_PENDING_SUFFIX,
    apply_pending_restore,
)


def _make_db(path: str, label: str) -> None:
    conn = sqlite3.connect(path)
    conn.execute("CREATE TABLE IF NOT EXISTS probe(label TEXT)")
    conn.execute("INSERT INTO probe VALUES (?)", (label,))
    conn.commit()
    conn.close()


def _label(path: str) -> str:
    conn = sqlite3.connect(path)
    try:
        return conn.execute("SELECT label FROM probe").fetchone()[0]
    finally:
        conn.close()


def _leave_wal_of_another_database(db_path: str, other: str) -> None:
    """Put another database's live ``-wal`` and ``-shm`` beside ``db_path``, as a process that died would leave them."""
    conn = sqlite3.connect(other)
    try:
        conn.execute("PRAGMA journal_mode=WAL")
        conn.execute("CREATE TABLE other(label TEXT)")
        conn.commit()
        # Copied while the connection is open: closing it would checkpoint and delete them.
        for suffix in ("-wal", "-shm"):
            shutil.copyfile(other + suffix, db_path + suffix)
    finally:
        conn.close()


@pytest.fixture
def db_path(tmp_path) -> str:
    return str(tmp_path / "markers.db")


class TestApplyPendingRestore:
    def test_no_pending_restore_returns_false(self, db_path):
        _make_db(db_path, "live")

        assert apply_pending_restore(db_path) is False
        assert _label(db_path) == "live"

    def test_pending_restore_swaps_and_snapshots_when_live_exists(self, db_path):
        _make_db(db_path, "live")
        _make_db(db_path + RESTORE_PENDING_SUFFIX, "restored")

        assert apply_pending_restore(db_path) is True

        assert _label(db_path) == "restored"
        assert _label(db_path + PRE_RESTORE_SUFFIX) == "live"
        assert not os.path.exists(db_path + RESTORE_PENDING_SUFFIX)

    def test_pending_restore_moves_in_when_no_live_db(self, db_path):
        _make_db(db_path + RESTORE_PENDING_SUFFIX, "restored")

        assert apply_pending_restore(db_path) is True

        assert _label(db_path) == "restored"
        assert not os.path.exists(db_path + PRE_RESTORE_SUFFIX)

    def test_pending_restore_keeps_live_when_snapshot_fails(self, db_path, monkeypatch):
        _make_db(db_path, "live")
        _make_db(db_path + RESTORE_PENDING_SUFFIX, "restored")

        def boom(src: str, dest: str) -> None:
            raise OSError("disk full")

        monkeypatch.setattr(store_schema, "backup_database", boom)

        assert apply_pending_restore(db_path) is False

        assert _label(db_path) == "live"
        assert os.path.exists(db_path + RESTORE_PENDING_SUFFIX)

    @pytest.mark.parametrize("live", [False, True], ids=["no-live-db", "live-db"])
    def test_pending_restore_removes_the_old_wal_and_shm(self, db_path, tmp_path, monkeypatch, live):
        if live:
            _make_db(db_path, "live")
            # The real snapshot opens the live database and SQLite then drops its WAL itself.
            monkeypatch.setattr(store_schema, "backup_database", lambda src, dest: None)
        _make_db(db_path + RESTORE_PENDING_SUFFIX, "restored")
        _leave_wal_of_another_database(db_path, str(tmp_path / "other.db"))

        assert apply_pending_restore(db_path) is True

        # Checked before anything opens the database: opening it would recover or reset these files.
        for suffix in ("-wal", "-shm", ".pre-restore-wal", ".pre-restore-shm"):
            assert not os.path.exists(db_path + suffix)
        assert _label(db_path) == "restored"

    def test_failed_swap_puts_wal_and_shm_back_and_keeps_pending(self, db_path, monkeypatch):
        _make_db(db_path, "live")
        _make_db(db_path + RESTORE_PENDING_SUFFIX, "restored")
        for suffix in ("-wal", "-shm"):
            with open(db_path + suffix, "wb") as handle:
                handle.write(b"live-" + suffix.encode())
        real_replace = os.replace

        def fail_for_pending(src, dst):
            if str(src).endswith(RESTORE_PENDING_SUFFIX):
                raise OSError("read-only")
            return real_replace(src, dst)

        monkeypatch.setattr(os, "replace", fail_for_pending)
        # The snapshot would open the placeholder WAL files above and reset them; only the swap is under test.
        monkeypatch.setattr(store_schema, "backup_database", lambda src, dest: None)

        assert apply_pending_restore(db_path) is False

        for suffix in ("-wal", "-shm"):
            with open(db_path + suffix, "rb") as handle:
                assert handle.read() == b"live-" + suffix.encode()
        assert os.path.exists(db_path + RESTORE_PENDING_SUFFIX)
        assert _label(db_path) == "live"


class TestBackupDatabase:
    def test_copy_holds_rows_still_in_the_wal_and_leaves_no_partial(self, db_path, tmp_path):
        live = sqlite3.connect(db_path)
        live.execute("PRAGMA journal_mode=WAL")
        live.execute("CREATE TABLE probe(label TEXT)")
        live.execute("INSERT INTO probe VALUES ('in-wal')")
        live.commit()
        dest = str(tmp_path / "copy.db")

        store_schema.backup_database(db_path, dest)
        live.close()

        assert _label(dest) == "in-wal"
        assert not os.path.exists(dest + ".partial")


def _store_with_file(monkeypatch, config_dir, path: str) -> None:
    monkeypatch.setenv("CONFIG_DIR", str(config_dir))
    store = get_marker_store()
    store.upsert_file(FileIdentity(path, 1, 1), duration_ms=1_000, season_key=None, is_movie=True)
    reset_marker_store()


def test_get_marker_store_puts_the_restore_in_before_it_opens(tmp_path, monkeypatch):
    live = str(tmp_path / "markers.db")
    reset_marker_store()
    try:
        _store_with_file(monkeypatch, tmp_path / "backup", "/m/restored.mkv")
        _store_with_file(monkeypatch, tmp_path, "/m/live.mkv")
        os.replace(tmp_path / "backup" / "markers.db", live + RESTORE_PENDING_SUFFIX)

        opened = get_marker_store()
        opened.upsert_file(FileIdentity("/m/new.mkv", 1, 1), duration_ms=1_000, season_key=None, is_movie=True)

        # Read the file on disk: a store opened before the swap keeps writing to the replaced database.
        conn = sqlite3.connect(live)
        try:
            paths = {row[0] for row in conn.execute("SELECT canonical_path FROM files")}
        finally:
            conn.close()
        assert paths == {"/m/restored.mkv", "/m/new.mkv"}
        assert not os.path.exists(live + RESTORE_PENDING_SUFFIX)
    finally:
        reset_marker_store()


@pytest.mark.parametrize("live", [True, False])
def test_the_restore_log_names_the_snapshot_only_when_one_was_made(db_path, live):
    if live:
        _make_db(db_path, "live")
    _make_db(db_path + RESTORE_PENDING_SUFFIX, "restored")
    lines: list[str] = []
    sink = logger.add(lines.append, level="INFO", format="{message}")
    try:
        assert apply_pending_restore(db_path) is True
    finally:
        logger.remove(sink)

    said = "".join(lines)
    assert "Restored markers.db from a backup" in said
    assert ("the previous one is kept as" in said) is live
    assert ("markers.db.pre-restore.bak" in said) is live
