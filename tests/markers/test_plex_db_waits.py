"""Waiting for Plex's database: the lock domain proof, busy errors, timeouts and serialisation."""

from __future__ import annotations

import contextlib
import os
import sqlite3
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest

from media_preview_generator.nodes.server import winplatform
from media_preview_generator.plex_db import database as database_mod
from media_preview_generator.plex_db import errors, locks
from media_preview_generator.plex_db.database import LocalPlexDb
from media_preview_generator.plex_db.errors import Capability, DatabaseBusyError, PublishError
from media_preview_generator.plex_db.locks import cancellable_waits
from tests.helpers.skips import not_root
from tests.markers.plex_db_fixture import (
    ON_WINDOWS,
    _exec,
    _make_db,
    _publisher,
    _rows,
    _write_one,
    windows_only,
)
from tests.markers.plex_db_publisher_helpers import (
    INTRO,
    T,
    _committed_once_the_publisher_asks_for_the_lock,
    short_wait_slice,  # noqa: F401 - fixtures
)

# TestLockDomain overrides plex_holds_the_database and uses the real probe.
pytestmark = pytest.mark.usefixtures("plex_holds_the_database")


class TestLockWaitRechecks:
    def test_a_version_becoming_an_optimized_copy_while_waiting_writes_nothing(self, tmp_path):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder, parts=(("/data/tv/S01E01.mkv", None), ("/data/tv/S01E01 - 4K.mkv", None)))
        pub = _publisher(tmp_path, folder, sibling_markers=lambda p: {T.INTRO: INTRO})
        with self._locked_change(db, "UPDATE media_items SET proxy_type=42 WHERE id=2"):
            with pytest.raises(PublishError, match="changed"):
                _write_one(pub, [INTRO])
        assert _rows(db, "SELECT COUNT(*) FROM taggings")[0][0] == 0

    def _locked_change(self, db, sql):
        """Another program's write of ``sql``, committed once the publisher asks for the write lock."""
        locker = sqlite3.connect(db, check_same_thread=False, isolation_level=None)
        locker.execute("BEGIN IMMEDIATE")
        locker.execute(sql)
        return _committed_once_the_publisher_asks_for_the_lock(locker)

    @pytest.mark.parametrize(
        ("sql", "state"),
        [
            ("DELETE FROM tags WHERE id=563", Capability.NEEDS_PLEX_DETECTION_ONCE),
            ("ALTER TABLE taggings RENAME COLUMN end_time_offset TO end_offset_ms", Capability.UNSUPPORTED_SCHEMA),
            ("CREATE TRIGGER added AFTER INSERT ON taggings BEGIN SELECT 1; END", Capability.UNSUPPORTED_SCHEMA),
        ],
        ids=["tag-row-removed", "schema-changed", "trigger-added"],
    )
    def test_tag_row_and_schema_are_rechecked_under_the_lock(self, tmp_path, sql, state):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder)
        with self._locked_change(db, sql), pytest.raises(PublishError) as ei:
            _write_one(_publisher(tmp_path, folder), [INTRO])
        assert ei.value.state is state
        assert _rows(db, "SELECT COUNT(*) FROM taggings")[0][0] == 0
        assert _rows(db, "SELECT extra_data FROM media_parts WHERE id=1") == [(None,)]


_HOLDER = (
    "import sqlite3, sys\n"
    "conn = sqlite3.connect(sys.argv[1])\n"
    "conn.execute('SELECT COUNT(*) FROM taggings').fetchall()\n"
    "print('ready', flush=True)\n"
    "sys.stdin.read()\n"
)


@contextlib.contextmanager
def _another_process_holding(db):
    """A separate process with the DB open, like Plex: it holds SQLite's read lock on byte 128 of <db>-shm."""
    proc = subprocess.Popen(
        [sys.executable, "-c", _HOLDER, str(db)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
    )
    try:
        assert proc.stdout.readline().strip() == "ready"
        yield proc
    finally:
        proc.stdin.close()
        proc.wait(timeout=10)


class TestLockDomain:
    """The real lock probe: writes need proof that Plex's SQLite and ours share locks on the same file."""

    @pytest.fixture(autouse=True)
    def plex_holds_the_database(self):
        """Overrides the module fixture: no stand-in, the real probe runs."""

    def _db(self, tmp_path, journal="wal"):
        folder = tmp_path / "Plex Media Server"
        return folder, _make_db(folder, journal_mode=journal)

    def test_ready_and_writes_while_another_process_holds_the_database(self, tmp_path):
        folder, db = self._db(tmp_path)
        pub = _publisher(tmp_path, folder)
        with _another_process_holding(db):
            report = pub.capability()
            assert report.state is Capability.READY, report.message
            _write_one(pub, [INTRO])
        assert _rows(db, "SELECT text FROM taggings") == [("intro",)]

    @pytest.mark.parametrize(
        ("plex_pass", "state"),
        [(True, Capability.NEEDS_LOCAL_DB), (False, Capability.NEEDS_LOCAL_DB), (None, Capability.UNREACHABLE)],
        ids=["plex-reachable", "reachable-without-pass", "plex-unreachable"],
    )
    def test_no_holder_is_not_ready(self, tmp_path, plex_pass, state):
        folder, _db = self._db(tmp_path)
        report = _publisher(tmp_path, folder, plex_pass=plex_pass).capability()
        assert report.state is state, report.message
        assert report.details["lock_holder"] is False

    def test_write_without_a_holder_writes_nothing(self, tmp_path):
        folder, db = self._db(tmp_path)
        with pytest.raises(PublishError) as ei:
            _write_one(_publisher(tmp_path, folder), [INTRO])
        assert ei.value.state is Capability.UNREACHABLE
        assert _rows(db, "SELECT COUNT(*) FROM taggings")[0][0] == 0
        assert _rows(db, "SELECT extra_data FROM media_parts") == [(None,)]

    def test_a_rollback_journal_database_never_counts_as_held(self, tmp_path):
        # Plex runs WAL; without a -shm file there is nothing to prove the lock domain with.
        folder, db = self._db(tmp_path, journal="delete")
        with _another_process_holding(db):
            assert _publisher(tmp_path, folder).capability().state is Capability.NEEDS_LOCAL_DB

    @pytest.mark.skipif(ON_WINDOWS, reason="a POSIX lock rule; Windows locks belong to the handle that took them")
    def test_closing_any_descriptor_on_the_shm_drops_our_connection_s_lock(self, tmp_path):
        # Why every connection and the probe share one per-path lock: this is the kernel's POSIX-lock rule.
        _folder, db = self._db(tmp_path)
        checker = (
            "import fcntl, os, sys\n"
            "from media_preview_generator.plex_db.locks import _flock_request, _flock_type\n"
            "fd = os.open(sys.argv[1], os.O_RDONLY)\n"
            "req = _flock_request(fcntl.F_WRLCK, 128, 1)\n"
            "print(_flock_type(fcntl.fcntl(fd, fcntl.F_GETLK, req)) != fcntl.F_UNLCK)\n"
        )

        def held() -> bool:
            out = subprocess.run(
                [sys.executable, "-c", checker, f"{db}-shm"], capture_output=True, text=True, check=True
            )
            return out.stdout.strip() == "True"

        conn = sqlite3.connect(db)
        try:
            conn.execute("SELECT COUNT(*) FROM taggings").fetchall()
            assert held()
            os.close(os.open(f"{db}-shm", os.O_RDONLY))
            assert not held()
        finally:
            conn.close()

    @windows_only
    def test_closing_another_handle_on_the_shm_keeps_our_connection_s_lock(self, tmp_path):
        # Why the Windows probe may open and close the -shm while one of our connections is open elsewhere.
        _folder, db = self._db(tmp_path)
        checker = (
            "import sys\n"
            "from media_preview_generator.nodes.server import winplatform\n"
            "print(winplatform.dms_lock_held(sys.argv[1]))\n"
        )

        def held() -> bool:
            out = subprocess.run(
                [sys.executable, "-c", checker, f"{db}-shm"], capture_output=True, text=True, check=True
            )
            return out.stdout.strip() == "True"

        conn = sqlite3.connect(db)
        try:
            conn.execute("SELECT COUNT(*) FROM taggings").fetchall()
            assert held()
            os.close(os.open(f"{db}-shm", os.O_RDONLY))
            assert held()
        finally:
            conn.close()


class TestSqliteErrors:
    def test_plex_holding_the_write_lock_past_the_timeout_is_unreachable(self, tmp_path, monkeypatch):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder)
        monkeypatch.setattr(locks, "BUSY_TIMEOUT_S", 0.2)
        locker = sqlite3.connect(db, isolation_level=None)
        locker.execute("BEGIN IMMEDIATE")
        try:
            with pytest.raises(PublishError) as ei:
                _write_one(_publisher(tmp_path, folder), [INTRO])
        finally:
            locker.execute("ROLLBACK")
            locker.close()
        assert ei.value.state is Capability.UNREACHABLE
        assert _rows(db, "SELECT COUNT(*) FROM taggings")[0][0] == 0

    @pytest.mark.parametrize(
        ("owner", "says", "never_says"),
        [
            (
                "998",
                "This app (user 1000) can't write /plex/db. Run it with the user that owns Plex's database (user 998).",
                "read-only",
            ),
            (
                "1000",
                "This app (user 1000) can't write /plex/db, though it runs as the user that owns Plex's database: the "
                "folder is read-only. Make it writable (in Docker, mount Plex's config folder without :ro).",
                "(user 1000).",
            ),
        ],
        ids=["another-user", "read-only-folder"],
    )
    def test_an_unwritable_database_names_the_fix_that_is_still_missing(self, owner, says, never_says):
        """A writer that already is the database's owner can't be fixed by running it as that user: the folder is
        read-only (a ``:ro`` mount)."""
        from media_preview_generator.plex_db.errors import unwritable_message

        details = {"unwritable": ["/plex/db"], "writer_uid": "1000", "db_owner_uid": owner}
        message = unwritable_message(details)
        assert message == says
        assert never_says not in message

    @not_root
    @pytest.mark.parametrize("target", ["db", "folder", "shm"])
    def test_files_this_app_cannot_write_are_misconfigured(self, tmp_path, target):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder)
        path = {"db": db, "folder": db.parent, "shm": Path(f"{db}-shm")}[target]
        if target == "shm":
            path.write_bytes(b"")
        mode = path.stat().st_mode
        denied_folder = ON_WINDOWS and target == "folder"
        if denied_folder:
            user = os.environ["USERNAME"]
            subprocess.run(["icacls", str(path), "/deny", f"{user}:(WD,AD)"], check=True, capture_output=True)
        else:
            path.chmod(0o555 if target == "folder" else 0o444)
        try:
            pub = _publisher(tmp_path, folder)
            report = pub.capability()
            assert report.state is Capability.MISCONFIGURED and "can't write" in report.message
            with pytest.raises(PublishError) as ei:
                _write_one(pub, [INTRO])
            assert ei.value.state is Capability.MISCONFIGURED
        finally:
            if denied_folder:
                subprocess.run(["icacls", str(path), "/remove:d", user], check=True, capture_output=True)
            else:
                path.chmod(mode)
        assert _rows(db, "SELECT COUNT(*) FROM taggings")[0][0] == 0

    @pytest.mark.parametrize(
        ("code", "message", "state"),
        [
            (5, "database is locked", Capability.UNREACHABLE),
            (6, "database table is locked", Capability.UNREACHABLE),
            (517, "database is locked", Capability.UNREACHABLE),
            (8, "attempt to write a readonly database", Capability.MISCONFIGURED),
            (14, "unable to open database file", Capability.MISCONFIGURED),
            (3, "access permission denied", Capability.MISCONFIGURED),
            (10, "disk I/O error", Capability.MISCONFIGURED),
            (26, "file is not a database", Capability.MISCONFIGURED),
            (15, "locking protocol", Capability.UNREACHABLE),
            (13, "database or disk is full", Capability.MISCONFIGURED),
            (11, "database disk image is malformed", Capability.MISCONFIGURED),
            (None, "database or disk is full", Capability.MISCONFIGURED),
            (None, "database disk image is malformed", Capability.MISCONFIGURED),
            (None, "locking protocol", Capability.UNREACHABLE),
            (1, "no such column: x", Capability.UNSUPPORTED_SCHEMA),
            (None, "database is locked", Capability.UNREACHABLE),
            (None, "attempt to write a readonly database", Capability.MISCONFIGURED),
            (None, "something else", Capability.UNSUPPORTED_SCHEMA),
        ],
    )
    def test_sqlite_errors_map_to_capability_states(self, code, message, state):
        labels = {"database or disk is full": "Disk full", "database disk image is malformed": "Database damaged"}
        exc = sqlite3.OperationalError(message)
        if code is not None:
            exc.sqlite_errorcode = code
        err = errors.publish_error_from_sqlite(exc)
        assert isinstance(err, PublishError) and err.state is state and message in str(err)
        assert labels.get(message, "") in str(err)
        # Busy and locked (and the transient WAL race) are waits that ran out: a job tries the file again soon.
        assert isinstance(err, DatabaseBusyError) is (state is Capability.UNREACHABLE)

    @pytest.mark.parametrize("code", [11, None], ids=["sqlite-code", "message-only"])
    def test_a_damaged_database_is_said_without_naming_one_feature(self, code):
        # Library Health, loudness and chapters are refused with it too, not only marker writes.
        exc = sqlite3.DatabaseError("database disk image is malformed")
        if code is not None:
            exc.sqlite_errorcode = code
        assert str(errors.publish_error_from_sqlite(exc)) == (
            "Database damaged: Plex's database needs repairing before this app can use it "
            "(database disk image is malformed)"
        )


class TestLockTimeouts:
    def _paused_writer(self, tmp_path, monkeypatch):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder)
        pub = _publisher(tmp_path, folder)
        inside, release = threading.Event(), threading.Event()
        real_begin = database_mod.LocalPlexDb.begin_write

        # Only the write connection is exclusive; the read before it is shared and wouldn't keep a second writer out.
        def paused_begin(conn, deadline):
            real_begin(conn, deadline)
            inside.set()
            release.wait(10)

        monkeypatch.setattr(database_mod.LocalPlexDb, "begin_write", staticmethod(paused_begin))
        writer = threading.Thread(target=_write_one, args=(pub, [INTRO]))
        writer.start()
        assert inside.wait(5)
        return db, pub, writer, release

    @staticmethod
    def _deadlines_passed_on(monkeypatch):
        """Every (thread, deadline) handed to a wait for this process's lock or for Plex's write lock."""
        passed: list[tuple[str, float]] = []
        real_hold, real_begin = locks.holding_db_lock, LocalPlexDb.begin_write

        def holding(db_path, deadline, **kwargs):
            passed.append((threading.current_thread().name, deadline))
            return real_hold(db_path, deadline, **kwargs)

        def begin(conn, deadline):
            passed.append((threading.current_thread().name, deadline))
            real_begin(conn, deadline)

        monkeypatch.setattr(locks, "holding_db_lock", holding)
        monkeypatch.setattr(LocalPlexDb, "begin_write", staticmethod(begin))
        return passed

    def test_calls_waiting_on_the_database_lock_give_up_after_the_timeout(self, tmp_path, monkeypatch):
        monkeypatch.setattr(locks, "BUSY_TIMEOUT_S", 0.5)
        db, pub, writer, release = self._paused_writer(tmp_path, monkeypatch)
        try:
            start = time.monotonic()
            with pytest.raises(DatabaseBusyError) as ei:
                _write_one(pub, [INTRO])
            assert ei.value.state is Capability.UNREACHABLE
            # The task holding the lock isn't waiting for Plex: it is ours that is still busy.
            assert str(ei.value) == "Another task is still using this Plex database; trying again on the next job"
            assert pub.capability().state is Capability.UNREACHABLE
            assert time.monotonic() - start < 8  # the holder lets go after 10 s: neither call waited for that
        finally:
            release.set()
            writer.join(10)
        assert _rows(db, "SELECT text FROM taggings") == [("intro",)]

    def test_no_convoy_behind_plex_s_write_lock(self, tmp_path, monkeypatch):
        # Every call waits at most BUSY_TIMEOUT_S in total, however many threads queue on the same database.
        monkeypatch.setattr(locks, "BUSY_TIMEOUT_S", 0.5)
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder)
        pub = _publisher(tmp_path, folder)
        passed = self._deadlines_passed_on(monkeypatch)
        results = []

        def timed(name, call):
            try:
                outcome = call()
            except PublishError as exc:
                outcome = exc.state
            results.append((name, outcome))

        locker = sqlite3.connect(db, isolation_level=None, check_same_thread=False)
        locker.execute("BEGIN IMMEDIATE")  # Plex writing
        try:
            threads = [
                threading.Thread(target=timed, args=(f"w{n}", lambda: _write_one(pub, [INTRO])), name=f"w{n}")
                for n in range(4)
            ]
            threads.append(threading.Thread(target=timed, args=("capability", lambda: pub.capability().state)))
            for thread in threads:
                thread.start()
            for thread in threads:
                thread.join(30)
        finally:
            locker.execute("ROLLBACK")
            locker.close()
        assert len(results) == 5
        assert {outcome for name, outcome in results if name.startswith("w")} == {Capability.UNREACHABLE}
        # A write that waited its turn hands on what is left of its own deadline, never a new one.
        for n in range(4):
            assert len({deadline for name, deadline in passed if name == f"w{n}"}) == 1, passed

    def test_one_deadline_covers_both_the_lock_wait_and_plex_s_write_lock(self, tmp_path, monkeypatch, sql_log):
        # A write that gets this process's lock late must not then wait a full BUSY_TIMEOUT_S on Plex.
        monkeypatch.setattr(locks, "BUSY_TIMEOUT_S", 0.8)
        # One slice longer than the deadline: each busy_timeout set is all the time the write has left.
        monkeypatch.setattr(locks, "WAIT_SLICE_S", 30.0)
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder)
        pub = _publisher(tmp_path, folder)
        passed = self._deadlines_passed_on(monkeypatch)
        locker = sqlite3.connect(db, isolation_level=None, check_same_thread=False)
        locker.execute("BEGIN IMMEDIATE")  # Plex writing for longer than we wait
        lock = locks.db_lock(str(db))
        lock.acquire()
        real_deadline = pub._db_deadline

        def deadline_then_release_later():
            deadline = real_deadline()
            threading.Timer(0.6, lock.release).start()  # another task of ours finishing, 0.6 s into the write's time
            return deadline

        monkeypatch.setattr(pub, "_db_deadline", deadline_then_release_later)
        try:
            with pytest.raises(PublishError) as ei:
                _write_one(pub, [INTRO])
        finally:
            locker.execute("ROLLBACK")
            locker.close()
        assert ei.value.state is Capability.UNREACHABLE
        assert len({deadline for _name, deadline in passed}) == 1, passed
        set_timeouts = [int(sql.rsplit(None, 1)[1]) for sql in sql_log if sql.startswith("PRAGMA busy_timeout")]
        # ms: about 200 are left (Windows' coarse clock can add a few); a fresh deadline for Plex's lock would set 800.
        assert set_timeouts and max(set_timeouts) < 400

    @staticmethod
    def _four_items(folder):
        """Four episodes, each its own Plex item (7-10), as the four files production saw fail."""
        db = _make_db(folder, parts=(("/data/tv/S01E01.mkv", None),))
        for n in (2, 3, 4):
            _exec(db, "INSERT INTO metadata_items (id, metadata_type, title) VALUES (?, 4, 'Ep')", 6 + n)
            _exec(db, "INSERT INTO media_items (id, metadata_item_id) VALUES (?, ?)", n, 6 + n)
            _exec(
                db, "INSERT INTO media_parts (id, media_item_id, file) VALUES (?, ?, ?)", n, n, f"/data/tv/S01E0{n}.mkv"
            )
        return db, [(str(6 + n), f"/data/tv/S01E0{n}.mkv") for n in (1, 2, 3, 4)]

    def _write_all_while_plex_holds_its_write_lock(self, tmp_path):
        """Four files published at once while another program holds Plex's write lock until every one gave up."""
        folder = tmp_path / "Plex Media Server"
        db, items = self._four_items(folder)
        publishers = [_publisher(tmp_path, folder) for _ in items]
        results: dict[str, object] = {}

        def publish(pub, item_id, path):
            try:
                results[item_id] = _write_one(pub, [INTRO], item_id=item_id, path=path)
            except PublishError as exc:
                results[item_id] = exc

        locker = sqlite3.connect(db, isolation_level=None, check_same_thread=False)
        locker.execute("BEGIN IMMEDIATE")  # e.g. a Kometa-style tool writing to Plex's database
        threads = [
            threading.Thread(target=publish, args=(pub, *item)) for pub, item in zip(publishers, items, strict=True)
        ]
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(30)
        locker.execute("ROLLBACK")
        locker.close()
        return db, results

    def test_every_file_queued_behind_a_write_blocked_by_plex_names_plex_as_the_cause(self, tmp_path, monkeypatch):
        # The holder waits in BEGIN IMMEDIATE; the three behind it wait for this process's lock. None of them may
        # blame "another Intro & Credits task": that task is only waiting for Plex too.
        monkeypatch.setattr(locks, "BUSY_TIMEOUT_S", 0.3)
        db, results = self._write_all_while_plex_holds_its_write_lock(tmp_path)
        assert len(results) == 4
        for result in results.values():
            assert isinstance(result, DatabaseBusyError) and result.state is Capability.UNREACHABLE, results
            assert str(result).startswith("Plex's database was busy (held by another program) for "), results
            assert str(result).endswith(" s; trying again on the next job")
        assert _rows(db, "SELECT COUNT(*) FROM taggings")[0][0] == 0

    def test_a_write_that_gives_up_leaves_the_busy_stretch_open_until_one_gets_the_lock(self, tmp_path, monkeypatch):
        monkeypatch.setattr(locks, "BUSY_TIMEOUT_S", 0.3)
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder)
        pub = _publisher(tmp_path, folder)
        lock = locks.db_lock(str(db))
        locker = sqlite3.connect(db, isolation_level=None, check_same_thread=False)
        locker.execute("BEGIN IMMEDIATE")
        try:
            with pytest.raises(DatabaseBusyError) as ei:
                _write_one(pub, [INTRO])
        finally:
            locker.execute("ROLLBACK")
            locker.close()
        assert str(ei.value).startswith(errors.PLEX_BUSY_PREFIX)
        assert lock.plex_busy_for(time.monotonic()) is not None
        _write_one(pub, [INTRO])  # Plex let go: the stretch is over
        assert lock.plex_busy_for(time.monotonic()) is None

    def test_version_check_runs_with_no_plex_connection_or_lock_held(self, tmp_path):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder, parts=(("/data/tv/A.mkv", None), ("/data/tv/B.mkv", None)))
        seen = []

        def sibling(path):
            seen.append((locks.db_lock(str(db)).locked(), set(getattr(locks.thread_state, "open", set()))))
            return {T.INTRO: INTRO}

        _write_one(_publisher(tmp_path, folder, sibling_markers=sibling), [INTRO], path="/data/tv/A.mkv")
        assert seen == [(False, set())]
        assert _rows(db, "SELECT text FROM taggings") == [("intro",)]

    def test_a_failing_sibling_lookup_is_not_a_plex_error(self, tmp_path):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder, parts=(("/data/tv/A.mkv", None), ("/data/tv/B.mkv", None)))

        def sibling(path):
            raise sqlite3.OperationalError("database is locked")  # markers.db, not Plex

        with pytest.raises(PublishError, match="other version") as ei:
            _write_one(_publisher(tmp_path, folder, sibling_markers=sibling), [INTRO], path="/data/tv/A.mkv")
        assert ei.value.state is None
        assert _rows(db, "SELECT COUNT(*) FROM taggings")[0][0] == 0

    def test_database_vanishing_before_the_ownership_message_is_still_a_report(self, tmp_path, monkeypatch):
        folder = tmp_path / "Plex Media Server"
        _make_db(folder)
        monkeypatch.setattr(LocalPlexDb, "_unwritable_paths", staticmethod(lambda path: (os.remove(path), [path])[1]))
        report = _publisher(tmp_path, folder).capability()
        assert report.state is Capability.MISCONFIGURED and "can't write" in report.message


class TestBusyThroughTheRealLockProbe:
    """The write's own lock probe takes this process's database lock too: a file that gives up there is still busy."""

    @pytest.fixture(autouse=True)
    def plex_holds_the_database(self, monkeypatch):
        """Overrides the module fixture: the real probe runs; only the fcntl answer (Plex holds it) is stubbed."""
        monkeypatch.setattr(locks, "_shm_dms_locked_elsewhere", lambda _db: True)

    def test_files_that_give_up_in_the_lock_probe_are_retried_as_busy(self, tmp_path, monkeypatch):
        # The first write waits in BEGIN IMMEDIATE holding this process's lock; the three that
        # arrive later give up in the lock probe (file_checks), whose report used to lose the busy type. The first
        # waits longer than the others, so they all give up in the probe, whatever the threads' timing.
        monkeypatch.setattr(locks, "BUSY_TIMEOUT_S", 0.3)
        folder = tmp_path / "Plex Media Server"
        db, items = TestLockTimeouts._four_items(folder)
        publishers = [_publisher(tmp_path, folder) for _ in items]
        publishers[0]._db_timeout_s = 2.0
        probed = []
        real_file_checks = LocalPlexDb.file_checks

        def file_checks(database, *, deadline):
            report = real_file_checks(database, deadline=deadline)
            probed.append(report.state)
            return report

        monkeypatch.setattr(LocalPlexDb, "file_checks", file_checks)
        results: dict[str, object] = {}

        def publish(pub, item_id, path):
            try:
                results[item_id] = _write_one(pub, [INTRO], item_id=item_id, path=path)
            except PublishError as exc:
                results[item_id] = exc

        asking_plex = threading.Event()
        real_begin = LocalPlexDb.begin_write

        def begin(conn, deadline):
            asking_plex.set()
            real_begin(conn, deadline)

        monkeypatch.setattr(LocalPlexDb, "begin_write", staticmethod(begin))
        locker = sqlite3.connect(db, isolation_level=None, check_same_thread=False)
        locker.execute("BEGIN IMMEDIATE")
        try:
            first = threading.Thread(target=publish, args=(publishers[0], *items[0]))
            first.start()
            assert asking_plex.wait(10)  # it now waits for Plex's write lock, holding this process's lock
            rest = [
                threading.Thread(target=publish, args=(pub, *item))
                for pub, item in zip(publishers[1:], items[1:], strict=True)
            ]
            for thread in rest:
                thread.start()
            for thread in [first, *rest]:
                thread.join(10)
        finally:
            locker.execute("ROLLBACK")
            locker.close()
        assert len(results) == 4
        assert all(isinstance(result, DatabaseBusyError) for result in results.values()), results
        assert all(str(r).startswith("Plex's database was busy (held by another program)") for r in results.values())
        assert sorted(state.value for state in probed) == ["ready", "unreachable", "unreachable", "unreachable"]

    def test_a_cancelled_job_stops_waiting_for_this_process_s_lock_within_a_slice(self, tmp_path, monkeypatch):
        monkeypatch.setattr(locks, "BUSY_TIMEOUT_S", 30.0)
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder, journal_mode="wal")
        pub = _publisher(tmp_path, folder)
        cancelled, outcome = threading.Event(), []

        def publish():
            with cancellable_waits(cancelled.is_set):
                try:
                    _write_one(pub, [INTRO])
                except PublishError as exc:
                    outcome.append(exc)

        lock = locks.db_lock(str(db))
        lock.acquire()  # another task of ours holds the database
        try:
            writer = threading.Thread(target=publish)
            writer.start()
            time.sleep(0.3)
            cancelled.set()
            writer.join(10)  # BUSY_TIMEOUT_S here is 30 s
            assert not writer.is_alive()
        finally:
            lock.release()
        [error] = outcome
        # Not busy: a cancelled job queues no retry for it.
        assert type(error) is PublishError and str(error) == locks.WAIT_CANCELLED
        assert _rows(db, "SELECT COUNT(*) FROM taggings")[0][0] == 0


class TestLockSerialisation:
    """The real probe against every kind of open connection (read, capability, write)."""

    @pytest.fixture(autouse=True)
    def plex_holds_the_database(self):
        """Overrides the module fixture: the real probe runs."""

    @pytest.mark.parametrize("holder", ["capability", "write"])
    def test_probe_waits_for_every_open_connection(self, tmp_path, monkeypatch, holder):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder, journal_mode="wal")
        pub = _publisher(tmp_path, folder)
        inside, release, probed = threading.Event(), threading.Event(), threading.Event()
        pause_in = {"capability": "_check_library_marker_versions", "write": "_plan"}[holder]
        real_pause, real_probe = getattr(LocalPlexDb, pause_in), locks._shm_dms_locked_elsewhere
        paused = []

        def pausing(*args, **kwargs):
            if not paused:
                paused.append(True)
                inside.set()
                release.wait(10)
            return real_pause(*args, **kwargs)

        monkeypatch.setattr(LocalPlexDb, pause_in, staticmethod(pausing) if pause_in != "_plan" else pausing)
        monkeypatch.setattr(locks, "_shm_dms_locked_elsewhere", lambda path: (probed.set(), real_probe(path))[1])
        operation = {
            "capability": pub.capability,
            "write": lambda: _write_one(pub, [INTRO]),
        }
        with _another_process_holding(db):
            first = threading.Thread(target=operation[holder])
            first.start()
            assert inside.wait(5)
            probed.clear()
            reports = []
            checker = threading.Thread(target=lambda: reports.append(pub.capability()))
            checker.start()
            try:
                assert not probed.wait(0.5), f"probe ran while the {holder} connection was open"
            finally:
                release.set()
            assert probed.wait(5)
            first.join(10)
            checker.join(10)
        assert reports[0].state is Capability.READY

    def test_leftover_shm_without_a_holder_is_not_ready(self, tmp_path):
        # A Plex killed with SIGKILL (or the unRAID split path) leaves a -shm with nobody locking it.
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder, journal_mode="wal")
        proc = subprocess.Popen(
            [sys.executable, "-c", _HOLDER, str(db)], stdin=subprocess.PIPE, stdout=subprocess.PIPE, text=True
        )
        assert proc.stdout.readline().strip() == "ready"
        proc.kill()  # SIGKILL; TerminateProcess on Windows
        proc.wait(10)
        assert os.path.exists(f"{db}-shm")
        pub = _publisher(tmp_path, folder)
        assert pub.capability().state is Capability.NEEDS_LOCAL_DB
        with pytest.raises(PublishError) as ei:
            _write_one(pub, [INTRO])
        assert ei.value.state is Capability.UNREACHABLE
        assert _rows(db, "SELECT COUNT(*) FROM taggings")[0][0] == 0

    @pytest.mark.skipif(ON_WINDOWS, reason="fcntl; Windows has its own lock query (the test below)")
    def test_a_failing_lock_query_is_not_a_holder(self, tmp_path, monkeypatch):
        import fcntl

        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder, journal_mode="wal")

        def failing_fcntl(*_args):
            raise OSError("no locks here")

        with _another_process_holding(db):
            monkeypatch.setattr(fcntl, "fcntl", failing_fcntl)
            assert _publisher(tmp_path, folder).capability().state is Capability.NEEDS_LOCAL_DB

    @windows_only
    def test_lock_queries_that_cannot_answer_are_not_a_holder_on_windows(self, tmp_path, monkeypatch):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder, journal_mode="wal")
        with _another_process_holding(db):
            monkeypatch.setattr(winplatform, "restart_manager_holders", lambda _path: None)
            monkeypatch.setattr(winplatform, "dms_lock_held", lambda _path: None)
            assert _publisher(tmp_path, folder).capability().state is Capability.NEEDS_LOCAL_DB

    def test_probe_takes_the_database_lock_itself(self, tmp_path):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder, journal_mode="wal")
        lock = locks.db_lock(str(db))
        lock.acquire()
        try:
            start = time.monotonic()
            with pytest.raises(PublishError) as ei:
                locks.shm_lock_held_elsewhere(str(db), deadline=time.monotonic() + 0.2)
            assert ei.value.state is Capability.UNREACHABLE and time.monotonic() - start < 30  # not the 120 s default
        finally:
            lock.release()

    def test_capability_reports_a_busy_database_lock_instead_of_raising(self, tmp_path, monkeypatch):
        monkeypatch.setattr(locks, "BUSY_TIMEOUT_S", 0.3)
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder, journal_mode="wal")
        lock = locks.db_lock(str(db))
        lock.acquire()
        try:
            report = _publisher(tmp_path, folder).capability()
        finally:
            lock.release()
        assert report.state is Capability.UNREACHABLE and "still using this Plex database" in report.message

    def test_a_failed_connect_leaves_no_open_connection_behind(self, tmp_path, monkeypatch):
        # Otherwise every later probe on this thread would refuse to run ("inside an open connection").
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder, journal_mode="wal")
        database = LocalPlexDb(lambda: str(db))
        original, calls = LocalPlexDb._connect, []

        def failing_once(self, **kwargs):
            calls.append(1)
            if len(calls) == 1:
                raise sqlite3.OperationalError("unable to open database file")
            return original(self, **kwargs)

        monkeypatch.setattr(LocalPlexDb, "_connect", failing_once)
        with pytest.raises(sqlite3.OperationalError), database.database(read_only=True, deadline=time.monotonic() + 5):
            pass
        assert locks.shm_lock_held_elsewhere(str(db)) is False  # runs; no holder in this test

    def test_probe_inside_our_own_open_connection_is_refused(self, tmp_path):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder, journal_mode="wal")
        with LocalPlexDb(lambda: str(db)).database(read_only=True, deadline=time.monotonic() + 5):
            with pytest.raises(RuntimeError, match="open connection"):
                locks.shm_lock_held_elsewhere(str(db))

    def test_one_lock_for_every_path_to_the_same_database(self, tmp_path):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder, journal_mode="wal")
        dotted = f"{folder}/../{folder.name}/Plug-in Support/Databases/{db.name}"
        (tmp_path / "symlinked").symlink_to(folder)
        via_symlink = tmp_path / "symlinked" / "Plug-in Support" / "Databases" / db.name
        hardlink = tmp_path / "second-mount.db"  # same inode, like a second bind mount of the folder
        os.link(db, hardlink)
        lock = locks.db_lock(str(db))
        assert all(locks.db_lock(str(p)) is lock for p in (dotted, via_symlink, hardlink))
        missing = tmp_path / "missing" / "x.db"
        assert locks.db_lock(f"{tmp_path}/missing/../missing/x.db") is locks.db_lock(str(missing))
        assert locks.db_lock(str(missing)) is not lock
