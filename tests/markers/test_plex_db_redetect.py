"""Markers Plex re-detected, ones made for an earlier file, and an unknown previous publish."""

from __future__ import annotations

import json
import threading
import time
from datetime import UTC, datetime

import pytest

from media_preview_generator.markers.decide_model import FileLimits
from media_preview_generator.markers.models import Marker
from media_preview_generator.markers.publishers import plex_db
from media_preview_generator.markers.publishers.base import (
    Shown,
    cancellable_waits,
)
from media_preview_generator.nodes.server import winplatform
from media_preview_generator.plex_db import codec, locks
from media_preview_generator.plex_db import database as database_mod
from media_preview_generator.plex_db import plan as plan_mod
from media_preview_generator.plex_db.codec import encode_extra_data
from tests.markers.plex_db_fixture import (
    CREDITS_FINAL_ROW_EXTRA,
    CREDITS_ROW_EXTRA,
    DUR,
    INTRO_ROW_EXTRA,
    NATIVE_CREDITS,
    NATIVE_INTROS,
    _exec,
    _insert_taggings,
    _make_db,
    _publisher,
    _rows,
    _served,
    _set_part_extra,
    _write_one,
    linux_mount_table,
    windows_only,
)
from tests.markers.plex_db_publisher_helpers import (
    CREDITS_FINAL,
    CREDITS_FINAL_PAYLOAD,
    CREDITS_NONFINAL,
    INTRO,
    INTRO_PAYLOAD,
    T,
    _plex_json,
    short_wait_slice,  # noqa: F401 - fixtures
)

pytestmark = pytest.mark.usefixtures("plex_holds_the_database")


class TestKeepPlexs:
    """``on_plex_redetect`` per type: a type Plex re-detected over ours stays Plex's while the server keeps them."""

    NATIVE_INTRO = (T.INTRO, 990, 29_306)

    @staticmethod
    def _plex_redetects_the_intro(db) -> None:
        _exec(db, "DELETE FROM taggings WHERE text='intro'")
        _insert_taggings(db, (7, 563, 1, "intro", 990, 29_306, INTRO_ROW_EXTRA))
        _set_part_extra(db, 1, encode_extra_data({"pv:credits": CREDITS_FINAL_PAYLOAD, "pv:intros": NATIVE_INTROS}))

    @pytest.mark.parametrize("redetect", ["keep_plex", "restore"])
    def test_a_type_plex_replaced_is_kept_only_when_set_to_keep(self, tmp_path, sql_log, redetect):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder)
        pub = _publisher(tmp_path, folder, redetect=redetect)
        _write_one(pub, [INTRO, CREDITS_FINAL])
        self._plex_redetects_the_intro(db)
        sql_log.clear()

        ours = _write_one(pub, [INTRO, CREDITS_FINAL], previous=[INTRO, CREDITS_FINAL])

        if redetect == "keep_plex":
            assert (ours, pub.result.kept_types, pub.result.changed) == ([CREDITS_FINAL], {T.INTRO}, False)
            assert _served(db) == [self.NATIVE_INTRO, (T.CREDITS, 1_299_000, DUR)]
            assert not [sql for sql in sql_log if sql.startswith("BEGIN")]  # not even the write lock
            assert json.loads(_rows(db, "SELECT extra_data FROM media_parts")[0][0])["pv:intros"] == NATIVE_INTROS
        else:
            assert (ours, pub.result.kept_types, pub.result.changed) == ([INTRO, CREDITS_FINAL], frozenset(), True)
            assert _served(db) == [(T.INTRO, 11_000, 37_000), (T.CREDITS, 1_299_000, DUR)]

    @pytest.mark.parametrize("redetect", ["keep_plex", "restore"])
    def test_a_kept_type_stays_plexs_without_our_record_of_it(self, tmp_path, redetect):
        # Later runs: the item record no longer lists the kept intro, only kept_types says it is Plex's.
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder)
        pub = _publisher(tmp_path, folder, redetect=redetect)
        _write_one(pub, [CREDITS_FINAL])
        self._plex_redetects_the_intro(db)

        ours = pub.write(
            "7",
            [INTRO, CREDITS_FINAL],
            previous=[CREDITS_FINAL],
            duration_ms=DUR,
            canonical_path="/data/tv/S01E01.mkv",
            kept_types=frozenset({T.INTRO}),
        )

        kept = redetect == "keep_plex"
        assert ours == ([CREDITS_FINAL] if kept else [INTRO, CREDITS_FINAL])
        assert pub.result.kept_types == ({T.INTRO} if kept else frozenset())
        assert _served(db)[0] == (self.NATIVE_INTRO if kept else (T.INTRO, 11_000, 37_000))

    def test_kept_ends_once_plex_has_no_rows_of_the_type(self, tmp_path):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder)
        pub = _publisher(tmp_path, folder, redetect="keep_plex")
        ours = pub.write(
            "7", [INTRO], previous=[], duration_ms=DUR, canonical_path="/data/tv/S01E01.mkv", kept_types={T.INTRO}
        )
        assert (ours, pub.result.kept_types) == ([INTRO], frozenset())
        assert _served(db) == [(T.INTRO, 11_000, 37_000)]

    @pytest.mark.parametrize(
        ("redetect", "native", "own_previous", "ours", "kept", "served_intro"),
        [
            # Nothing of ours recorded: Plex's intro is kept (it may be Plex's own, or ours before markers.db was
            # reset).
            ("keep_plex", (990, 29_306), None, [], {T.INTRO}, (990, 29_306)),
            ("restore", (990, 29_306), None, [INTRO], frozenset(), (11_000, 37_000)),
            # Rows that already show the decision are ours.
            ("keep_plex", (11_000, 37_000), None, [INTRO], frozenset(), (11_000, 37_000)),
            # Rows that show what this file published on its item before a merge are ours too.
            (
                "keep_plex",
                (5_000, 9_000),
                [Marker(T.INTRO, 5_000, 9_000, ("a",))],
                [INTRO],
                frozenset(),
                (11_000, 37_000),
            ),
        ],
        ids=["keep-plexs", "restore-plexs", "keep-already-ours", "keep-ours-before-a-merge"],
    )
    def test_a_first_publish_onto_plexs_rows_follows_the_setting(
        self, tmp_path, redetect, native, own_previous, ours, kept, served_intro
    ):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder)
        _insert_taggings(db, (7, 563, 0, "intro", *native, INTRO_ROW_EXTRA))
        pub = _publisher(tmp_path, folder, redetect=redetect)
        assert (_write_one(pub, [INTRO], own_previous=own_previous), pub.result.kept_types) == (ours, kept)
        assert _served(db) == [(T.INTRO, *served_intro)]

    def test_plexs_rows_of_a_type_we_dont_show_are_left_alone_and_not_recorded_as_kept(self, tmp_path):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder)
        _insert_taggings(db, (7, 563, 0, "credits", 1_182_721, 1_212_721, CREDITS_ROW_EXTRA))
        pub = _publisher(tmp_path, folder, redetect="keep_plex")
        assert (_write_one(pub, [INTRO]), pub.result.kept_types) == ([INTRO], frozenset())
        assert _served(db) == [(T.INTRO, 11_000, 37_000), (T.CREDITS, 1_184_721, 1_210_721)]

    @pytest.mark.parametrize(
        ("others", "previous"),
        [([], []), ([INTRO], []), ([INTRO], [INTRO])],
        ids=["movie", "episode-first-run", "episode-later-run"],
    )
    def test_a_type_left_undecided_for_plexs_own_leaves_the_item_as_deciding_it_would(self, tmp_path, others, previous):
        # The pipeline doesn't read a file for a type every server keeps its own of, so
        # that type reaches the write undecided. The item must come out byte for byte as when it was decided and kept.
        def item_after(name, markers):
            folder = tmp_path / name / "Plex Media Server"
            db = _make_db(folder)
            _insert_taggings(db, (7, 563, 0, "credits", 1_154_521, 1_188_521, CREDITS_ROW_EXTRA))
            _set_part_extra(db, 1, encode_extra_data({"pv:credits": NATIVE_CREDITS}))
            pub = _publisher(tmp_path / name, folder, redetect="keep_plex")
            if previous:
                _write_one(pub, previous)  # our intro from an earlier run
            ours = _write_one(pub, markers, previous=previous)
            taggings = _rows(db, "SELECT [index], text, time_offset, end_time_offset, extra_data FROM taggings")
            parts = _rows(db, "SELECT id, file, extra_data FROM media_parts ORDER BY id")
            return (ours, pub.result.changed, sorted(taggings), parts), pub.result.kept_types

        decided, kept_when_decided = item_after("decided", [*others, CREDITS_NONFINAL])
        undecided, kept_when_undecided = item_after("undecided", others)

        assert decided == undecided
        assert (0, "credits", 1_154_521, 1_188_521, CREDITS_ROW_EXTRA) in undecided[2]  # Plex's row, untouched
        assert json.loads(undecided[3][0][2])["pv:credits"] == NATIVE_CREDITS
        # Only this app's record differs: a type it never decided isn't recorded as kept.
        assert (kept_when_decided, kept_when_undecided) == ({T.CREDITS}, frozenset())

    def test_a_plex_row_matching_our_decision_isnt_newly_kept_when_the_record_is_stale(self, tmp_path):
        # The record says the old intro while Plex already shows the new one (recording failed after the COMMIT).
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder)
        pub = _publisher(tmp_path, folder, redetect="keep_plex")
        _write_one(pub, [INTRO])
        newer = Marker(T.INTRO, 12_000, 40_000, ("a",))
        _write_one(pub, [newer], previous=[INTRO])
        assert (_write_one(pub, [newer], previous=[INTRO]), pub.result.kept_types) == ([newer], frozenset())
        assert _served(db) == [(T.INTRO, 12_000, 40_000)]

    @pytest.mark.parametrize(
        ("redetect", "rows", "kept"),
        [("keep_plex", True, {T.INTRO}), ("keep_plex", False, frozenset()), ("restore", True, frozenset())],
        ids=["keep-rows", "keep-no-rows", "restore"],
    )
    def test_nothing_to_write_still_reads_the_rows_of_a_kept_type(self, tmp_path, redetect, rows, kept):
        # No early return while a type is kept, so one Plex no longer shows is released.
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder)
        if rows:
            _insert_taggings(db, (7, 563, 0, "intro", 990, 29_306, INTRO_ROW_EXTRA))
        pub = _publisher(tmp_path, folder, redetect=redetect)
        ours = pub.write(
            "7", [], previous=[], duration_ms=DUR, canonical_path="/data/tv/S01E01.mkv", kept_types={T.INTRO}
        )
        assert (ours, pub.result.kept_types, pub.result.changed) == ([], kept, False)

    # Plex's credits start and end after the 2498304 ms file does, so they can never fire.
    # Ours, from the credit text, start at 2464 s.
    BONES_DUR = 2_498_304
    BONES_LIMITS = FileLimits(BONES_DUR)
    OUR_BONES_CREDITS = Marker(T.CREDITS, 2_464_000, BONES_DUR, ("credits_text",))
    # Stored 2 s before where Plex serves them (Plex serves credits 2578083–2615648 ms).
    BONES_PLEX_CREDITS = (7, 563, 0, "credits", 2_576_083, 2_615_648, CREDITS_FINAL_ROW_EXTRA)
    SANE_PLEX_CREDITS = (7, 563, 0, "credits", 2_466_000, BONES_DUR, CREDITS_FINAL_ROW_EXTRA)

    @staticmethod
    def _tagging(row: tuple) -> codec.TaggingRow:
        _item, _tag, index, text, start, end, extra = row
        return codec.TaggingRow(1, index, text, start, end, None, extra)

    @pytest.mark.parametrize("kept_before", [frozenset(), frozenset({T.CREDITS})], ids=["first-write", "kept-before"])
    def test_plexs_marker_that_cant_be_right_is_not_kept(self, kept_before):
        rows = [self._tagging(self.BONES_PLEX_CREDITS)]
        wanted = [self.OUR_BONES_CREDITS]

        kept = plan_mod.types_to_keep(rows, wanted, [], [], kept_before, True, limits=self.BONES_LIMITS)

        assert kept == frozenset()

    def test_plexs_marker_that_can_be_right_is_still_kept(self):
        rows = [self._tagging(self.SANE_PLEX_CREDITS)]

        kept = plan_mod.types_to_keep(
            rows, [self.OUR_BONES_CREDITS], [], [], frozenset(), True, limits=self.BONES_LIMITS
        )

        assert kept == frozenset({T.CREDITS})

    def test_plexs_movie_credits_twenty_minutes_before_the_end_are_kept(self):
        # Only an impossible marker is refused: our 900 s movie cap is a rule for our own answers.
        movie_dur = 7_200_000
        row = self._tagging((7, 563, 0, "credits", movie_dur - 1_202_000, movie_dur, CREDITS_FINAL_ROW_EXTRA))
        ours = Marker(T.CREDITS, movie_dur - 600_000, movie_dur, ("credits_text",))

        kept = plan_mod.types_to_keep([row], [ours], [], [], frozenset(), True, limits=FileLimits(movie_dur))

        assert kept == frozenset({T.CREDITS})

    def test_one_sane_row_keeps_the_type_beside_an_impossible_one(self):
        rows = [self._tagging(self.SANE_PLEX_CREDITS), self._tagging(self.BONES_PLEX_CREDITS)]

        kept = plan_mod.types_to_keep(
            rows, [self.OUR_BONES_CREDITS], [], [], frozenset(), True, limits=self.BONES_LIMITS
        )

        assert kept == frozenset({T.CREDITS})

    def test_without_the_files_limits_plexs_marker_is_kept_as_before(self):
        # An app older than its agent sends no limits: nothing to check against.
        rows = [self._tagging(self.BONES_PLEX_CREDITS)]
        assert plan_mod.types_to_keep(rows, [self.OUR_BONES_CREDITS], [], [], frozenset(), True) == {T.CREDITS}

    @pytest.mark.parametrize(
        ("plex_row", "ours", "kept", "served"),
        [
            (BONES_PLEX_CREDITS, [OUR_BONES_CREDITS], frozenset(), [(T.CREDITS, 2_464_000, BONES_DUR)]),
            (SANE_PLEX_CREDITS, [], frozenset({T.CREDITS}), [(T.CREDITS, 2_468_000, BONES_DUR)]),
            (
                (SANE_PLEX_CREDITS, BONES_PLEX_CREDITS),
                [],
                frozenset({T.CREDITS}),
                [(T.CREDITS, 2_468_000, BONES_DUR), (T.CREDITS, 2_578_083, 2_615_648)],
            ),
        ],
        ids=["impossible-plex-credits-get-ours", "sane-plex-credits-are-kept", "one-sane-row-keeps-both"],
    )
    def test_the_write_shows_ours_only_where_plexs_cant_be_right(self, tmp_path, plex_row, ours, kept, served):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder)
        rows = plex_row if isinstance(plex_row[0], tuple) else (plex_row,)
        _insert_taggings(db, *((row[0], row[1], index, *row[3:]) for index, row in enumerate(rows)))
        pub = _publisher(tmp_path, folder, redetect="keep_plex")

        written = pub.write(
            "7",
            [self.OUR_BONES_CREDITS],
            previous=[],
            duration_ms=self.BONES_DUR,
            canonical_path="/data/tv/S01E01.mkv",
            limits=self.BONES_LIMITS,
        )

        assert (written, pub.result.kept_types) == (ours, kept)
        assert _served(db) == served

    def test_a_locked_type_replaces_an_impossible_plex_row_without_calling_it_plexs_own(self, tmp_path):
        # The lock wins anyway; an impossible row was never what "Keep Plex's" would keep, so nothing was replaced of
        # Plex's own and the row doesn't say so.
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder)
        _insert_taggings(db, self.BONES_PLEX_CREDITS)
        pub = _publisher(tmp_path, folder, redetect="keep_plex")
        locked = Marker(T.CREDITS, 2_464_000, self.BONES_DUR, ("user",), locked=True)

        written = pub.write(
            "7",
            [locked],
            previous=[],
            duration_ms=self.BONES_DUR,
            canonical_path="/data/tv/S01E01.mkv",
            limits=self.BONES_LIMITS,
        )

        assert (written, pub.result.kept_types, pub.result.replaced_own) == ([locked], frozenset(), frozenset())
        assert _served(db) == [(T.CREDITS, 2_464_000, self.BONES_DUR)]

    def test_read_back_reports_a_kept_type_plex_no_longer_shows(self, tmp_path):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder)
        pub = _publisher(tmp_path, folder, redetect="keep_plex")
        _write_one(pub, [CREDITS_FINAL])
        assert pub.shows("7", [CREDITS_FINAL], kept_types=frozenset({T.INTRO})) is Shown.MISSING
        assert pub.shows("7", [], kept_types=frozenset({T.INTRO})) is Shown.MISSING
        self._plex_redetects_the_intro(db)
        assert pub.shows("7", [CREDITS_FINAL], kept_types=frozenset({T.INTRO})) is Shown.OURS
        assert pub.shows("7", [], kept_types=frozenset({T.INTRO})) is Shown.OURS
        assert pub.shows("7", [INTRO, CREDITS_FINAL]) is Shown.REPLACED


class TestNotMadeForThisFile:
    """Plex's markers belong to the metadata item, so they outlive a file replacement (markers detected against the old
    Blu-ray files stay after Sonarr replaces them). A type's rows are stale when BOTH hold: no live part carries Plex's
    own detection record of them (``pv:intros`` / ``pv:credits`` holding those times), and every row was created before
    every live part was last updated (the
    file's mtime)."""

    BONES_DUR = 2_498_304
    MARKERS_AT = int(datetime(2025, 6, 17, 6, 46, 56, tzinfo=UTC).timestamp())
    PART_UPDATED = int(datetime(2026, 9, 23, 22, 49, 42, tzinfo=UTC).timestamp())
    BONES_INTRO = (7, 563, 0, "intro", 322_622, 354_901, INTRO_ROW_EXTRA)  # can be right: stale only
    BONES_CREDITS = (7, 563, 1, "credits", 2_578_083, 2_615_648, CREDITS_FINAL_ROW_EXTRA)  # past the end too
    OUR_INTRO = Marker(T.INTRO, 60_000, 95_000, ("season_audio",))
    INTRO_RECORD = (
        '{"MediaPartMarkersArray":{"attributeName":"intros","version":5,'
        '"MediaPartMarker":[{"startTimeOffset":322622,"endTimeOffset":354901}]}}'
    )
    OTHER_INTRO_RECORD = INTRO_RECORD.replace("322622", "300000")

    def _item(self, tmp_path, *rows, created_at=MARKERS_AT, updated_at=PART_UPDATED, record=None, parts=None):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder, **({"parts": parts} if parts else {}))
        ids = _insert_taggings(db, *rows)
        for row_id in ids:
            _exec(db, "UPDATE taggings SET created_at=? WHERE id=?", created_at, row_id)
        _exec(db, "UPDATE media_parts SET updated_at=?", updated_at)
        if record is not None:
            _set_part_extra(db, 1, encode_extra_data({"pv:intros": record}))
        return folder, db

    def _read(self, db) -> frozenset:
        return database_mod.LocalPlexDb(lambda: str(db)).read_item(7, deadline=time.monotonic() + 5).stale_types

    @pytest.mark.parametrize(
        ("changes", "stale"),
        [
            ({}, frozenset({T.INTRO})),  # no record, markers older than the file
            ({"record": INTRO_RECORD}, frozenset()),  # Plex's own record of them: made for this file
            ({"record": OTHER_INTRO_RECORD}, frozenset({T.INTRO})),  # a record of other times isn't theirs
            ({"created_at": PART_UPDATED + 3600}, frozenset()),  # tagged after the file changed: fresh
            ({"created_at": PART_UPDATED - 30}, frozenset()),  # within a minute of it: can't tell, fresh
            ({"updated_at": None}, frozenset()),  # the file's time unknown: fresh
            ({"created_at": None}, frozenset()),  # the rows' time unknown: fresh
            ({"record": '{"MediaPartMarkersArray":'}, frozenset()),  # a record this code can't read: fresh
        ],
        ids=[
            "bones-stale",
            "own-record",
            "record-of-other-times",
            "tagged-after-the-file",
            "within-a-minute",
            "no-file-time",
            "no-row-time",
            "unreadable-record",
        ],
    )
    def test_which_types_were_made_for_an_earlier_file(self, tmp_path, changes, stale):
        _folder, db = self._item(tmp_path, self.BONES_INTRO, **changes)
        assert self._read(db) == stale

    def test_final_credits_with_plexs_record_are_fresh(self, tmp_path):
        # The record is compared as stored (time_offset/end_time_offset against startTimeOffset/endTimeOffset), so a
        # row flagged final and an entry that isn't still match.
        record = (
            '{"MediaPartMarkersArray":{"attributeName":"credits","version":4,'
            '"MediaPartMarker":[{"startTimeOffset":2400000,"endTimeOffset":2498304}]}}'
        )
        row = (7, 563, 0, "credits", 2_400_000, 2_498_304, CREDITS_FINAL_ROW_EXTRA)
        _folder, db = self._item(tmp_path, row)
        _set_part_extra(db, 1, encode_extra_data({"pv:credits": record}))
        assert self._read(db) == frozenset()

    @pytest.mark.parametrize("updated_at", [0, -1], ids=["zero", "negative"])
    def test_a_file_time_of_zero_or_less_is_unknown(self, tmp_path, updated_at):
        _folder, db = self._item(tmp_path, self.BONES_INTRO, updated_at=updated_at, created_at=-100)
        assert self._read(db) == frozenset()

    def test_a_version_updated_before_the_markers_keeps_them_fresh(self, tmp_path):
        # Older than every live file, not just one: a version added later doesn't make the others' markers stale.
        parts = (("/data/tv/S01E01.mkv", None), ("/data/tv/S01E01.720p.mkv", None))
        _folder, db = self._item(tmp_path, self.BONES_INTRO, parts=parts)
        _exec(db, "UPDATE media_parts SET updated_at=? WHERE id=2", self.MARKERS_AT - 86_400)
        assert self._read(db) == frozenset()

    def test_each_type_is_judged_on_its_own(self, tmp_path):
        _folder, db = self._item(tmp_path, self.BONES_INTRO, self.BONES_CREDITS, record=self.INTRO_RECORD)
        assert self._read(db) == frozenset({T.CREDITS})

    def test_the_publisher_answers_for_the_pipeline(self, tmp_path):
        folder, _db = self._item(tmp_path, self.BONES_INTRO)
        pub = _publisher(tmp_path, folder, redetect="keep_plex")
        assert pub.types_not_made_for_file("7") == frozenset({T.INTRO})
        assert pub.types_not_made_for_file("not-a-rating-key") is None

    def test_a_busy_database_cant_tell(self, tmp_path, monkeypatch):
        monkeypatch.setattr(plex_db, "STALE_READ_WAIT_S", 0.3)
        folder, db = self._item(tmp_path, self.BONES_INTRO)
        pub = _publisher(tmp_path, folder, redetect="keep_plex")
        lock = locks.db_lock(str(db))
        lock.acquire()
        try:
            assert pub.types_not_made_for_file("7") is None
        finally:
            lock.release()

    def test_the_publishers_read_gives_up_quickly_on_a_busy_database(self, tmp_path, monkeypatch):
        # Asked before detection, for every Plex-kept file: a busy database means "can't tell", never a 120 s wait.
        monkeypatch.setattr(plex_db, "STALE_READ_WAIT_S", 0.5)
        folder, db = self._item(tmp_path, self.BONES_INTRO)
        pub = _publisher(tmp_path, folder, redetect="keep_plex")
        lock = locks.db_lock(str(db))
        lock.acquire()  # another task of ours holds the database
        start = time.monotonic()
        try:
            answer = pub.types_not_made_for_file("7")
        finally:
            lock.release()
        assert answer is None
        assert time.monotonic() - start < 30  # a job's wait for the database is 120 s

    def test_a_shorter_db_timeout_bounds_the_read(self, tmp_path, monkeypatch):
        # The Inspector builds its publisher with a shorter db_timeout_s: a page load waits that long, not the job's.
        monkeypatch.setattr(plex_db, "STALE_READ_WAIT_S", 30.0)
        folder, db = self._item(tmp_path, self.BONES_INTRO)
        pub = _publisher(tmp_path, folder, redetect="keep_plex")
        pub._db_timeout_s = 0.3
        lock = locks.db_lock(str(db))
        lock.acquire()
        start = time.monotonic()
        try:
            answer = pub.types_not_made_for_file("7")
        finally:
            lock.release()
        assert answer is None
        assert time.monotonic() - start < 15  # STALE_READ_WAIT_S here is 30 s

    def test_the_publishers_read_stops_when_the_job_is_cancelled(self, tmp_path, monkeypatch):
        monkeypatch.setattr(plex_db, "STALE_READ_WAIT_S", 30.0)
        folder, db = self._item(tmp_path, self.BONES_INTRO)
        pub = _publisher(tmp_path, folder, redetect="keep_plex")
        cancelled, answers = threading.Event(), []

        def ask():
            with cancellable_waits(cancelled.is_set):
                answers.append(pub.types_not_made_for_file("7"))

        lock = locks.db_lock(str(db))
        lock.acquire()
        try:
            reader = threading.Thread(target=ask)
            reader.start()
            time.sleep(0.3)
            cancelled.set()
            reader.join(10)  # STALE_READ_WAIT_S here is 30 s
            assert not reader.is_alive()
        finally:
            lock.release()
        assert answers == [None]

    @linux_mount_table
    def test_the_publisher_cant_tell_without_its_database(self, tmp_path):
        folder, _db = self._item(tmp_path, self.BONES_INTRO)
        pub = _publisher(tmp_path, folder, redetect="keep_plex", fs="nfs4")
        assert pub.types_not_made_for_file("7") is None

    @windows_only
    def test_the_publisher_cant_tell_without_its_database_on_windows(self, tmp_path, monkeypatch):
        folder, _db = self._item(tmp_path, self.BONES_INTRO)
        monkeypatch.setattr(winplatform, "drive_type", lambda _path: winplatform.DRIVE_REMOTE)
        assert _publisher(tmp_path, folder, redetect="keep_plex").types_not_made_for_file("7") is None

    @pytest.mark.parametrize(
        ("wanted", "kept_before", "kept"),
        [
            ([OUR_INTRO], frozenset(), frozenset()),  # stale and ours decided: ours replaces Plex's
            # Production's commonest case: kept by an earlier write, stale now, and ours decided: ours replaces it.
            ([OUR_INTRO], frozenset({T.INTRO}), frozenset()),
            ([], frozenset({T.INTRO}), frozenset({T.INTRO})),  # stale and nothing of ours: Plex's, close is better
        ],
        ids=["ours-decided", "kept-before-and-ours-decided", "no-answer-of-ours"],
    )
    def test_kept_types_give_up_a_stale_type_only_for_an_answer_of_ours(self, wanted, kept_before, kept):
        row = codec.TaggingRow(1, 0, "intro", 322_622, 354_901, None, INTRO_ROW_EXTRA, self.MARKERS_AT)

        answer = plan_mod.types_to_keep(
            [row], wanted, [], [], kept_before, True, limits=FileLimits(self.BONES_DUR), stale=frozenset({T.INTRO})
        )

        assert answer == kept

    def test_kept_types_keep_a_fresh_type(self):
        row = codec.TaggingRow(1, 0, "intro", 322_622, 354_901, None, INTRO_ROW_EXTRA, self.MARKERS_AT)
        kept = plan_mod.types_to_keep(
            [row], [self.OUR_INTRO], [], [], frozenset(), True, limits=FileLimits(self.BONES_DUR)
        )
        assert kept == frozenset({T.INTRO})

    def _write(self, tmp_path, folder, markers, **kwargs):
        pub = _publisher(tmp_path, folder, redetect="keep_plex")
        written = pub.write(
            "7",
            markers,
            previous=[],
            duration_ms=self.BONES_DUR,
            canonical_path="/data/tv/S01E01.mkv",
            limits=FileLimits(self.BONES_DUR),
            **kwargs,
        )
        return pub, written

    @pytest.mark.parametrize("kept_before", [frozenset(), frozenset({T.INTRO})], ids=["first-write", "kept-before"])
    def test_stale_plex_intro_gives_way_to_ours_and_says_so(self, tmp_path, kept_before):
        folder, db = self._item(tmp_path, self.BONES_INTRO)
        pub, written = self._write(tmp_path, folder, [self.OUR_INTRO], kept_types=kept_before)
        assert (written, pub.result.kept_types) == ([self.OUR_INTRO], frozenset())
        assert pub.result.replaced_stale == frozenset({T.INTRO})
        assert _served(db) == [(T.INTRO, 60_000, 95_000)]

    def test_stale_plex_intro_stays_without_an_answer_of_ours(self, tmp_path):
        folder, db = self._item(tmp_path, self.BONES_INTRO)
        pub, written = self._write(tmp_path, folder, [], kept_types=frozenset({T.INTRO}))
        assert (written, pub.result.kept_types) == ([], frozenset({T.INTRO}))
        assert _served(db) == [(T.INTRO, 322_622, 354_901)]

    def test_fresh_plex_intro_with_its_record_is_kept(self, tmp_path):
        folder, db = self._item(tmp_path, self.BONES_INTRO, record=self.INTRO_RECORD)
        pub, written = self._write(tmp_path, folder, [self.OUR_INTRO])
        assert (written, pub.result.kept_types) == ([], frozenset({T.INTRO}))
        assert pub.result.replaced_stale == frozenset()
        assert _served(db) == [(T.INTRO, 322_622, 354_901)]

    def test_stale_and_impossible_credits_are_never_kept(self, tmp_path):
        folder, db = self._item(tmp_path, self.BONES_CREDITS)
        ours = Marker(T.CREDITS, 2_464_000, self.BONES_DUR, ("credits_text",))
        pub, written = self._write(tmp_path, folder, [ours], kept_types=frozenset({T.CREDITS}))
        assert (written, pub.result.kept_types) == ([ours], frozenset())


class TestUnknownPrevious:
    """``previous=None``: our last publish failed, so nothing on the item is provably ours."""

    def _native(self, tmp_path):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder, parts=(("/data/tv/S01E01.mkv", _plex_json({"pv:credits": NATIVE_CREDITS})),))
        _insert_taggings(db, (7, 563, 0, "credits", 1_297_000, DUR, CREDITS_FINAL_ROW_EXTRA))
        return folder, db

    def test_wanted_types_are_written_and_others_left_alone(self, tmp_path):
        folder, db = self._native(tmp_path)
        assert _write_one(_publisher(tmp_path, folder), [INTRO], previous=None) == [INTRO]
        assert _rows(db, "SELECT [index], text, time_offset FROM taggings ORDER BY [index]") == [
            (0, "credits", 1_297_000),
            (1, "intro", 11_000),
        ]
        extra = json.loads(_rows(db, "SELECT extra_data FROM media_parts WHERE id=1")[0][0])
        assert extra["pv:credits"] == NATIVE_CREDITS and extra["pv:intros"] == INTRO_PAYLOAD

    def test_nothing_wanted_is_a_no_op(self, tmp_path, sql_log):
        folder, db = self._native(tmp_path)
        before = _rows(db, "SELECT * FROM taggings"), _rows(db, "SELECT extra_data FROM media_parts")
        assert _write_one(_publisher(tmp_path, folder), [], previous=None) == []
        assert sql_log == []
        assert (_rows(db, "SELECT * FROM taggings"), _rows(db, "SELECT extra_data FROM media_parts")) == before
