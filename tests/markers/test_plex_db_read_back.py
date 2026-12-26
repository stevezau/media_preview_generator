"""Reading what Plex serves back: skipping needless writes and checking many items at once."""

from __future__ import annotations

import contextlib
import sqlite3
import threading
import time
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from media_preview_generator.marker_types import Marker
from media_preview_generator.markers.publishers import plex_db
from media_preview_generator.markers.publishers.base import UNREADABLE_IN_A_ROW, stopped_unreadable
from media_preview_generator.markers.publishers.plex_db import PlexMarkerPublisher
from media_preview_generator.plex_db import database as database_mod
from media_preview_generator.plex_db import locks
from media_preview_generator.plex_db.codec import encode_extra_data
from media_preview_generator.plex_db.database import LocalPlexDb
from media_preview_generator.plex_db.errors import Capability, PublishError
from media_preview_generator.plex_db.locks import plex_db_path
from media_preview_generator.plex_db.plan import Shown
from tests.markers.plex_db_fixture import (
    CREDITS_FINAL_ROW_EXTRA,
    CREDITS_ROW_EXTRA,
    DUR,
    _exec,
    _insert_taggings,
    _make_db,
    _part_markers,
    _publisher,
    _rows,
    _served,
    _write_one,
    _writes,
)
from tests.markers.plex_db_publisher_helpers import (
    CREDITS_FINAL,
    INTRO,
    T,
    _committed_once_the_publisher_asks_for_the_lock,
    short_wait_slice,  # noqa: F401 - fixtures
)

pytestmark = pytest.mark.usefixtures("plex_holds_the_database")


class TestServedTimesDecideWhatIsAlreadyThere:
    """No rewrite when Plex already serves the desired times; no write lock for a no-op."""

    A, B = "/data/tv/E - 1080p.mkv", "/data/tv/E - 2160p.mkv"
    CREDITS = Marker(T.CREDITS, 1_295_324, DUR - 1_000, ("chapters",))  # final for A, not final for B (1.5 s longer)

    def test_a_final_flag_flip_from_another_runtime_does_not_rewrite(self, tmp_path, sql_log):
        # The intros disagree (A's, the first version's, is the item's) and the credits agree; each caller's runtime
        # flips the credits' final flag.
        folder = tmp_path / "Plex Media Server"
        _make_db(folder, parts=((self.A, None), (self.B, None)))
        intro_a, intro_b = INTRO, Marker(T.INTRO, 61_000, 97_000, ("chapters",))
        decided = {
            self.A: {T.INTRO: intro_a, T.CREDITS: self.CREDITS},
            self.B: {T.INTRO: intro_b, T.CREDITS: self.CREDITS},
        }
        pub = _publisher(tmp_path, folder, sibling_markers=decided.get)
        item_row: list[Marker] = []
        for run in range(8):
            path, intro, duration = (self.A, intro_a, DUR) if run % 2 == 0 else (self.B, intro_b, DUR + 1_500)
            item_row = _write_one(pub, [intro, self.CREDITS], previous=item_row, duration_ms=duration, path=path)
            assert item_row == [intro_a, self.CREDITS]
            assert _served(Path(plex_db_path(str(folder)))) == [
                (T.INTRO, 11_000, 37_000),
                (T.CREDITS, 1_295_324, DUR - 1_000),
            ]
        assert sql_log.count("COMMIT") == 1

    STORED_NOT_FINAL = (
        '{"MediaPartMarkersArray":{"attributeName":"credits","version":4,'
        '"MediaPartMarker":[{"startTimeOffset":1293324,"endTimeOffset":1321000}]}}'
    )
    STORED_FINAL = (
        '{"MediaPartMarkersArray":{"attributeName":"credits","version":4,'
        '"MediaPartMarker":[{"startTimeOffset":1293324,"endTimeOffset":1319000,"final":true}]}}'
    )

    def _one_version_serving_credits(self, tmp_path, *, final):
        """A one-version item whose row and key serve CREDITS' times (1_295_324 .. DUR-1000), stored with ``final``."""
        folder = tmp_path / "Plex Media Server"
        key = self.STORED_FINAL if final else self.STORED_NOT_FINAL
        db = _make_db(folder, parts=((self.A, encode_extra_data({"pv:credits": key})),))
        row = (
            (1_293_324, DUR - 1_000, CREDITS_FINAL_ROW_EXTRA) if final else (1_293_324, DUR + 1_000, CREDITS_ROW_EXTRA)
        )
        _insert_taggings(db, (7, 563, 0, "credits", *row))
        return folder, db

    @pytest.mark.parametrize(
        "previous", [[CREDITS], ()], ids=["our-record-after-a-longer-version-went", "first-publish-over-plex-s-rows"]
    )
    def test_use_ours_rewrites_rows_and_key_with_a_stale_final_flag(self, tmp_path, sql_log, previous):
        # After a longer version is deleted, credits stored as not final on its runtime run to this file's end. Under
        # Use ours, Plex's own rows with the same times get our flag too.
        folder, db = self._one_version_serving_credits(tmp_path, final=False)
        pub = _publisher(tmp_path, folder, redetect="restore")
        assert _write_one(pub, [self.CREDITS], previous=previous, path=self.A) == [self.CREDITS]
        assert _rows(db, "SELECT time_offset, end_time_offset, extra_data FROM taggings WHERE text='credits'") == [
            (1_293_324, DUR - 1_000, CREDITS_FINAL_ROW_EXTRA)
        ]
        assert _part_markers(db, 1, "pv:credits") == [
            {"startTimeOffset": 1_293_324, "endTimeOffset": DUR - 1_000, "final": True}
        ]
        assert _served(Path(plex_db_path(str(folder)))) == [(T.CREDITS, 1_295_324, DUR - 1_000)]
        assert "COMMIT" in sql_log and pub.result.changed is True

    @pytest.mark.parametrize(
        ("final", "duration_ms"),
        [(True, DUR), (False, None)],
        ids=["same-final-flag", "duration-unknown"],
    )
    def test_rows_and_key_serving_the_desired_times_with_no_stale_flag_are_left_as_they_are(
        self, tmp_path, sql_log, final, duration_ms
    ):
        folder, db = self._one_version_serving_credits(tmp_path, final=final)
        before = _rows(db, "SELECT * FROM taggings"), _rows(db, "SELECT extra_data FROM media_parts")
        pub = _publisher(tmp_path, folder)
        assert _write_one(pub, [self.CREDITS], previous=[self.CREDITS], duration_ms=duration_ms, path=self.A) == [
            self.CREDITS
        ]
        assert (_rows(db, "SELECT * FROM taggings"), _rows(db, "SELECT extra_data FROM media_parts")) == before
        assert _writes(sql_log) == [] and pub.result.changed is False

    @pytest.mark.parametrize(
        ("previous", "kept_types"),
        [((), frozenset()), ([CREDITS], frozenset()), ([CREDITS], frozenset({T.CREDITS}))],
        ids=["same-times-no-record", "same-times-with-our-record", "kept-as-plex-s-own"],
    )
    def test_keep_plex_s_never_rewrites_a_final_flag_alone(self, tmp_path, sql_log, previous, kept_types):
        folder, db = self._one_version_serving_credits(tmp_path, final=False)
        before = _rows(db, "SELECT * FROM taggings"), _rows(db, "SELECT extra_data FROM media_parts")
        pub = _publisher(tmp_path, folder, redetect="keep_plex")
        pub.write(
            "7", [self.CREDITS], previous=list(previous), duration_ms=DUR, canonical_path=self.A, kept_types=kept_types
        )
        assert (_rows(db, "SELECT * FROM taggings"), _rows(db, "SELECT extra_data FROM media_parts")) == before
        assert _writes(sql_log) == []

    def test_keep_plex_s_leaves_plex_s_rows_through_a_first_write_and_a_forced_second_write(self, tmp_path, sql_log):
        # Write 1 changes nothing but its result becomes the item record; write 2 (a forced run) sends that record.
        folder, db = self._one_version_serving_credits(tmp_path, final=False)
        before = _rows(db, "SELECT * FROM taggings"), _rows(db, "SELECT extra_data FROM media_parts")
        pub = _publisher(tmp_path, folder, redetect="keep_plex")
        item_row = _write_one(pub, [self.CREDITS], previous=(), path=self.A)
        assert item_row == [self.CREDITS] and pub.result.changed is False
        assert _write_one(pub, [self.CREDITS], previous=item_row, path=self.A) == [self.CREDITS]
        assert pub.result.changed is False
        assert (_rows(db, "SELECT * FROM taggings"), _rows(db, "SELECT extra_data FROM media_parts")) == before
        assert _writes(sql_log) == []

    def test_a_no_op_write_never_takes_plex_s_write_lock(self, tmp_path, monkeypatch, sql_log):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder)
        pub = _publisher(tmp_path, folder)
        item_row = _write_one(pub, [INTRO, CREDITS_FINAL])
        sql_log.clear()
        monkeypatch.setattr(locks, "BUSY_TIMEOUT_S", 0.5)
        locker = sqlite3.connect(db, isolation_level=None)
        locker.execute("BEGIN IMMEDIATE")  # Plex writing for longer than our deadline
        try:
            assert _write_one(pub, [INTRO, CREDITS_FINAL], previous=item_row) == [INTRO, CREDITS_FINAL]
        finally:
            locker.execute("ROLLBACK")
            locker.close()
        assert not [sql for sql in sql_log if sql.startswith("BEGIN")]

    def test_a_real_change_still_waits_for_and_takes_the_write_lock(self, tmp_path, monkeypatch, sql_log):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder)
        pub = _publisher(tmp_path, folder)
        monkeypatch.setattr(locks, "BUSY_TIMEOUT_S", 0.5)
        locker = sqlite3.connect(db, isolation_level=None)
        locker.execute("BEGIN IMMEDIATE")
        try:
            with pytest.raises(PublishError) as ei:
                _write_one(pub, [INTRO])
        finally:
            locker.execute("ROLLBACK")
            locker.close()
        assert ei.value.state is Capability.UNREACHABLE
        assert "BEGIN IMMEDIATE" in sql_log

    def test_a_file_renamed_after_the_first_read_is_not_taken_as_a_no_op(self, tmp_path, sql_log):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder, parts=((self.A, None), (self.B, None)))
        rename = []

        def sibling(path):
            if rename:  # between the item read and the no-op snapshot: the desired set was judged on the old files
                with contextlib.closing(sqlite3.connect(db, isolation_level=None)) as plex:
                    plex.execute("UPDATE media_parts SET file='/data/tv/E - 720p.mkv' WHERE id=2")
            return {T.INTRO: INTRO}

        pub = _publisher(tmp_path, folder, sibling_markers=sibling)
        item_row = _write_one(pub, [INTRO], path=self.A)
        rename.append(True)
        with pytest.raises(PublishError, match="changed"):
            _write_one(pub, [INTRO], previous=item_row, path=self.A)

    def test_a_change_made_by_someone_else_while_waiting_for_the_lock_is_not_written_again(self, tmp_path, sql_log):
        reference = tmp_path / "reference" / "Plex Media Server"
        ref_db = _make_db(reference)
        _write_one(_publisher(tmp_path / "reference", reference), [INTRO])
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder)
        sql_log.clear()
        locker = sqlite3.connect(db, check_same_thread=False, isolation_level=None)
        locker.execute("ATTACH DATABASE ? AS ref", (str(ref_db),))
        locker.execute("BEGIN IMMEDIATE")  # the same markers, not yet committed when our snapshot is read
        locker.execute("INSERT INTO taggings SELECT * FROM ref.taggings")
        locker.execute("UPDATE media_parts SET extra_data=(SELECT extra_data FROM ref.media_parts WHERE id=1)")
        with _committed_once_the_publisher_asks_for_the_lock(locker):
            assert _write_one(_publisher(tmp_path, folder), [INTRO]) == [INTRO]
        assert "BEGIN IMMEDIATE" in sql_log
        assert "COMMIT" not in sql_log
        assert _rows(db, "SELECT COUNT(*) FROM taggings")[0][0] == 1


class TestReadBackMany:
    """Check servers reads every published Plex item back: one connection per item, the lock proof once per call."""

    def _items(self, keys, ours=(INTRO,)):
        return [(str(k), list(ours), frozenset(), None) for k in keys]

    def test_shows_many_answers_what_shows_answers(self, tmp_path):
        folder = tmp_path / "Plex Media Server"
        _make_db(folder)
        pub = _publisher(tmp_path, folder)
        _write_one(pub, [INTRO, CREDITS_FINAL])
        files = ("/data/tv/S01E01.mkv",)
        items = [("7", [INTRO, CREDITS_FINAL], frozenset(), files), ("not-a-key", [INTRO], frozenset(), None)]
        assert pub.shows_many(items) == {"7": Shown.OURS, "not-a-key": None}
        assert pub.shows("7", [INTRO, CREDITS_FINAL], item_files=files) is Shown.OURS
        assert pub.shows_many([("7", [INTRO], frozenset(), ("/data/tv/other.mkv",))]) == {"7": Shown.VERSIONS_CHANGED}
        other_intro = Marker(T.INTRO, 12_000, 37_000, ("chapters",))
        assert pub.shows_many([("7", [other_intro], frozenset(), None)]) == {"7": Shown.REPLACED}
        assert pub.shows_many([("7", [], frozenset({T.CREDITS}), None), ("8", [INTRO], frozenset(), None)]) == {
            "7": Shown.OURS,
            "8": Shown.GONE,  # Plex has no item 8
        }
        assert pub.shows("8", [INTRO]) is Shown.GONE

    @pytest.mark.parametrize(
        ("read", "shown"),
        [
            ("versions-changed", Shown.VERSIONS_CHANGED),
            ("kept-type-rows-deleted", Shown.MISSING),
            ("plex-row-at-another-time", Shown.REPLACED),
            ("ours", Shown.OURS),
        ],
    )
    def test_the_read_back_keeps_each_items_version_files_mapped_to_local_paths(self, tmp_path, read, shown):
        # Check servers runs them for a drifted item; an optimized copy is never decided.
        folder = tmp_path / "Plex Media Server"
        optimized = "/plexmedia/tv/Plex Versions/Optimized for TV/S01E01.mp4"
        db = _make_db(folder, parts=(("/plexmedia/tv/S01E01 - 1080p.mkv", None), (optimized, None)))
        _exec(db, "UPDATE media_items SET proxy_type=42 WHERE id=2")
        mappings = [
            {"plex_prefix": "/plexmedia", "local_prefix": "/disk1"},
            {"plex_prefix": "/plexmedia", "local_prefix": "/disk2"},
        ]
        pub = _publisher(tmp_path, folder, mappings=mappings)
        assert pub.live_files("7") == ()  # nothing read yet
        assert _write_one(pub, [INTRO, CREDITS_FINAL], path="/disk1/tv/S01E01 - 1080p.mkv") == [INTRO, CREDITS_FINAL]
        files, ours, kept = pub.result.item_files, [INTRO, CREDITS_FINAL], frozenset()
        if read == "versions-changed":
            files = ("/plexmedia/tv/S01E01 - 720p.mkv",)
        elif read == "kept-type-rows-deleted":
            _exec(db, "DELETE FROM taggings WHERE text='credits'")
            ours, kept = [INTRO], frozenset({T.CREDITS})
        elif read == "plex-row-at-another-time":
            _exec(db, "UPDATE taggings SET time_offset=12000 WHERE text='intro'")  # Plex's own detection

        answers = pub.shows_many([("7", ours, kept, files), *self._items([8])])

        assert answers == {"7": shown, "8": Shown.GONE}
        assert pub.live_files("7") == ("/disk1/tv/S01E01 - 1080p.mkv", "/disk2/tv/S01E01 - 1080p.mkv")
        assert pub.live_files("8") == ()
        pub.shows_many(self._items([8]))
        assert pub.live_files("7") == ()  # each call starts over

    def test_one_connection_per_item_and_the_checks_once_per_call(self, tmp_path, monkeypatch):
        folder = tmp_path / "Plex Media Server"
        _make_db(folder)
        pub = _publisher(tmp_path, folder)
        opened, local_checks, schema_checks = [], [], []
        real_database, real_local, real_schema = (
            LocalPlexDb.database,
            PlexMarkerPublisher._local_checks,
            (LocalPlexDb._check_schema),
        )

        def counting_database(self, **kwargs):
            opened.append(kwargs["read_only"])
            return real_database(self, **kwargs)

        monkeypatch.setattr(LocalPlexDb, "database", counting_database)
        monkeypatch.setattr(
            PlexMarkerPublisher, "_local_checks", lambda self, **kw: local_checks.append(1) or real_local(self, **kw)
        )
        monkeypatch.setattr(
            LocalPlexDb,
            "_check_schema",
            staticmethod(lambda conn: schema_checks.append(1) or real_schema(conn)),
        )
        out = pub.shows_many(self._items([7, 8, "x", 9, 10]))
        assert out == {"7": Shown.MISSING, "8": Shown.GONE, "x": None, "9": Shown.GONE, "10": Shown.GONE}
        assert opened == [True, True, True, True]  # no connection for an id that isn't a rating key
        assert (len(local_checks), len(schema_checks)) == (1, 1)

    def test_a_row_this_code_cant_read_skips_only_that_item(self, tmp_path):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder, parts=(("/data/tv/S01E01.mkv", None),))
        pub = _publisher(tmp_path, folder)
        _write_one(pub, [INTRO])
        _exec(db, "INSERT INTO metadata_items (id, metadata_type, title) VALUES (8, 4, 'Ep 2')")
        _exec(db, "INSERT INTO metadata_items (id, metadata_type, title) VALUES (9, 4, 'Ep 3')")
        _exec(db, "INSERT INTO taggings (metadata_item_id, tag_id, text, time_offset, end_time_offset) "
                  "VALUES (8, 563, 'credits', NULL, 1320000)")  # fmt: skip
        out = pub.shows_many(self._items([7, 8, 9]))
        assert out == {"7": Shown.OURS, "8": None, "9": Shown.MISSING}

    def test_an_sqlite_error_on_one_item_answers_none_for_it_and_the_next_item_is_still_read(
        self, tmp_path, monkeypatch
    ):
        folder = tmp_path / "Plex Media Server"
        _make_db(folder)
        pub = _publisher(tmp_path, folder)
        _write_one(pub, [INTRO])
        real_shown = LocalPlexDb._shown_in
        calls = []

        def failing_second(self, *args):
            calls.append(args[2])  # the rating key
            if len(calls) == 2:
                raise sqlite3.OperationalError("disk I/O error")
            return real_shown(self, *args)

        monkeypatch.setattr(LocalPlexDb, "_shown_in", failing_second)
        assert pub.shows_many(self._items(["7", "8", "7"])) == {"7": Shown.OURS, "8": None}
        assert calls == [7, 8, 7]

    def test_once_the_database_cant_be_read_at_all_the_rest_are_none(self, tmp_path, monkeypatch):
        folder = tmp_path / "Plex Media Server"
        _make_db(folder)
        pub = _publisher(tmp_path, folder)
        _write_one(pub, [INTRO])
        real_database = LocalPlexDb.database
        opened = []

        def busy_after_the_first(self, **kwargs):
            opened.append(1)
            if len(opened) == 2:
                raise PublishError("Another task is still using this Plex database",
                                   state=Capability.UNREACHABLE)  # fmt: skip
            return real_database(self, **kwargs)

        monkeypatch.setattr(LocalPlexDb, "database", busy_after_the_first)
        assert pub.shows_many(self._items(["7", "8", "9"])) == {"7": Shown.OURS, "8": None, "9": None}
        assert len(opened) == 2

    @pytest.mark.parametrize("fails", ["before-the-first-item", "after-the-first-item"])
    def test_a_database_that_cant_be_read_ends_check_servers_for_the_server(self, tmp_path, monkeypatch, fails):
        # Every item answered None reads as "each was tried", and Check servers starts the next 500.
        folder = tmp_path / "Plex Media Server"
        _make_db(folder)
        pub = _publisher(tmp_path, folder)
        _write_one(pub, [INTRO])
        real_shown_many = LocalPlexDb.shown_many

        def stops_after_the_first(self, items, **kwargs):
            return real_shown_many(self, items[:1], **kwargs)._replace(unreadable=True)

        if fails == "before-the-first-item":
            monkeypatch.setattr(locks, "shm_lock_held_elsewhere", lambda _db, **_kw: False)
            plex_db._ready_file_checks.clear()
        else:
            monkeypatch.setattr(LocalPlexDb, "shown_many", stops_after_the_first)
        items = self._items(range(7, 507))

        answers = pub.shows_many(items)

        read = [] if fails == "before-the-first-item" else [Shown.OURS]
        assert list(answers.values()) == read + [None] * UNREADABLE_IN_A_ROW
        assert stopped_unreadable(items, answers)

    @pytest.mark.parametrize(
        "problem", ["settings-off", "no-lock-holder", "schema"], ids=["off", "plex-stopped", "schema-changed"]
    )
    def test_nothing_is_read_when_the_database_cant_be_shared(self, tmp_path, monkeypatch, problem):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder)
        pub = _publisher(tmp_path, folder, enabled=problem != "settings-off")
        if problem == "no-lock-holder":
            monkeypatch.setattr(locks, "shm_lock_held_elsewhere", lambda _db, **_kw: False)
        elif problem == "schema":
            _exec(db, "CREATE TRIGGER t AFTER INSERT ON taggings BEGIN SELECT 1; END")
        connected = []
        monkeypatch.setattr(LocalPlexDb, "_connect", lambda self, **kw: connected.append(kw) or sqlite3.connect(db))
        assert pub.shows_many(self._items(["7", "8"])) == {"7": None, "8": None}
        assert len(connected) == (1 if problem == "schema" else 0)  # a changed schema stops the call after one look

    @pytest.mark.parametrize(
        ("case", "missing"),
        [("item-there", False), ("item-deleted", True), ("not-a-rating-key", None), ("plex-stopped", None),
         ("database-busy", None)],
    )  # fmt: skip
    def test_item_missing_asks_plexs_database(self, tmp_path, monkeypatch, case, missing):
        folder = tmp_path / "Plex Media Server"
        _make_db(folder)  # item 7
        pub = _publisher(tmp_path, folder)
        item_id = {"item-deleted": "8", "not-a-rating-key": "x"}.get(case, "7")
        if case == "plex-stopped":
            monkeypatch.setattr(locks, "shm_lock_held_elsewhere", lambda _db, **_kw: False)
        elif case == "database-busy":

            def busy(self, **kwargs):
                raise PublishError("Another task is still using this Plex database",
                                   state=Capability.UNREACHABLE)  # fmt: skip

            monkeypatch.setattr(LocalPlexDb, "database", busy)
        assert pub.item_missing(item_id) is missing

    def test_a_write_waiting_for_the_database_gets_it_between_items(self, tmp_path, monkeypatch):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder)
        reader, writer = _publisher(tmp_path, folder), _publisher(tmp_path, folder)
        real_shown = LocalPlexDb._shown_in
        real_begin = LocalPlexDb.begin_write
        reading = threading.Event()
        read, read_when_the_write_got_the_lock = [], []

        def slow(self, *args):
            read.append(1)
            reading.set()
            time.sleep(0.01)
            return real_shown(self, *args)

        def begin(conn, deadline):
            real_begin(conn, deadline)
            read_when_the_write_got_the_lock.append(len(read))

        monkeypatch.setattr(LocalPlexDb, "_shown_in", slow)
        monkeypatch.setattr(LocalPlexDb, "begin_write", staticmethod(begin))
        items = self._items(range(1, 101))
        thread = threading.Thread(target=reader.shows_many, args=(items,))
        thread.start()
        assert reading.wait(5)
        _write_one(writer, [INTRO])
        thread.join(20)
        assert len(read) == len(items)
        assert read_when_the_write_got_the_lock[0] < len(items)  # the write didn't wait for the whole read-back
        assert _served(db) == [(T.INTRO, INTRO.start_ms, INTRO.end_ms)]

    def test_between_two_items_it_pauses_with_the_lock_free(self, tmp_path, monkeypatch):
        # A released threading.Lock can be taken again by the same thread before a waiting writer wakes (Python before
        # 3.13 hands it to no one in particular); the pause gives the writer the moment to take it.
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder)
        pub = _publisher(tmp_path, folder)
        pauses = []
        real_sleep = time.sleep
        monkeypatch.setattr(
            time,
            "sleep",
            lambda s: (
                pauses.append((s, locks.db_lock(str(db)).locked()))
                if s == database_mod.READ_BACK_PAUSE_S
                else real_sleep(s)
            ),
        )
        pub.shows_many(self._items([7, "x", 8, 9]))
        assert (
            pauses == [(database_mod.READ_BACK_PAUSE_S, False)] * 2
        )  # before items 8 and 9; none before the first read

    def test_a_cancel_stops_before_the_next_item(self, tmp_path):
        folder = tmp_path / "Plex Media Server"
        _make_db(folder)
        pub = _publisher(tmp_path, folder)
        answers = iter([False, False, True])
        out = pub.shows_many(self._items(["1", "2", "3", "4"]), cancel_check=lambda: next(answers))
        assert list(out) == ["1", "2"]

    def test_shows_is_a_read_back_of_one_item(self, tmp_path, monkeypatch):
        folder = tmp_path / "Plex Media Server"
        _make_db(folder)
        pub = _publisher(tmp_path, folder)
        many = MagicMock(return_value={"7": Shown.REPLACED})
        monkeypatch.setattr(pub, "shows_many", many)
        assert pub.shows("7", (INTRO,), kept_types={T.CREDITS}, item_files=("/a.mkv",)) is Shown.REPLACED
        assert many.call_args.args == ([("7", [INTRO], frozenset({T.CREDITS}), ("/a.mkv",))],)

    @pytest.mark.parametrize("ui_details", [True, False])
    def test_detection_settings_are_asked_only_for_the_edit_dialog(self, tmp_path, ui_details):
        folder = tmp_path / "Plex Media Server"
        _make_db(folder)
        pub = _publisher(tmp_path, folder)
        pub._ui_details = ui_details
        report = pub.capability()
        assert report.ready
        assert pub._server.get_marker_detection_prefs.called is ui_details
        assert report.details["detection"] == (
            {"intro": "never", "credits": "never"} if ui_details else {"intro": None, "credits": None}
        )


class TestMarkerRowsUseTheItemIndex:
    """Plex's one marker tag is on every marker row (183,690 on a real server); finding an item's rows by that tag
    took 25 ms a file, by the item 0.03 ms."""

    def test_every_item_marker_query_searches_by_item(self, tmp_path, sql_log):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder)
        conn = sqlite3.connect(db)
        conn.executemany(
            "INSERT INTO taggings (metadata_item_id, tag_id, [index], text) VALUES (?, 563, 0, 'intro')",
            [(1000 + n,) for n in range(2000)],
        )
        conn.commit()
        conn.close()
        pub = _publisher(tmp_path, folder)
        _write_one(pub, [INTRO])
        _write_one(pub, [Marker(T.INTRO, 12_000, 37_000, ("chapters",))], previous=[INTRO])
        pub.shows_many([("7", [INTRO], frozenset(), None)])
        database_mod.LocalPlexDb(lambda: str(db)).read_item(7, deadline=time.monotonic() + 5)

        item_queries = [s for s in sql_log if "FROM taggings WHERE metadata_item_id" in s]
        assert any(s.startswith("DELETE") for s in item_queries)
        assert any(s.startswith("SELECT") for s in item_queries)
        plans = sqlite3.connect(db)
        for statement in item_queries:
            plan = " ".join(row[3] for row in plans.execute(f"EXPLAIN QUERY PLAN {statement}"))
            assert "index_taggings_on_metadata_item_id" in plan, (statement, plan)
        plans.close()
