"""Removing markers, ours or Plex's, and files Plex measured as cut short."""

from __future__ import annotations

import dataclasses
import json
import sqlite3
import time

import pytest

from media_preview_generator.markers.decide_model import FileLimits
from media_preview_generator.markers.models import Marker
from media_preview_generator.markers.publishers.base import (
    Capability,
    ItemNotFoundError,
    PublishError,
)
from media_preview_generator.plex_db import database as database_mod
from media_preview_generator.plex_db import plan as plan_mod
from media_preview_generator.plex_db.codec import encode_extra_data, merge_part_extra_data
from media_preview_generator.plex_db.database import LocalPlexDb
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
    _part_markers,
    _publisher,
    _rows,
    _served,
    _set_part_extra,
    _write_one,
    _writes,
)
from tests.markers.plex_db_publisher_helpers import (
    CREDITS_FINAL,
    CREDITS_FINAL_PAYLOAD,
    INTRO,
    INTRO_PAYLOAD,
    T,
    _committed_once_the_publisher_asks_for_the_lock,
    _plex_json,
    short_wait_slice,  # noqa: F401 - fixtures
)

pytestmark = pytest.mark.usefixtures("plex_holds_the_database")


class TestRemoval:
    """Removing a type we published removes only what is still ours."""

    def _published(self, tmp_path):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder)
        pub = _publisher(tmp_path, folder)
        _write_one(pub, [INTRO, CREDITS_FINAL])
        return db, pub

    @pytest.mark.parametrize(
        ("rows_redetected", "key_redetected"),
        [(False, False), (True, False), (False, True), (True, True)],
        ids=["all-ours", "rows-redetected", "key-redetected", "both-redetected"],
    )
    def test_only_rows_and_key_still_equal_to_ours_are_removed(self, tmp_path, rows_redetected, key_redetected):
        db, pub = self._published(tmp_path)
        if rows_redetected:
            _exec(
                db,
                "UPDATE taggings SET time_offset=1264953, end_time_offset=1296953, extra_data=? WHERE text='credits'",
                CREDITS_ROW_EXTRA,
            )
        if key_redetected:
            extra = json.loads(_rows(db, "SELECT extra_data FROM media_parts WHERE id=1")[0][0])
            extra["pv:credits"] = NATIVE_CREDITS
            _set_part_extra(db, 1, encode_extra_data(extra))
        _write_one(pub, [INTRO], previous=[INTRO, CREDITS_FINAL])
        credits_rows = _rows(db, "SELECT time_offset, end_time_offset, extra_data FROM taggings WHERE text='credits'")
        assert credits_rows == ([(1264953, 1296953, CREDITS_ROW_EXTRA)] if rows_redetected else [])
        extra = json.loads(_rows(db, "SELECT extra_data FROM media_parts WHERE id=1")[0][0])
        assert extra.get("pv:credits") == (NATIVE_CREDITS if key_redetected else None)
        assert extra["pv:intros"] == INTRO_PAYLOAD

    @pytest.mark.parametrize(
        ("published", "duration_now"),
        [
            (CREDITS_FINAL, DUR + 60_000),  # was final; the new duration would call it not final
            (Marker(T.CREDITS, 1_200_000, DUR - 60_000, ("chapters",)), DUR - 60_000),  # the other way round
            (CREDITS_FINAL, None),
        ],
        ids=["file-60s-longer", "file-60s-shorter", "duration-unknown"],
    )
    def test_removal_compares_served_times_whatever_the_duration_is_now(self, tmp_path, published, duration_now):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder)
        pub = _publisher(tmp_path, folder)
        _write_one(pub, [INTRO, published])
        _write_one(pub, [INTRO], previous=[INTRO, published], duration_ms=duration_now)
        assert _rows(db, "SELECT text FROM taggings") == [("intro",)]
        extra = json.loads(_rows(db, "SELECT extra_data FROM media_parts WHERE id=1")[0][0])
        assert "pv:credits" not in extra and extra["pv:intros"] == INTRO_PAYLOAD

    @pytest.mark.parametrize("duration_now", [DUR + 60_000, DUR - 60_000, None])
    def test_merge_removes_our_key_whatever_the_duration_is_now(self, duration_now):
        existing = _plex_json({"pv:credits": CREDITS_FINAL_PAYLOAD, "ma:container": "mkv"})
        out = json.loads(merge_part_extra_data(existing, [], {T.CREDITS}, duration_now, previous=[CREDITS_FINAL]))
        assert out == {"ma:container": "mkv", "url": "ma%3Acontainer=mkv"}

    def test_redetected_row_with_our_times_but_other_flags_stays(self, tmp_path):
        db, pub = self._published(tmp_path)
        _exec(db, "UPDATE taggings SET extra_data=? WHERE text='credits'", CREDITS_ROW_EXTRA)  # Plex: not final
        _write_one(pub, [INTRO], previous=[INTRO, CREDITS_FINAL])
        assert _rows(db, "SELECT time_offset, end_time_offset, extra_data FROM taggings WHERE text='credits'") == [
            (1_297_000, DUR, CREDITS_ROW_EXTRA)
        ]

    def test_removing_everything_leaves_only_the_url_field(self, tmp_path):
        db, pub = self._published(tmp_path)
        _write_one(pub, [], previous=[INTRO, CREDITS_FINAL])
        assert _rows(db, "SELECT COUNT(*) FROM taggings")[0][0] == 0
        extra = json.loads(_rows(db, "SELECT extra_data FROM media_parts WHERE id=1")[0][0])
        assert extra == {"url": ""}


class TestRemoveServerMarkers:
    """Remove Plex's own rows of the asked types for one item: ours and locked types are never touched."""

    PLEX_INTRO = (T.INTRO, 990, 29_306)

    @staticmethod
    def _db_with_ours_and_plexs_intro(tmp_path, *, redetect="restore", **publisher_kwargs):
        """Ours: credits. Plex's own: an intro (rows and the part's pv key), written after ours."""
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder)
        pub = _publisher(tmp_path, folder, redetect=redetect, **publisher_kwargs)
        _write_one(pub, [CREDITS_FINAL])
        _insert_taggings(db, (7, 563, 1, "intro", 990, 29_306, INTRO_ROW_EXTRA))
        _set_part_extra(db, 1, encode_extra_data({"pv:credits": CREDITS_FINAL_PAYLOAD, "pv:intros": NATIVE_INTROS}))
        return db, pub

    def test_plex_s_own_rows_go_and_ours_stay(self, tmp_path):
        db, pub = self._db_with_ours_and_plexs_intro(tmp_path)

        removed = pub.remove_server_markers("7", {T.INTRO, T.CREDITS}, previous=[CREDITS_FINAL])

        assert removed == {T.INTRO}
        assert _served(db) == [(T.CREDITS, 1_299_000, DUR)]
        assert _rows(db, "SELECT [index], text FROM taggings") == [(0, "credits")]
        extra = json.loads(_rows(db, "SELECT extra_data FROM media_parts")[0][0])
        assert "pv:intros" not in extra
        assert extra["pv:credits"] == CREDITS_FINAL_PAYLOAD

    def test_a_foreign_row_of_the_type_goes_when_prior_is_what_a_use_ours_publish_recorded(self, tmp_path):
        # A use-ours send records our markers unlocked (the locked copies were for the send only), so a Plex row of the
        # same type that isn't one of ours is removed like on any file.
        db, pub = self._db_with_ours_and_plexs_intro(tmp_path)
        _insert_taggings(db, (7, 563, 2, "credits", 1_000_000, 1_100_000, CREDITS_FINAL_ROW_EXTRA))

        removed = pub.remove_server_markers("7", {T.CREDITS}, previous=[CREDITS_FINAL])

        assert removed == {T.CREDITS}
        assert [row for row in _served(db) if row[0] is T.CREDITS] == [(T.CREDITS, 1_299_000, DUR)]

    def test_only_the_asked_types_go_and_nothing_of_plex_s_means_no_write(self, tmp_path, sql_log):
        db, pub = self._db_with_ours_and_plexs_intro(tmp_path)
        sql_log.clear()

        removed = pub.remove_server_markers("7", {T.CREDITS}, previous=[CREDITS_FINAL])

        assert removed == frozenset()
        assert _served(db) == [self.PLEX_INTRO, (T.CREDITS, 1_299_000, DUR)]
        assert not [sql for sql in sql_log if sql.startswith("BEGIN")]
        assert not _writes(sql_log)

    @pytest.mark.parametrize(
        ("mtype", "locked"),
        [(T.CREDITS, CREDITS_FINAL), (T.INTRO, INTRO)],
        ids=["a-foreign-row-beside-ours", "the-only-row-is-plex-s"],
    )
    def test_a_type_the_user_locked_is_left_alone(self, tmp_path, mtype, locked):
        db, pub = self._db_with_ours_and_plexs_intro(tmp_path)
        _insert_taggings(db, (7, 563, 2, "credits", 1_000_000, 1_100_000, CREDITS_FINAL_ROW_EXTRA))
        before = _rows(db, "SELECT * FROM taggings")

        removed = pub.remove_server_markers("7", {mtype}, previous=[dataclasses.replace(locked, locked=True)])

        assert removed == frozenset()
        assert _rows(db, "SELECT * FROM taggings") == before

    def test_the_rows_left_are_numbered_again(self, tmp_path):
        db, pub = self._db_with_ours_and_plexs_intro(tmp_path)
        _insert_taggings(db, (7, 563, 2, "intro", 40_000, 50_000, INTRO_ROW_EXTRA))
        _exec(db, "UPDATE taggings SET [index]=5 WHERE text='credits'")

        pub.remove_server_markers("7", {T.INTRO}, previous=[CREDITS_FINAL])

        assert _rows(db, "SELECT [index], text FROM taggings") == [(0, "credits")]

    def test_rows_equal_to_ours_stay_and_others_of_the_type_go(self, tmp_path):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder)
        pub = _publisher(tmp_path, folder)
        _write_one(pub, [INTRO])
        _insert_taggings(db, (7, 563, 1, "intro", 40_000, 50_000, INTRO_ROW_EXTRA))

        removed = pub.remove_server_markers("7", {T.INTRO}, previous=[INTRO])

        assert removed == {T.INTRO}
        assert _served(db) == [(T.INTRO, 11_000, 37_000)]
        assert _part_markers(db, 1, "pv:intros") == [{"startTimeOffset": 11_000, "endTimeOffset": 37_000}]

    def test_without_a_record_nothing_is_removed(self, tmp_path):
        db, pub = self._db_with_ours_and_plexs_intro(tmp_path)
        before = _rows(db, "SELECT * FROM taggings")

        parts = pub._db.read_item(7, deadline=time.monotonic() + 5).parts
        with pytest.raises(PublishError, match="no record of what it sent Plex") as ei:
            pub._db.remove_own_rows(
                plan_mod.RemoveOwnRequest(7, parts, frozenset({T.INTRO}), None), deadline=time.monotonic() + 5
            )

        assert "Nothing was removed." in str(ei.value)
        assert _rows(db, "SELECT * FROM taggings") == before

    def test_a_record_of_sending_nothing_makes_every_row_of_the_type_plex_s(self, tmp_path):
        db, pub = self._db_with_ours_and_plexs_intro(tmp_path)

        removed = pub.remove_server_markers("7", {T.INTRO, T.CREDITS}, previous=[])

        assert removed == {T.INTRO, T.CREDITS}
        assert _served(db) == []

    def test_a_none_prior_given_directly_to_the_database_removes_nothing(self, tmp_path):
        db, pub = self._db_with_ours_and_plexs_intro(tmp_path)
        item = pub._db.read_item(7, deadline=time.monotonic() + 5)
        before = _rows(db, "SELECT * FROM taggings")

        with pytest.raises(PublishError):
            pub._db.remove_own_rows(
                plan_mod.RemoveOwnRequest(7, item.parts, frozenset({T.INTRO}), None), deadline=time.monotonic() + 5
            )

        assert _rows(db, "SELECT * FROM taggings") == before

    def test_the_delete_only_reaches_this_items_marker_rows(self, tmp_path):
        db, pub = self._db_with_ours_and_plexs_intro(tmp_path)
        other_item, other_tag, ad = _insert_taggings(
            db,
            (8, 563, 0, "intro", 1, 2, INTRO_ROW_EXTRA),
            (7, 999, 0, "intro", 3, 4, INTRO_ROW_EXTRA),
            (7, 563, 5, "commercial", 5, 6, INTRO_ROW_EXTRA),
        )
        mine = _rows(db, "SELECT id FROM taggings WHERE metadata_item_id=7 AND text='intro' AND tag_id=563")[0][0]
        others = _rows(db, "SELECT * FROM taggings WHERE id IN (?,?,?)", other_item, other_tag, ad)
        plan = plan_mod.Plan([], [], [], [], [], frozenset(), frozenset(), deleted_ids=(mine, other_item, other_tag))
        with sqlite3.connect(db, isolation_level=None) as conn:
            conn.execute("BEGIN")
            database_mod.LocalPlexDb._apply_plan(conn, 7, 563, plan, 0)
            conn.execute("COMMIT")

        assert _rows(db, "SELECT id FROM taggings WHERE id=?", mine) == []
        assert _rows(db, "SELECT * FROM taggings WHERE id IN (?,?,?)", other_item, other_tag, ad) == others

    def test_a_removal_leaves_another_items_rows_and_this_items_other_kinds(self, tmp_path):
        db, pub = self._db_with_ours_and_plexs_intro(tmp_path)
        _insert_taggings(
            db,
            (8, 563, 0, "intro", 1, 2, INTRO_ROW_EXTRA),
            (7, 563, 5, "commercial", 5, 6, INTRO_ROW_EXTRA),
        )

        assert pub.remove_server_markers("7", {T.INTRO}, previous=[CREDITS_FINAL]) == {T.INTRO}

        assert _rows(db, "SELECT metadata_item_id, text FROM taggings ORDER BY metadata_item_id, text") == [
            (7, "commercial"),
            (7, "credits"),
            (8, "intro"),
        ]

    def test_keep_plex_s_does_not_stop_the_removal(self, tmp_path):
        db, pub = self._db_with_ours_and_plexs_intro(tmp_path, redetect="keep_plex")

        assert pub.remove_server_markers("7", {T.INTRO}, previous=[CREDITS_FINAL]) == {T.INTRO}
        assert _served(db) == [(T.CREDITS, 1_299_000, DUR)]

    def test_unconfirmed_database_writes_are_refused(self, tmp_path):
        db, _confirmed = self._db_with_ours_and_plexs_intro(tmp_path)
        pub = _publisher(tmp_path, tmp_path / "Plex Media Server", confirmed=None)
        before = _rows(db, "SELECT * FROM taggings")

        with pytest.raises(PublishError, match="aren't confirmed") as ei:
            pub.remove_server_markers("7", {T.INTRO}, previous=[])

        assert ei.value.state is Capability.NEEDS_CONFIRMATION
        assert str(ei.value) == ("Plex's database writes aren't confirmed. Confirm them on the Servers page first.")
        assert _rows(db, "SELECT * FROM taggings") == before

    def test_an_item_plex_does_not_have_is_not_found(self, tmp_path):
        _db, pub = self._db_with_ours_and_plexs_intro(tmp_path)

        with pytest.raises(ItemNotFoundError):
            pub.remove_server_markers("99", {T.INTRO}, previous=[])

    def test_rows_gone_by_the_time_the_lock_is_held_write_nothing(self, tmp_path, sql_log):
        db, pub = self._db_with_ours_and_plexs_intro(tmp_path)
        locker = sqlite3.connect(db, check_same_thread=False, isolation_level=None)
        locker.execute("BEGIN IMMEDIATE")  # Plex removing its own intro
        locker.execute("DELETE FROM taggings WHERE text='intro'")
        sql_log.clear()

        with _committed_once_the_publisher_asks_for_the_lock(locker):
            removed = pub.remove_server_markers("7", {T.INTRO}, previous=[CREDITS_FINAL])

        assert removed == frozenset()
        assert "BEGIN IMMEDIATE" in sql_log and "COMMIT" not in sql_log
        assert sql_log[-1] == "ROLLBACK"

    def test_a_sqlite_failure_mid_removal_rolls_back_and_says_why(self, tmp_path, monkeypatch):
        db, pub = self._db_with_ours_and_plexs_intro(tmp_path)
        before = _rows(db, "SELECT * FROM taggings"), _rows(db, "SELECT extra_data FROM media_parts")
        executed: list[str] = []
        original = LocalPlexDb._connect

        def connect(self, *, read_only, **kwargs):
            # Refuse the media_parts UPDATE, which runs after the DELETE.
            conn = original(self, read_only=read_only, **kwargs)
            conn.set_trace_callback(executed.append)
            conn.set_authorizer(
                lambda action, table, *_: (
                    sqlite3.SQLITE_DENY
                    if table == "media_parts" and action == sqlite3.SQLITE_UPDATE
                    else sqlite3.SQLITE_OK
                )
            )
            return conn

        monkeypatch.setattr(LocalPlexDb, "_connect", connect)
        with pytest.raises(PublishError, match="not authorized"):
            pub.remove_server_markers("7", {T.INTRO}, previous=[CREDITS_FINAL])

        assert any(sql.startswith("DELETE FROM taggings") for sql in executed)
        assert executed[-1] == "ROLLBACK"
        assert (_rows(db, "SELECT * FROM taggings"), _rows(db, "SELECT extra_data FROM media_parts")) == before

    def test_files_changed_under_the_lock_remove_nothing(self, tmp_path):
        db, pub = self._db_with_ours_and_plexs_intro(tmp_path)
        item = pub._db.read_item(7, deadline=time.monotonic() + 5)
        _exec(db, "UPDATE media_parts SET file='/data/tv/other.mkv'")

        with pytest.raises(PublishError):
            pub._db.remove_own_rows(
                plan_mod.RemoveOwnRequest(7, item.parts, frozenset({T.INTRO}), []), deadline=time.monotonic() + 5
            )

        assert _served(db)[0] == self.PLEX_INTRO


class TestCutShortServerLength:
    """A file Plex measured as shorter than its stated length (a cut-short download) gets no marker past Plex's end."""

    FILE_MS = 3_361_000
    PLEX_MS = 1_129_000
    FILE_SIZE = 1_500_000_000
    PATH = "/data/tv/S01E01.mkv"
    LIMITS = FileLimits(FILE_MS, FILE_SIZE)

    def _write(self, tmp_path, markers, *, plex_ms=PLEX_MS, plex_size=FILE_SIZE, previous=(), setup=None):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder)
        _exec(db, "UPDATE media_items SET duration=?", plex_ms)
        _exec(db, "UPDATE media_parts SET size=?", plex_size)
        pub = _publisher(tmp_path, folder)
        if setup is not None:
            setup(pub)
        ours = pub.write(
            "7",
            markers,
            previous=list(previous),
            duration_ms=self.FILE_MS,
            canonical_path=self.PATH,
            limits=self.LIMITS,
        )
        return db, ours

    def test_a_credits_marker_starting_past_plexs_end_is_not_written(self, tmp_path):
        past = Marker(T.CREDITS, 3_000_000, self.FILE_MS, ("credits_text",))

        db, ours = self._write(tmp_path, [INTRO, past])

        assert ours == [INTRO]
        assert [mtype for mtype, *_ in _served(db)] == [T.INTRO]

    def test_a_credits_marker_ending_past_plexs_end_ends_there(self, tmp_path):
        runs_over = Marker(T.CREDITS, 1_000_000, self.FILE_MS, ("credits_text",))

        db, ours = self._write(tmp_path, [runs_over])

        assert ours == [Marker(T.CREDITS, 1_000_000, self.PLEX_MS, ("credits_text",))]
        assert [(mtype, end) for mtype, _start, end in _served(db)] == [(T.CREDITS, self.PLEX_MS)]

    def test_the_intro_is_never_clamped(self, tmp_path):
        late_intro = Marker(T.INTRO, 1_100_000, 1_300_000, ("chapters",))

        _db, ours = self._write(tmp_path, [late_intro])

        assert ours == [late_intro]

    def test_a_marker_written_earlier_is_removed(self, tmp_path):
        past = Marker(T.CREDITS, 3_000_000, self.FILE_MS, ("credits_text",))
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder)
        pub = _publisher(tmp_path, folder)
        pub.write("7", [past], previous=[], duration_ms=self.FILE_MS, canonical_path=self.PATH, limits=self.LIMITS)
        assert [mtype for mtype, *_ in _served(db)] == [T.CREDITS]
        _exec(db, "UPDATE media_items SET duration=?", self.PLEX_MS)
        _exec(db, "UPDATE media_parts SET size=?", self.FILE_SIZE)

        ours = pub.write(
            "7", [past], previous=[past], duration_ms=self.FILE_MS, canonical_path=self.PATH, limits=self.LIMITS
        )

        assert ours == []
        assert _served(db) == []

    @pytest.mark.parametrize(
        "plex_ms",
        [FILE_MS, FILE_MS - 29_000, None, 0],
        ids=["equal", "within the slack", "unknown", "zero"],
    )
    def test_nothing_changes_when_plex_agrees_or_has_no_length(self, tmp_path, plex_ms):
        late = Marker(T.CREDITS, 3_000_000, self.FILE_MS, ("credits_text",))

        _db, ours = self._write(tmp_path, [late], plex_ms=plex_ms)

        assert ours == [late]

    def _two_versions(self, tmp_path, *, published_ms, other_ms):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder, parts=(("/data/tv/S01E01.mkv", None), ("/data/tv/S01E01 - 4K.mkv", None)))
        _exec(db, "UPDATE media_items SET duration=? WHERE id=1", published_ms)
        _exec(db, "UPDATE media_items SET duration=? WHERE id=2", other_ms)
        _exec(db, "UPDATE media_parts SET size=?", self.FILE_SIZE)
        return _publisher(tmp_path, folder)

    def test_only_the_published_versions_length_counts(self, tmp_path):
        pub = self._two_versions(tmp_path, published_ms=None, other_ms=self.PLEX_MS)
        late = Marker(T.CREDITS, 3_000_000, self.FILE_MS, ("credits_text",))

        ours = pub.write(
            "7", [late], previous=[], duration_ms=self.FILE_MS, canonical_path=self.PATH, limits=self.LIMITS
        )

        assert ours == [late]

    def test_a_shorter_published_version_clamps_whatever_the_others_are(self, tmp_path):
        pub = self._two_versions(tmp_path, published_ms=self.PLEX_MS, other_ms=self.FILE_MS)
        late = Marker(T.CREDITS, 3_000_000, self.FILE_MS, ("credits_text",))

        ours = pub.write(
            "7", [late], previous=[], duration_ms=self.FILE_MS, canonical_path=self.PATH, limits=self.LIMITS
        )

        assert ours == []

    @pytest.mark.parametrize("plex_size", [FILE_SIZE - 1, None, 0], ids=["differs", "unknown", "zero"])
    def test_a_length_measured_for_another_file_clamps_nothing(self, tmp_path, plex_size):
        # The cut-short file was replaced by the full copy and Plex hasn't looked at it again: its length is the old
        # one.
        late = Marker(T.CREDITS, 3_000_000, self.FILE_MS, ("credits_text",))

        _db, ours = self._write(tmp_path, [late], plex_size=plex_size)

        assert ours == [late]

    def test_nothing_is_clamped_without_the_files_size(self, tmp_path):
        late = Marker(T.CREDITS, 3_000_000, self.FILE_MS, ("credits_text",))
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder)
        _exec(db, "UPDATE media_items SET duration=?", self.PLEX_MS)
        _exec(db, "UPDATE media_parts SET size=?", self.FILE_SIZE)

        ours = _publisher(tmp_path, folder).write(
            "7",
            [late],
            previous=[],
            duration_ms=self.FILE_MS,
            canonical_path=self.PATH,
            limits=FileLimits(self.FILE_MS),
        )

        assert ours == [late]


class TestPartsFromAnOlderApp:
    def test_parts_without_a_length_or_size_are_the_same_files(self):
        fresh = [plan_mod.Part(1, 1, "/a.mkv", None, None, 5, 1_129_000, 123)]
        old = [plan_mod.Part(1, 1, "/a.mkv", None, None, None, None, None)]

        assert plan_mod.same_files_listed(old, fresh)
        assert plan_mod.same_files_listed(fresh, old)

    def test_a_write_from_an_older_app_goes_through(self, tmp_path):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder)
        _exec(db, "UPDATE media_items SET duration=?", TestCutShortServerLength.FILE_MS)
        # Neither a length, a size nor a file time in the request means "Plex changed the item's files".
        _exec(db, "UPDATE media_parts SET size=?, updated_at=?", TestCutShortServerLength.FILE_SIZE, 1_790_207_382)
        pub = _publisher(tmp_path, folder)
        item = pub._db.read_item(7, deadline=time.monotonic() + 5)
        old_parts = [p._replace(duration_ms=None, size=None, updated_at=None) for p in item.parts]
        request = plan_mod.WriteRequest(
            rating_key=7,
            parts=old_parts,
            wanted=[INTRO],
            prior=[],
            duration_ms=DUR,
            own_prior=[],
            calling_part_ids=(1,),
            kept_types=frozenset(),
            keep_plex=False,
        )

        result = pub._db.write_item(request, deadline=time.monotonic() + 5)

        assert result.ours == [INTRO]
        assert [mtype for mtype, *_ in _served(db)] == [T.INTRO]
