"""One Plex item with several versions: the marker set they share and the files a write records."""

from __future__ import annotations

import json
import sqlite3

import pytest

from media_preview_generator.marker_types import Marker
from media_preview_generator.plex_db import codec, locks
from media_preview_generator.plex_db.codec import encode_extra_data, merge_part_extra_data
from media_preview_generator.plex_db.errors import Capability, ItemNotFoundError, PublishError
from media_preview_generator.plex_db.plan import Shown
from tests.markers.plex_db_fixture import (
    CREDITS_ROW_EXTRA,
    DUR,
    INTRO_ROW_EXTRA,
    NATIVE_CREDITS,
    _exec,
    _insert_taggings,
    _make_db,
    _part_markers,
    _publisher,
    _rows,
    _set_part_extra,
    _write_one,
)
from tests.markers.plex_db_publisher_helpers import (
    CREDITS_FINAL,
    CREDITS_FINAL_PAYLOAD,
    INTRO,
    INTRO_PAYLOAD,
    T,
    _plex_json,
    short_wait_slice,  # noqa: F401 - fixtures
)

pytestmark = pytest.mark.usefixtures("plex_holds_the_database")


class TestMultiVersion:
    PARTS = (("/data/tv/S01E01 - 1080p.mkv", None), ("/data/tv/S01E01 - 2160p.mkv", None))

    def _write(self, tmp_path, sibling):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder, parts=self.PARTS)
        pub = _publisher(tmp_path, folder, sibling_markers=lambda path: sibling if path.endswith("2160p.mkv") else None)
        return db, pub

    def test_all_versions_agree_within_2s_writes_every_part(self, tmp_path):
        sibling = {T.INTRO: Marker(T.INTRO, 12_500, 38_900, ("chapters",))}
        db, pub = self._write(tmp_path, sibling)
        ours = pub.write("7", [INTRO], previous=[], duration_ms=DUR, canonical_path="/data/tv/S01E01 - 1080p.mkv")
        assert ours == [INTRO]  # the calling file's times
        assert [json.loads(r[0])["pv:intros"] for r in _rows(db, "SELECT extra_data FROM media_parts ORDER BY id")] == [
            INTRO_PAYLOAD,
            INTRO_PAYLOAD,
        ]
        assert _rows(db, "SELECT text, time_offset, end_time_offset FROM taggings") == [("intro", 11_000, 37_000)]

    def test_a_disagreeing_first_version_wins_over_the_calling_file(self, tmp_path):
        # Plex numbered the 2160p version first; its intro is 3 s later than the calling 1080p file's.
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder, parts=tuple(reversed(self.PARTS)))
        first = {T.INTRO: Marker(T.INTRO, 14_000, 40_000, ("chapters",))}
        pub = _publisher(tmp_path, folder, sibling_markers=lambda path: first if path.endswith("2160p.mkv") else None)
        ours = pub.write("7", [INTRO], previous=[], duration_ms=DUR, canonical_path="/data/tv/S01E01 - 1080p.mkv")
        assert [(m.type, m.start_ms, m.end_ms) for m in ours] == [(T.INTRO, 14_000, 40_000)]
        assert _rows(db, "SELECT text, time_offset, end_time_offset FROM taggings") == [("intro", 14_000, 40_000)]

    def test_stacked_parts_in_one_version_are_refused(self, tmp_path):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder)
        _exec(db, "INSERT INTO media_parts (id, media_item_id, file) VALUES (2, 1, '/data/tv/S01E01-cd2.mkv')")
        with pytest.raises(PublishError, match="stacked"):
            _publisher(tmp_path, folder).write(
                "7", [INTRO], previous=[], duration_ms=DUR, canonical_path="/data/tv/S01E01.mkv"
            )

    def test_part_paths_are_path_mapped_before_comparing(self, tmp_path):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder, parts=(("/plexmedia/tv/A.mkv", None), ("/plexmedia/tv/B.mkv", None)))
        seen = []
        sibling = {T.INTRO: INTRO}
        pub = _publisher(
            tmp_path,
            folder,
            mappings=[{"plex_prefix": "/plexmedia", "local_prefix": "/data"}],
            sibling_markers=lambda p: (seen.append(p), sibling)[1],
        )
        assert pub.write("7", [INTRO], previous=[], duration_ms=DUR, canonical_path="/data/tv/A.mkv") == [INTRO]
        assert seen == ["/data/tv/B.mkv"]
        assert [json.loads(r[0])["pv:intros"] for r in _rows(db, "SELECT extra_data FROM media_parts ORDER BY id")] == [
            INTRO_PAYLOAD,
            INTRO_PAYLOAD,
        ]

    def test_a_windows_plex_s_paths_find_the_app_s_file(self, tmp_path):
        # Plex on Windows stores D:\\ paths; the app maps them onto its own (forward-slash) paths.
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder, parts=((r"D:\Media\tv\A.mkv", None), (r"D:\Media\tv\B.mkv", None)))
        pub = _publisher(
            tmp_path,
            folder,
            mappings=[{"plex_prefix": "D:\\Media", "local_prefix": "/data"}],
            sibling_markers=lambda _p: None,
        )
        assert _write_one(pub, [INTRO], path="/data/tv/A.mkv") == [INTRO]
        assert _rows(db, "SELECT time_offset, end_time_offset FROM taggings") == [(11_000, 37_000)]


def _part_payload_for(marker):
    return json.loads(merge_part_extra_data(None, [marker], {marker.type}, DUR))[codec.PART_KEY[marker.type]]


class TestMultiVersionMatrix:
    A, B = "/data/tv/E - 1080p.mkv", "/data/tv/E - 2160p.mkv"

    def _db(self, tmp_path, files):
        folder = tmp_path / "Plex Media Server"
        return folder, _make_db(folder, parts=tuple((f, None) for f in files))

    def test_removal_publishes_when_the_other_version_is_decided_empty(self, tmp_path):
        folder, db = self._db(tmp_path, (self.A, self.B))
        _insert_taggings(db, (7, 563, 0, "intro", 11_000, 37_000, INTRO_ROW_EXTRA))
        _set_part_extra(db, 1, _plex_json({"pv:intros": INTRO_PAYLOAD}))
        _set_part_extra(db, 2, _plex_json({"pv:intros": INTRO_PAYLOAD}))
        pub = _publisher(tmp_path, folder, sibling_markers=lambda p: {} if p == self.B else None)
        assert _write_one(pub, [], previous=[INTRO], path=self.A) == []
        assert _rows(db, "SELECT COUNT(*) FROM taggings")[0][0] == 0
        assert _part_markers(db, 1, "pv:intros") is None and _part_markers(db, 2, "pv:intros") is None

    def test_item_without_our_file_is_not_found_even_if_its_file_agrees(self, tmp_path):
        folder, db = self._db(tmp_path, (self.B,))
        seen = []
        pub = _publisher(tmp_path, folder, sibling_markers=lambda p: (seen.append(p), {T.INTRO: INTRO})[1])
        with pytest.raises(ItemNotFoundError, match="path mappings"):
            _write_one(pub, [INTRO], path=self.A)
        assert seen == []
        assert _rows(db, "SELECT COUNT(*) FROM taggings")[0][0] == 0
        assert _rows(db, "SELECT extra_data FROM media_parts") == [(None,)]

    def test_multi_disk_mapping_looks_up_every_local_candidate(self, tmp_path):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder, parts=(("/plexmedia/tv/A.mkv", None), ("/plexmedia/tv/B.mkv", None)))
        seen = []
        decided = {"/disk2/tv/B.mkv": {T.INTRO: INTRO}}
        pub = _publisher(
            tmp_path,
            folder,
            mappings=[
                {"plex_prefix": "/plexmedia", "local_prefix": "/disk1"},
                {"plex_prefix": "/plexmedia", "local_prefix": "/disk2"},
            ],
            sibling_markers=lambda p: (seen.append(p), decided.get(p))[1],
        )
        assert _write_one(pub, [INTRO], path="/disk2/tv/A.mkv") == [INTRO]
        assert seen == ["/disk1/tv/B.mkv", "/disk2/tv/B.mkv"]
        assert _rows(db, "SELECT COUNT(*) FROM taggings")[0][0] == 1


class TestOptimizedVersions:
    OPTIMIZED = "/data/tv/Plex Versions/Optimized for TV/S01E01.mp4"

    @pytest.mark.parametrize(
        ("proxy_type", "path", "ordinary"),
        [
            (42, OPTIMIZED, False),
            (0, OPTIMIZED, True),
            (42, "/data/tv/S01E01 - 4K.mkv", True),
            (42, "/data/tv/My Plex Versions Backup/S01E01.mkv", True),  # a path component, not a substring
        ],
        ids=["optimized", "proxy-type-0", "proxy-type-outside-plex-versions", "plex-versions-inside-a-folder-name"],
    )
    def test_optimized_copies_are_rewritten_but_never_looked_up(self, tmp_path, proxy_type, path, ordinary):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder, parts=(("/data/tv/S01E01.mkv", None), (path, None)))
        _exec(db, "UPDATE media_items SET proxy_type=? WHERE id=2", proxy_type)
        seen = []
        pub = _publisher(tmp_path, folder, sibling_markers=lambda p: seen.append(p))
        assert _write_one(pub, [INTRO]) == [INTRO]
        # Only an ordinary version's decision is asked for (an undecided one takes no part); a transcode's never is.
        assert seen == ([path] if ordinary else [])
        assert [json.loads(r[0])["pv:intros"] for r in _rows(db, "SELECT extra_data FROM media_parts ORDER BY id")] == [
            INTRO_PAYLOAD,
            INTRO_PAYLOAD,
        ]

    def test_an_optimized_copy_alone_does_not_hold_our_file(self, tmp_path):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder, parts=((self.OPTIMIZED, None),))
        _exec(db, "UPDATE media_items SET proxy_type=42 WHERE id=1")
        with pytest.raises(ItemNotFoundError):
            _write_one(_publisher(tmp_path, folder), [INTRO], path=self.OPTIMIZED)


class TestVersionFiles:
    """The item's versions a write records (``PublishResult.item_files``) and the read-back compares with Plex's parts
    now."""

    A = "/data/tv/S01E01 - 1080p.mkv"
    B = "/data/tv/S01E01 - 2160p.mkv"
    OPTIMIZED = TestOptimizedVersions.OPTIMIZED

    @staticmethod
    def _add_part(db, part_id: int, path: str, *, proxy_type: int | None = None) -> None:
        _exec(db, "INSERT INTO media_items (id, metadata_item_id, proxy_type) VALUES (?, 7, ?)", part_id, proxy_type)
        _exec(db, "INSERT INTO media_parts (id, media_item_id, file) VALUES (?, ?, ?)", part_id, part_id, path)

    @pytest.mark.parametrize(
        ("change", "shown"),
        [
            ("none", Shown.OURS),
            ("version-added", Shown.VERSIONS_CHANGED),
            ("version-deleted", Shown.VERSIONS_CHANGED),
            ("optimized-copy-added", Shown.OURS),  # a transcode Plex made takes no part in the agreement
        ],
    )
    def test_read_back_compares_the_versions_the_write_recorded(self, tmp_path, change, shown):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder, parts=((self.B, None), (self.A, None)))  # Plex numbered the 2160p part first
        pub = _publisher(tmp_path, folder, sibling_markers=lambda _path: {T.INTRO: INTRO})
        assert _write_one(pub, [INTRO], path=self.A) == [INTRO]
        assert pub.result.item_files == (self.A, self.B)  # sorted, as markers.db stores them
        if change == "version-added":
            self._add_part(db, 3, "/data/tv/S01E01 - 720p.mkv")
        elif change == "version-deleted":
            _exec(db, "UPDATE media_parts SET deleted_at=1 WHERE id=1")
        elif change == "optimized-copy-added":
            self._add_part(db, 3, self.OPTIMIZED, proxy_type=42)
        assert pub.shows("7", [INTRO], item_files=(self.A, self.B)) is shown
        assert pub.shows("7", [INTRO], item_files=None) is Shown.OURS

    def test_an_optimized_copy_is_not_recorded_as_a_version(self, tmp_path):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder, parts=((self.A, None), (self.OPTIMIZED, None)))
        _exec(db, "UPDATE media_items SET proxy_type=42 WHERE id=2")
        pub = _publisher(tmp_path, folder)
        assert _write_one(pub, [INTRO], path=self.A) == [INTRO]
        assert pub.result.item_files == (self.A,)
        assert pub.shows("7", [INTRO], item_files=(self.A,)) is Shown.OURS

    def test_different_versions_are_reported_whatever_the_rows_show(self, tmp_path):
        folder = tmp_path / "Plex Media Server"
        _make_db(folder, parts=((self.A, None),))
        pub = _publisher(tmp_path, folder)
        assert pub.shows("7", [INTRO], item_files=(self.A,)) is Shown.MISSING  # no rows at all
        assert pub.shows("7", [INTRO], item_files=(self.A, self.B)) is Shown.VERSIONS_CHANGED
        assert pub.shows("7", [], kept_types=frozenset({T.INTRO}), item_files=()) is Shown.VERSIONS_CHANGED

    def test_an_item_without_live_files_is_told_apart_from_an_unknown_item(self, tmp_path):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder, parts=((self.A, None), (self.B, None)))
        pub = _publisher(tmp_path, folder)
        _exec(db, "UPDATE media_parts SET deleted_at=1 WHERE id=1")
        _exec(db, "UPDATE media_items SET deleted_at=1 WHERE id=2")
        with pytest.raises(ItemNotFoundError, match="Plex has no live files for this item"):
            _write_one(pub, [INTRO], path=self.A)
        with pytest.raises(ItemNotFoundError, match="Plex item 8 not found in the database"):
            _write_one(pub, [INTRO], path=self.A, item_id="8")

    def test_a_write_that_did_not_read_the_item_records_no_versions(self, tmp_path):
        folder = tmp_path / "Plex Media Server"
        _make_db(folder, parts=((self.A, None),))
        pub = _publisher(tmp_path, folder)
        _write_one(pub, [INTRO], path=self.A)
        assert _write_one(pub, [], previous=None, path=self.A) == []  # nothing to show or remove: Plex isn't read
        assert pub.result.item_files is None


class TestItemDesiredSet:
    """Plex serves one marker set per item: write() computes it across every version."""

    A, B = "/data/tv/E - 1080p.mkv", "/data/tv/E - 2160p.mkv"
    EARLY_CREDITS = Marker(T.CREDITS, 1_280_000, DUR, ("chapters",))  # 19 s earlier than CREDITS_FINAL

    def _item(self, tmp_path, files, decided, *, native_credits=False):
        folder = tmp_path / "Plex Media Server"
        extra = _plex_json({"pv:credits": NATIVE_CREDITS}) if native_credits else None
        db = _make_db(folder, parts=tuple((f, extra) for f in files))
        pub = _publisher(tmp_path, folder, sibling_markers=decided.get)
        return db, pub

    def _rows_and_parts(self, db):
        rows = _rows(
            db, "SELECT id, [index], text, time_offset, end_time_offset, extra_data FROM taggings ORDER BY [index]"
        )
        parts = [json.loads(r[0]) if r[0] else {} for r in _rows(db, "SELECT extra_data FROM media_parts ORDER BY id")]
        return rows, parts

    def test_a_version_added_later_that_disagrees_keeps_the_first_version_s_credits(self, tmp_path):
        # A publishes alone; B is then added to the item with different credits. A came first in Plex's order, so its
        # credits stay and B's part gets them too.
        decided = {self.A: {T.INTRO: INTRO, T.CREDITS: CREDITS_FINAL}}
        db, pub = self._item(tmp_path, (self.A,), decided)
        item_row = _write_one(pub, [INTRO, CREDITS_FINAL], path=self.A)
        assert item_row == [INTRO, CREDITS_FINAL]
        _exec(db, "INSERT INTO media_items (id, metadata_item_id) VALUES (2, 7)")
        _exec(db, "INSERT INTO media_parts (id, media_item_id, file) VALUES (2, 2, ?)", self.B)
        decided[self.B] = {T.INTRO: INTRO, T.CREDITS: self.EARLY_CREDITS}
        # B's run: previous is the item row (what this app last left on the item, from any file).
        item_row = _write_one(pub, [INTRO, self.EARLY_CREDITS], previous=item_row, path=self.B)
        assert item_row == [INTRO, CREDITS_FINAL]
        rows, parts = self._rows_and_parts(db)
        assert [(r[2], r[3]) for r in rows] == [("credits", 1_297_000), ("intro", 11_000)]
        assert len(parts) == 2
        assert all(
            extra["pv:credits"] == CREDITS_FINAL_PAYLOAD and extra["pv:intros"] == INTRO_PAYLOAD for extra in parts
        )
        # A's next run sees the same item and returns the same set, writing nothing.
        before = self._rows_and_parts(db)
        assert _write_one(pub, [INTRO, CREDITS_FINAL], previous=item_row, path=self.A) == [INTRO, CREDITS_FINAL]
        assert self._rows_and_parts(db) == before

    def test_a_type_no_version_holds_any_more_is_removed_where_it_is_provably_ours(self, tmp_path):
        decided = {self.B: {T.INTRO: INTRO}}
        db, pub = self._item(tmp_path, (self.A, self.B), decided, native_credits=True)
        plex_credits = _insert_taggings(db, (7, 563, 0, "credits", 1_154_521, 1_188_521, CREDITS_ROW_EXTRA))[0]
        item_row = _write_one(pub, [INTRO], path=self.A)
        assert item_row == [INTRO]
        decided[self.B] = None  # re-decided file became undecided (identity changed, not probed yet)
        assert _write_one(pub, [], previous=item_row, path=self.A) == []  # A's new cut has no intro either
        rows, parts = self._rows_and_parts(db)
        assert rows == [(plex_credits, 0, "credits", 1_154_521, 1_188_521, CREDITS_ROW_EXTRA)]  # Plex's own row stays
        assert all("pv:intros" not in extra and extra["pv:credits"] == NATIVE_CREDITS for extra in parts)

    def test_previous_unknown_removes_nothing_but_still_writes_what_is_desired(self, tmp_path):
        decided = {self.B: {T.INTRO: INTRO, T.CREDITS: CREDITS_FINAL}}
        db, pub = self._item(tmp_path, (self.A, self.B), decided)
        _write_one(pub, [INTRO, CREDITS_FINAL], path=self.A)
        decided[self.B] = {T.INTRO: INTRO}  # no version holds credits any more
        assert _write_one(pub, [INTRO], previous=None, path=self.A) == [INTRO]
        assert [r[2] for r in self._rows_and_parts(db)[0]] == ["credits", "intro"]  # nothing provably ours to remove

    def test_an_atomic_failure_keeps_the_item_row_true_so_a_later_run_removes_our_rows(self, tmp_path, monkeypatch):
        decided = {}
        db, pub = self._item(tmp_path, (self.A,), decided)
        item_row = _write_one(pub, [INTRO, CREDITS_FINAL], path=self.A)
        before = self._rows_and_parts(db)
        # A transient Plex failure on the next run: atomic, so nothing changed and the caller keeps the item row.
        monkeypatch.setattr(locks, "BUSY_TIMEOUT_S", 0.2)
        locker = sqlite3.connect(db, isolation_level=None)
        locker.execute("BEGIN IMMEDIATE")
        try:
            with pytest.raises(PublishError) as ei:
                _write_one(pub, [INTRO], previous=item_row, path=self.A)
        finally:
            locker.execute("ROLLBACK")
            locker.close()
        assert ei.value.state is Capability.UNREACHABLE and pub.atomic_writes is True
        assert self._rows_and_parts(db) == before
        # The next run passes the kept item row: credits are no longer wanted and our old rows go.
        monkeypatch.setattr(locks, "BUSY_TIMEOUT_S", 30.0)
        assert _write_one(pub, [INTRO], previous=item_row, path=self.A) == [INTRO]
        rows, parts = self._rows_and_parts(db)
        assert [r[2] for r in rows] == ["intro"] and "pv:credits" not in parts[0]

    def test_the_returned_set_is_sorted_by_start_whatever_the_type(self, tmp_path):
        folder = tmp_path / "Plex Media Server"
        _make_db(folder)
        early_credits = Marker(T.CREDITS, 5_000, 9_000, ("user",))  # a user-locked oddity: credits before the intro
        assert _write_one(_publisher(tmp_path, folder), [INTRO, early_credits]) == [early_credits, INTRO]


class TestAgreeingVersionsDoNotPingPong:
    """Versions that agree within 2 s keep what this app already left on the item, so their runs don't rewrite each
    other."""

    A, B = "/data/tv/E - 1080p.mkv", "/data/tv/E - 2160p.mkv"
    CREDITS_A = Marker(T.CREDITS, 1_299_000, DUR, ("chapters",))
    CREDITS_B = Marker(T.CREDITS, 1_299_000, DUR + 800, ("chapters",))  # same chapter, runtime 800 ms longer

    def _item(self, tmp_path, decided):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder, parts=((self.A, None), (self.B, None)))
        return db, _publisher(tmp_path, folder, sibling_markers=decided.get)

    def test_alternating_runs_of_agreeing_versions_commit_once(self, tmp_path, sql_log):
        decided = {
            self.A: {T.INTRO: INTRO, T.CREDITS: self.CREDITS_A},
            self.B: {T.INTRO: INTRO, T.CREDITS: self.CREDITS_B},
        }
        db, pub = self._item(tmp_path, decided)
        item_row: list[Marker] = []
        for run in range(6):
            path, credits, duration = (
                (self.A, self.CREDITS_A, DUR) if run % 2 == 0 else (self.B, self.CREDITS_B, DUR + 800)
            )
            item_row = _write_one(pub, [INTRO, credits], previous=item_row, duration_ms=duration, path=path)
            assert item_row == [INTRO, self.CREDITS_A]  # the first writer's times stay
        assert sql_log.count("COMMIT") == 1
        assert _rows(db, "SELECT text, time_offset, end_time_offset FROM taggings ORDER BY [index]") == [
            ("credits", 1_297_000, DUR),
            ("intro", 11_000, 37_000),
        ]


class TestOneVersionShowsWhatWasDecided:
    """The 2 s window only stops versions rewriting each other's times. A lone version has nothing to agree with, so
    every new decision is written, however close it is to what the item shows."""

    A, B = TestAgreeingVersionsDoNotPingPong.A, TestAgreeingVersionsDoNotPingPong.B
    SHOWN = Marker(T.INTRO, 6_000, 113_000, ("introdb", "season_audio"))
    DECIDED = Marker(T.INTRO, 6_000, 112_075, ("introdb", "season_audio"))

    def test_a_decision_within_2s_of_what_the_item_shows_is_written(self, tmp_path, sql_log):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder, parts=((self.A, None),))
        pub = _publisher(tmp_path, folder)
        shown = _write_one(pub, [self.SHOWN], path=self.A)

        item_row = _write_one(pub, [self.DECIDED], previous=shown, path=self.A)

        assert item_row == [self.DECIDED]
        assert _rows(db, "SELECT text, time_offset, end_time_offset FROM taggings") == [("intro", 6_000, 112_075)]
        assert sql_log.count("COMMIT") == 2


class TestOwnPreviousAfterTheItemChanged:
    """A file moved to another Plex item: the keys this app left on its part are replaced or removed."""

    A, B = "/data/tv/E - 1080p.mkv", "/data/tv/E - 2160p.mkv"
    INTRO_REAL = Marker(T.INTRO, 126_771, 157_068, ("chapters",))
    CREDITS_A = Marker(T.CREDITS, 1_295_324, DUR, ("chapters",))
    CREDITS_B = Marker(T.CREDITS, 1_276_324, DUR, ("chapters",))

    def _keys(self, db):
        return [
            sorted(k for k in json.loads(r[0] or "{}") if k.startswith("pv:"))
            for r in _rows(db, "SELECT extra_data FROM media_parts ORDER BY id")
        ]

    def test_merge_replaces_the_moved_part_s_own_credits_key_with_the_item_s(self, tmp_path):
        # After the merge A (media item 1) comes first: its credits are the item's, on B's part too.
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder, parts=((self.A, None),))
        _exec(db, "INSERT INTO metadata_items (id, metadata_type, title) VALUES (8, 4, 'Ep dup')")
        _exec(db, "INSERT INTO media_items (id, metadata_item_id) VALUES (2, 8)")
        _exec(db, "INSERT INTO media_parts (id, media_item_id, file) VALUES (2, 2, ?)", self.B)
        decided = {
            self.A: {T.INTRO: self.INTRO_REAL, T.CREDITS: self.CREDITS_A},
            self.B: {T.INTRO: self.INTRO_REAL, T.CREDITS: self.CREDITS_B},
        }
        pub = _publisher(tmp_path, folder, sibling_markers=decided.get)
        item7 = _write_one(pub, [self.INTRO_REAL, self.CREDITS_A], path=self.A, item_id="7")
        b_on_8 = _write_one(pub, [self.INTRO_REAL, self.CREDITS_B], path=self.B, item_id="8")
        assert b_on_8 == [self.INTRO_REAL, self.CREDITS_B]
        # The user merges item 8 into 7.
        _exec(db, "UPDATE media_items SET metadata_item_id=7 WHERE id=2")
        _exec(db, "DELETE FROM taggings WHERE metadata_item_id=8")
        ours = _write_one(
            pub, [self.INTRO_REAL, self.CREDITS_B], previous=item7, own_previous=b_on_8, path=self.B, item_id="7"
        )
        assert ours == [self.INTRO_REAL, self.CREDITS_A]
        assert _rows(db, "SELECT text, time_offset FROM taggings WHERE metadata_item_id=7 ORDER BY text") == [
            ("credits", self.CREDITS_A.start_ms - 2_000),
            ("intro", self.INTRO_REAL.start_ms),
        ]
        assert self._keys(db) == [["pv:credits", "pv:intros"], ["pv:credits", "pv:intros"]]
        assert _part_markers(db, 2, "pv:credits")[0]["startTimeOffset"] == self.CREDITS_A.start_ms - 2_000

    @pytest.mark.parametrize(
        ("own_previous", "key_after"),
        [
            ("ours", False),
            (None, True),  # not given: the key isn't provably ours on this item
            ("other-times", True),  # e.g. Plex re-detected on the part since
        ],
    )
    def test_split_removes_the_moved_part_s_key_only_when_it_is_exactly_ours(self, tmp_path, own_previous, key_after):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder, parts=((self.A, None), (self.B, None)))
        decided = {
            self.A: {T.INTRO: self.INTRO_REAL, T.CREDITS: self.CREDITS_A},
            self.B: {T.INTRO: self.INTRO_REAL, T.CREDITS: self.CREDITS_A},
        }
        pub = _publisher(tmp_path, folder, sibling_markers=decided.get)
        item7 = _write_one(pub, [self.INTRO_REAL, self.CREDITS_A], path=self.A, item_id="7")
        assert item7 == [self.INTRO_REAL, self.CREDITS_A]
        rows7 = _rows(db, "SELECT * FROM taggings ORDER BY id")
        # The user splits B off into item 8; B's credits then go to review.
        _exec(db, "INSERT INTO metadata_items (id, metadata_type, title) VALUES (8, 4, 'Ep split')")
        _exec(db, "UPDATE media_items SET metadata_item_id=8 WHERE id=2")
        own = {"ours": item7, None: None, "other-times": [self.INTRO_REAL, self.CREDITS_B]}[own_previous]
        ours = _write_one(pub, [self.INTRO_REAL], previous=[], own_previous=own, path=self.B, item_id="8")
        assert ours == [self.INTRO_REAL]
        assert _rows(db, "SELECT * FROM taggings WHERE metadata_item_id=7 ORDER BY id") == rows7  # rows unaffected
        keys_a, keys_b = self._keys(db)
        assert keys_a == ["pv:credits", "pv:intros"]  # only the calling part is touched
        assert ("pv:credits" in keys_b) is key_after and "pv:intros" in keys_b

    def test_another_part_s_key_is_not_ours_to_remove_by_own_previous(self, tmp_path):
        # Both parts carry the same credits key, but only the moved (calling) part got it from us.
        folder = tmp_path / "Plex Media Server"
        payload = {"pv:credits": _part_payload_for(self.CREDITS_B)}
        db = _make_db(folder, parts=((self.A, encode_extra_data(payload)), (self.B, encode_extra_data(payload))))
        decided = {self.A: {T.INTRO: self.INTRO_REAL}}
        pub = _publisher(tmp_path, folder, sibling_markers=decided.get)
        ours = _write_one(
            pub, [self.INTRO_REAL], previous=[], own_previous=[self.INTRO_REAL, self.CREDITS_B], path=self.B
        )
        assert ours == [self.INTRO_REAL]
        assert self._keys(db) == [["pv:credits", "pv:intros"], ["pv:intros"]]

    def test_own_previous_alone_is_enough_to_open_the_database(self, tmp_path):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder, parts=((self.B, _plex_json({"pv:credits": CREDITS_FINAL_PAYLOAD})),))
        assert (
            _write_one(_publisher(tmp_path, folder), [], previous=[], own_previous=[CREDITS_FINAL], path=self.B) == []
        )
        assert self._keys(db) == [[]]
