"""The reader/writer lock on Plex's database file, and the 60 s trust of a READY local check for reads."""

from __future__ import annotations

import sqlite3
import threading
import time
from unittest.mock import MagicMock

import pytest

from media_preview_generator.markers.publishers import base
from media_preview_generator.markers.publishers.base import (
    Capability,
    CapabilityReport,
    DatabaseBusyError,
    PublishError,
    cancellable_waits,
)
from media_preview_generator.markers.settings import ServerMarkersSettings
from media_preview_generator.plex_db import database, locks
from media_preview_generator.plex_db import errors as errors_mod
from media_preview_generator.plex_db.locks import holding_db_lock
from tests.helpers.waiting import wait_for
from tests.markers.plex_db_fixture import _publisher

READY = CapabilityReport(Capability.READY, "", {})


def _in_thread(fn):
    """Run ``fn`` on a thread; returns (thread, errors)."""
    errors: list[BaseException] = []

    def run():
        try:
            fn()
        except BaseException as exc:
            errors.append(exc)

    thread = threading.Thread(target=run)
    thread.start()
    return thread, errors


def _contend(db: str, seconds: float, *, shared: bool = False) -> list[BaseException]:
    """Try to take ``db``'s lock from another thread (one thread can't contend with itself); returns its errors."""

    def take():
        with holding_db_lock(db, _deadline(seconds), shared=shared):
            pass

    thread, errors = _in_thread(take)
    thread.join(5)
    return errors


def _deadline(seconds: float) -> float:
    return time.monotonic() + seconds


class TestReadersShare:
    def test_two_read_connections_are_open_at_once(self, tmp_path):
        db = str(tmp_path / "plex.db")
        both_in, release = threading.Barrier(3, timeout=5), threading.Event()

        def reader():
            with holding_db_lock(db, _deadline(5), shared=True):
                both_in.wait()
                release.wait(5)

        first, first_errors = _in_thread(reader)
        second, second_errors = _in_thread(reader)
        try:
            both_in.wait()
            assert locks.db_lock(db).locked()
        finally:
            release.set()
            first.join(5)
            second.join(5)
        assert first_errors == second_errors == []
        assert not locks.db_lock(db).locked()

    @pytest.mark.parametrize("outer_shared, inner_shared", [(True, True), (True, False), (False, True), (False, False)])
    def test_nesting_on_one_database_raises_instead_of_deadlocking(self, tmp_path, outer_shared, inner_shared):
        db = str(tmp_path / "plex.db")
        with holding_db_lock(db, _deadline(1), shared=outer_shared):
            with pytest.raises(RuntimeError, match="already holds"):
                with holding_db_lock(db, _deadline(1), shared=inner_shared):
                    pass
        with holding_db_lock(db, _deadline(1)):
            pass

    def test_an_exclusive_holder_excludes_readers_with_the_same_error_as_before(self, tmp_path):
        db = str(tmp_path / "plex.db")
        with holding_db_lock(db, _deadline(5)):
            (error,) = _contend(db, 0.2, shared=True)
        assert isinstance(error, DatabaseBusyError)
        assert "Another task is still using this Plex database" in str(error)
        assert error.state is Capability.UNREACHABLE

    def test_a_reader_excludes_an_exclusive_holder(self, tmp_path):
        db = str(tmp_path / "plex.db")
        with holding_db_lock(db, _deadline(5), shared=True):
            (error,) = _contend(db, 0.2)
        assert isinstance(error, DatabaseBusyError)

    def test_a_waiting_writer_blocks_new_readers(self, tmp_path):
        db = str(tmp_path / "plex.db")
        order: list[str] = []
        reader_in, release_first = threading.Event(), threading.Event()

        def first_reader():
            with holding_db_lock(db, _deadline(5), shared=True):
                reader_in.set()
                release_first.wait(5)

        def writer():
            with holding_db_lock(db, _deadline(5)):
                order.append("writer")

        def late_reader():
            with holding_db_lock(db, _deadline(5), shared=True):
                order.append("late reader")

        first, _ = _in_thread(first_reader)
        reader_in.wait(5)
        writing, writer_errors = _in_thread(writer)
        lock = locks.db_lock(db)
        try:
            wait_for(lambda: lock._writers_waiting > 0, timeout=5)
            late, late_errors = _in_thread(late_reader)
            time.sleep(0.2)
            assert order == []
        finally:
            release_first.set()
        for thread in (first, writing, late):
            thread.join(5)
        assert order == ["writer", "late reader"]
        assert writer_errors == late_errors == []

    def test_a_writer_that_gave_up_lets_readers_in_again(self, tmp_path):
        db = str(tmp_path / "plex.db")
        with holding_db_lock(db, _deadline(5), shared=True):
            (error,) = _contend(db, 0.1)
            assert isinstance(error, DatabaseBusyError)
            assert _contend(db, 1, shared=True) == []

    @pytest.mark.parametrize("shared", [False, True], ids=["writer", "reader"])
    def test_cancel_while_waiting_still_stops_the_wait(self, tmp_path, shared):
        db = str(tmp_path / "plex.db")
        cancelled, errors = threading.Event(), []

        def waiter():
            with cancellable_waits(cancelled.is_set):
                try:
                    with holding_db_lock(db, _deadline(30), shared=shared):
                        pass
                except PublishError as exc:
                    errors.append(exc)

        holder = holding_db_lock(db, _deadline(5), shared=not shared)
        with holder:
            thread, _ = _in_thread(waiter)
            time.sleep(0.2)
            cancelled.set()
            thread.join(locks.WAIT_SLICE_S + 2)
        assert [str(e) for e in errors] == [locks.WAIT_CANCELLED]

    def test_a_reader_behind_a_writer_waiting_on_plex_names_plex(self, tmp_path):
        db = str(tmp_path / "plex.db")
        with holding_db_lock(db, _deadline(5)):
            locks.db_lock(db).start_waiting_for_plex()
            (error,) = _contend(db, 0.1, shared=True)
        assert isinstance(error, DatabaseBusyError)
        assert "held by another program" in str(error)


class TestBusyStretch:
    """How long another program has kept the database locked, counted across writes that gave up on it."""

    @pytest.fixture
    def clock(self, monkeypatch):
        now = [1000.0]
        monkeypatch.setattr(locks, "monotonic", lambda: now[0])
        return now

    def test_a_write_starting_soon_after_one_gave_up_counts_from_the_first(self, clock):
        lock = locks._DatabaseLock()
        assert lock.start_waiting_for_plex() == 1000.0
        clock[0] += 1.0
        lock.stop_waiting_for_plex(gave_up=True)
        assert str(errors_mod.plex_busy_error(lock.plex_busy_for(clock[0]))) == (
            "Plex's database was busy (held by another program) for 1 s; trying again on the next job"
        )
        clock[0] += locks.BUSY_STRETCH_GAP_S
        assert lock.start_waiting_for_plex() == 1000.0
        clock[0] += 1.0
        assert lock.plex_busy_for(clock[0]) == 2.0 + locks.BUSY_STRETCH_GAP_S

    def test_a_write_starting_later_than_that_begins_a_new_stretch(self, clock):
        lock = locks._DatabaseLock()
        lock.start_waiting_for_plex()
        lock.stop_waiting_for_plex(gave_up=True)
        clock[0] += locks.BUSY_STRETCH_GAP_S + 0.1
        assert lock.plex_busy_for(clock[0]) is None
        assert lock.start_waiting_for_plex() == clock[0]

    def test_getting_the_write_lock_ends_the_stretch(self, clock):
        lock = locks._DatabaseLock()
        lock.start_waiting_for_plex()
        clock[0] += 1.0
        lock.stop_waiting_for_plex(gave_up=False)
        assert lock.plex_busy_for(clock[0]) is None


class TestLocalCheckTrust:
    def _pub(self, tmp_path, provider=None):
        pub = _publisher(tmp_path, tmp_path / "plex", settings_provider=provider)
        pub._db = MagicMock()
        pub._db.file_checks.return_value = READY
        pub._db.item_exists.return_value = True
        return pub

    def test_a_ready_check_is_reused_for_reads_within_60_seconds(self, tmp_path, monkeypatch):
        pub = self._pub(tmp_path)
        now = [1000.0]
        monkeypatch.setattr(locks, "monotonic", lambda: now[0])
        assert pub.item_missing("7") is False
        now[0] += 59
        assert pub.item_missing("7") is False
        assert pub._db.file_checks.call_count == 1

    def test_the_check_runs_again_after_60_seconds(self, tmp_path, monkeypatch):
        pub = self._pub(tmp_path)
        now = [1000.0]
        monkeypatch.setattr(locks, "monotonic", lambda: now[0])
        pub.item_missing("7")
        now[0] += database.LOCAL_CHECK_TRUST_S + 1
        pub.item_missing("7")
        assert pub._db.file_checks.call_count == 2

    def test_capability_always_checks_again(self, tmp_path):
        pub = self._pub(tmp_path)
        pub.item_missing("7")
        pub._db.file_checks.return_value = CapabilityReport(Capability.UNREACHABLE, "Plex stopped", {})
        assert pub.capability().state is Capability.UNREACHABLE

    def test_a_check_that_isnt_ready_is_not_kept(self, tmp_path):
        pub = self._pub(tmp_path)
        pub._db.file_checks.return_value = CapabilityReport(Capability.UNREACHABLE, "Plex stopped", {})
        assert pub.item_missing("7") is None
        assert pub.item_missing("7") is None
        assert pub._db.file_checks.call_count == 2
        pub._db.file_checks.return_value = READY
        assert pub.item_missing("7") is False

    def test_a_failed_recheck_drops_the_trusted_answer(self, tmp_path):
        pub = self._pub(tmp_path)
        pub.item_missing("7")
        pub._db.file_checks.return_value = CapabilityReport(Capability.UNREACHABLE, "Plex stopped", {})
        assert not pub.capability().ready
        assert pub.item_missing("7") is None

    def test_publishers_of_one_database_share_the_trust(self, tmp_path):
        first = self._pub(tmp_path)
        second = _publisher(tmp_path, tmp_path / "plex")
        second._db = first._db
        assert first.item_missing("7") is False
        assert second.item_missing("7") is False
        assert first._db.file_checks.call_count == 1

    def test_a_database_without_a_trust_key_checks_every_time(self, tmp_path):
        pub = self._pub(tmp_path)
        pub._db.trust_key.return_value = None
        pub.item_missing("7")
        pub.item_missing("7")
        assert pub._db.file_checks.call_count == 2

    def test_the_settings_are_still_read_live(self, tmp_path):
        current = [ServerMarkersSettings(True, None, "2026-09-13T00:00:00+00:00", "restore")]
        pub = self._pub(tmp_path, provider=lambda: current[0])
        assert pub.item_missing("7") is False
        current[0] = ServerMarkersSettings(False, None, "2026-09-13T00:00:00+00:00", "restore")
        assert pub.item_missing("7") is None
        assert pub._db.file_checks.call_count == 1


class TestSchemaCheckForReads:
    def _db(self, tmp_path):
        path = tmp_path / "plex.db"
        sqlite3.connect(path).close()
        return database.LocalPlexDb(lambda: str(path))

    def test_a_read_skips_the_schema_check_within_60_seconds(self, tmp_path, monkeypatch):
        db = self._db(tmp_path)
        calls = []
        monkeypatch.setattr(database.LocalPlexDb, "_check_schema", staticmethod(lambda conn: calls.append(conn)))
        now = [1000.0]
        monkeypatch.setattr(locks, "monotonic", lambda: now[0])
        db._check_schema_for_read(MagicMock())
        now[0] += 59
        db._check_schema_for_read(MagicMock())
        assert len(calls) == 1
        now[0] += 2
        db._check_schema_for_read(MagicMock())
        assert len(calls) == 2

    def test_a_failed_schema_check_is_not_remembered(self, tmp_path, monkeypatch):
        db = self._db(tmp_path)
        calls = []

        def check(conn):
            calls.append(conn)
            raise PublishError("Plex database looks different from the tested version")

        monkeypatch.setattr(database.LocalPlexDb, "_check_schema", staticmethod(check))
        for _ in range(2):
            with pytest.raises(PublishError):
                db._check_schema_for_read(MagicMock())
        assert len(calls) == 2


def test_a_broken_cancel_check_reads_as_not_cancelled_and_says_why_once(monkeypatch, loguru_caplog):
    loguru_caplog.set_level("DEBUG")
    monkeypatch.setattr(base, "_cancel_check_failure_logged", False)

    def broken() -> bool:
        raise RuntimeError("job store is gone")

    with cancellable_waits(broken):
        assert base.wait_cancelled() is False
        assert base.wait_cancelled() is False
    assert loguru_caplog.text.count("job store is gone") == 1
