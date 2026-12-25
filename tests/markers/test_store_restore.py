"""A markers.db restored from a backup goes in at the next start, with the live one kept as a snapshot."""

import os
import sqlite3

import pytest
from loguru import logger

from media_preview_generator.markers import store as store_mod
from media_preview_generator.markers.store import (
    PRE_RESTORE_SUFFIX,
    RESTORE_PENDING_SUFFIX,
    apply_pending_restore,
    get_marker_store,
    reset_marker_store,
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

        monkeypatch.setattr(store_mod, "backup_database", boom)

        assert apply_pending_restore(db_path) is False

        assert _label(db_path) == "live"
        assert os.path.exists(db_path + RESTORE_PENDING_SUFFIX)

    def test_pending_restore_removes_stale_wal_and_shm(self, db_path):
        _make_db(db_path, "live")
        _make_db(db_path + RESTORE_PENDING_SUFFIX, "restored")
        for suffix in ("-wal", "-shm"):
            with open(db_path + suffix, "wb") as handle:
                handle.write(b"stale")

        apply_pending_restore(db_path)

        assert not os.path.exists(db_path + "-wal")
        assert not os.path.exists(db_path + "-shm")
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
        monkeypatch.setattr(store_mod, "backup_database", lambda src, dest: None)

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

        store_mod.backup_database(db_path, dest)
        live.close()

        assert _label(dest) == "in-wal"
        assert not os.path.exists(dest + ".partial")


def test_get_marker_store_opens_restored_db(tmp_path):
    reset_marker_store()
    try:
        first = get_marker_store(str(tmp_path))
        first.close()
        reset_marker_store()
        live = str(tmp_path / "markers.db")
        restored = live + RESTORE_PENDING_SUFFIX
        os.replace(live, restored)
        for suffix in ("-wal", "-shm"):
            if os.path.exists(live + suffix):
                os.remove(live + suffix)

        opened = get_marker_store(str(tmp_path))

        assert not os.path.exists(restored)
        assert os.path.exists(live)
        assert opened.db_path == live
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
