"""One file holding several episodes, each its own Plex item."""

from __future__ import annotations

import json
import sqlite3

import pytest

from media_preview_generator.marker_types import Marker
from media_preview_generator.markers.publishers import plex_db
from media_preview_generator.plex_db import locks
from media_preview_generator.plex_db import plan as plan_mod
from media_preview_generator.plex_db.codec import encode_extra_data
from media_preview_generator.plex_db.errors import PublishError
from media_preview_generator.plex_db.plan import Shown
from tests.markers.plex_db_fixture import (
    CREDITS_FINAL_ROW_EXTRA,
    CREDITS_ROW_EXTRA,
    DUR,
    INTRO_ROW_EXTRA,
    NATIVE_INTROS,
    _add_item,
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
    INTRO,
    T,
    short_wait_slice,  # noqa: F401 - fixtures
)

pytestmark = pytest.mark.usefixtures("plex_holds_the_database")


SHARED_FILE = "/data/tv/Show - S03E01-E02 - Two Parter.mkv"


OTHER_INTRO = Marker(T.INTRO, 50_000, 80_000, ("chapters",))


NATIVE_INTRO_ROW = (T.INTRO, 990, 29_306)


def _multi_episode_db(folder, episodes=(8,)):
    """Item 7 (part 1) and one item per further episode, each with its own copy of the one shared file's part."""
    db = _make_db(folder, parts=((SHARED_FILE, None),))
    _exec(db, "UPDATE metadata_items SET library_section_id=1 WHERE id=7")
    parts = {7: 1}
    for key in episodes:
        parts[key] = _add_item(db, key, [SHARED_FILE])[0]
    return db, parts


class _Records:
    """markers.db's item records as a job keeps them: the written item's, and each sibling's from
    ``PublishResult.siblings``."""

    def __init__(self) -> None:
        self.rows: dict[str, plan_mod.ItemRecord] = {}

    def lookup(self, item_id: str) -> plan_mod.ItemRecord | None:
        return self.rows.get(item_id)

    def write(self, pub, markers, *, previous=(), kept_types=None):
        record = self.rows.get("7")
        kept = (record.kept_types if record else frozenset()) if kept_types is None else kept_types
        ours = pub.write(
            "7",
            list(markers),
            previous=None if previous is None else list(previous),
            duration_ms=DUR,
            canonical_path=SHARED_FILE,
            kept_types=kept,
        )
        self.rows["7"] = plan_mod.ItemRecord(list(ours), pub.result.kept_types, pub.result.item_files)
        for other, (other_ours, other_kept) in pub.result.siblings.items():
            self.rows[other] = plan_mod.ItemRecord(list(other_ours), other_kept, pub.result.item_files)
        return ours

    def shown(self, pub):
        record = self.rows["7"]
        return pub.shows_many([("7", record.markers, record.kept_types, record.item_files)])["7"]


def _recording_publisher(tmp_path, folder, records, **kwargs):
    pub = _publisher(tmp_path, folder, **kwargs)
    pub._item_record = records.lookup
    return pub


class TestMultiEpisodeFile:
    """One file, several episodes: Plex gives each episode its own item and its own copy of the file's part, and
    serves each item only its own marker rows, so each one is written the file's markers and keeps its own record."""

    def test_the_publisher_names_the_other_episodes_a_write_covers(self, tmp_path, monkeypatch):
        folder = tmp_path / "Plex Media Server"
        _multi_episode_db(folder)
        pub = _publisher(tmp_path, folder)
        assert pub.items_sharing_files("7") == ("8",)
        assert pub.items_sharing_files("8") == ("7",)
        assert pub.items_sharing_files("not-a-rating-key") == ()
        monkeypatch.setattr(locks, "shm_lock_held_elsewhere", lambda _db, **_kw: False)  # Plex is stopped
        plex_db._ready_file_checks.clear()  # as after the trusted minute
        assert _publisher(tmp_path, folder).items_sharing_files("7") == ()

    def test_every_episode_holding_the_file_is_written_in_the_one_transaction(self, tmp_path, sql_log):
        folder = tmp_path / "Plex Media Server"
        db, parts = _multi_episode_db(folder, episodes=(8, 9))
        records = _Records()
        pub = _recording_publisher(tmp_path, folder, records)

        ours = records.write(pub, [INTRO, CREDITS_FINAL])

        assert (ours, pub.result.changed) == ([INTRO, CREDITS_FINAL], True)
        assert pub.result.siblings == {
            "8": ([INTRO, CREDITS_FINAL], frozenset()),
            "9": ([INTRO, CREDITS_FINAL], frozenset()),
        }
        for key in (7, 8, 9):
            assert _rows(
                db,
                "SELECT tag_id, [index], text, time_offset, end_time_offset, extra_data FROM taggings "
                "WHERE metadata_item_id=? ORDER BY [index]",
                key,
            ) == [
                (563, 0, "credits", 1_297_000, DUR, CREDITS_FINAL_ROW_EXTRA),
                (563, 1, "intro", 11_000, 37_000, INTRO_ROW_EXTRA),
            ]
            assert _part_markers(db, parts[key], "pv:intros") == [{"startTimeOffset": 11_000, "endTimeOffset": 37_000}]
        assert [sql for sql in sql_log if sql.startswith(("BEGIN", "COMMIT"))] == ["BEGIN IMMEDIATE", "COMMIT"]
        assert records.shown(pub) is Shown.OURS

    def test_items_sharing_only_some_versions_or_of_another_kind_or_library_or_deleted_are_left_alone(self, tmp_path):
        folder = tmp_path / "Plex Media Server"
        db, _parts = _multi_episode_db(folder)
        _add_item(db, 10, [SHARED_FILE], section=2)  # the same folder in a second library
        _add_item(db, 11, [SHARED_FILE, "/data/tv/Show - S03E02 - Part Two.mkv"])  # one more version of its own
        _add_item(db, 12, ["/data/tv/Show - S03E03.mkv"])
        _add_item(db, 13, [SHARED_FILE], metadata_type=1)  # a film item in the same library
        _add_item(db, 14, [SHARED_FILE])
        _exec(db, "UPDATE metadata_items SET deleted_at=1 WHERE id=14")  # in Plex's trash
        pub = _publisher(tmp_path, folder)

        _write_one(pub, [INTRO], path=SHARED_FILE)

        assert pub.result.siblings == {"8": ([INTRO], frozenset())}
        assert _served(db, 8) == [(T.INTRO, 11_000, 37_000)]
        assert [_served(db, key) for key in (10, 11, 12, 13, 14)] == [[], [], [], [], []]

    def test_a_single_episode_file_writes_its_own_item_only(self, tmp_path, sql_log):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder)
        _exec(db, "UPDATE metadata_items SET library_section_id=1 WHERE id=7")
        _add_item(db, 8, ["/data/tv/S01E02.mkv"])
        pub = _publisher(tmp_path, folder)

        _write_one(pub, [INTRO])

        inserts = [sql for sql in _writes(sql_log) if sql.startswith("INSERT INTO taggings")]
        assert len(inserts) == 1 and "VALUES (7,563," in inserts[0]
        assert pub.result.siblings == {}
        assert _served(db, 8) == []

    @pytest.mark.parametrize("record", ["none", "kept"], ids=["never-recorded", "recorded"])
    def test_the_read_back_notices_an_episode_missing_its_markers_and_the_write_fills_only_it(
        self, tmp_path, sql_log, record
    ):
        # never-recorded: what a write from before episodes sharing a file were written left (the first one only).
        folder = tmp_path / "Plex Media Server"
        db, parts = _multi_episode_db(folder)
        records = _Records()
        pub = _recording_publisher(tmp_path, folder, records)
        ours = records.write(pub, [INTRO, CREDITS_FINAL])
        _exec(db, "DELETE FROM taggings WHERE metadata_item_id=8")
        _set_part_extra(db, parts[8], None)
        if record == "none":
            del records.rows["8"]

        assert records.shown(pub) is Shown.MISSING

        sql_log.clear()
        assert records.write(pub, [INTRO, CREDITS_FINAL], previous=ours) == ours
        assert pub.result.changed is True
        assert _served(db, 8) == _served(db, 7) == [(T.INTRO, 11_000, 37_000), (T.CREDITS, 1_299_000, DUR)]
        written = _writes(sql_log)
        assert written and not [sql for sql in written if "metadata_item_id=7" in sql or "VALUES (7," in sql]
        part_updates = [sql for sql in written if sql.startswith("UPDATE media_parts")]
        assert len(part_updates) == 1 and part_updates[0].endswith(f"WHERE id={parts[8]}")
        assert records.shown(pub) is Shown.OURS

        sql_log.clear()
        records.write(pub, [INTRO, CREDITS_FINAL], previous=ours)
        assert pub.result.changed is False
        assert not [sql for sql in sql_log if sql.startswith("BEGIN")]  # not even the write lock

    def test_an_intro_kept_as_plexs_on_one_episode_is_copied_to_a_sibling_without_one(self, tmp_path):
        folder = tmp_path / "Plex Media Server"
        db, _parts = _multi_episode_db(folder)
        _insert_taggings(db, (7, 563, 0, "intro", 990, 29_306, INTRO_ROW_EXTRA))
        records = _Records()
        pub = _recording_publisher(tmp_path, folder, records, redetect="keep_plex")

        records.write(pub, [CREDITS_FINAL], previous=None, kept_types=frozenset({T.INTRO}))

        assert (T.INTRO, 990, 29_306) in _served(db, 8)
        assert (T.INTRO, 990, 29_306) in _served(db, 7)
        assert pub.result.kept_types == {T.INTRO}
        assert pub.result.siblings["8"][1] == frozenset()

        # Later runs change nothing, and the copy goes once the first episode's Plex intro is gone.
        records.write(pub, [CREDITS_FINAL], previous=[CREDITS_FINAL])
        assert pub.result.changed is False
        _exec(db, "DELETE FROM taggings WHERE metadata_item_id=7 AND text='intro'")
        records.write(pub, [CREDITS_FINAL], previous=[CREDITS_FINAL])
        assert T.INTRO not in [row[0] for row in _served(db, 8)]

    def test_plexs_own_intro_on_one_episode_with_none_decided_is_copied_to_the_other(self, tmp_path):
        # The live shape: no intro of ours ever, so the first episode's Plex intro was never recorded as kept.
        folder = tmp_path / "Plex Media Server"
        db, _parts = _multi_episode_db(folder)
        _insert_taggings(db, (7, 563, 0, "intro", 990, 29_306, INTRO_ROW_EXTRA))
        records = _Records()
        pub = _recording_publisher(tmp_path, folder, records, redetect="keep_plex")

        ours = records.write(pub, [CREDITS_FINAL])

        assert (T.INTRO, 990, 29_306) in _served(db, 8)
        assert _served(db, 7) == [NATIVE_INTRO_ROW, (T.CREDITS, 1_299_000, DUR)]
        assert records.shown(pub) is Shown.OURS
        records.write(pub, [CREDITS_FINAL], previous=ours)
        assert pub.result.changed is False

    def test_writes_from_either_episode_leave_the_copied_intro_alone(self, tmp_path):
        folder = tmp_path / "Plex Media Server"
        db, _parts = _multi_episode_db(folder)
        _insert_taggings(db, (7, 563, 0, "intro", 990, 29_306, INTRO_ROW_EXTRA))
        records = _Records()
        pub = _recording_publisher(tmp_path, folder, records, redetect="keep_plex")
        records.write(pub, [CREDITS_FINAL], previous=None, kept_types=frozenset({T.INTRO}))
        shown = [_served(db, 7), _served(db, 8)]

        def write_second_episode() -> None:
            record = records.rows["8"]
            ours = pub.write(
                "8",
                [CREDITS_FINAL],
                previous=list(record.markers),
                duration_ms=DUR,
                canonical_path=SHARED_FILE,
                kept_types=record.kept_types,
            )
            records.rows["8"] = plan_mod.ItemRecord(list(ours), pub.result.kept_types, pub.result.item_files)
            for other, (other_ours, other_kept) in pub.result.siblings.items():
                records.rows[other] = plan_mod.ItemRecord(list(other_ours), other_kept, pub.result.item_files)

        for _ in range(2):
            write_second_episode()
            assert pub.result.changed is False
            records.write(pub, [CREDITS_FINAL], previous=[CREDITS_FINAL])
            assert pub.result.changed is False
            assert [_served(db, 7), _served(db, 8)] == shown

        _exec(db, "DELETE FROM taggings WHERE metadata_item_id=7 AND text='intro'")
        write_second_episode()
        assert T.INTRO not in [row[0] for row in _served(db, 8)]

    def test_a_sibling_with_its_own_intro_keeps_it_when_the_other_episode_keeps_plexs(self, tmp_path):
        folder = tmp_path / "Plex Media Server"
        db, _parts = _multi_episode_db(folder)
        _insert_taggings(
            db,
            (7, 563, 0, "intro", 990, 29_306, INTRO_ROW_EXTRA),
            (8, 563, 0, "intro", 2_000, 20_000, INTRO_ROW_EXTRA),
        )
        records = _Records()
        pub = _recording_publisher(tmp_path, folder, records, redetect="keep_plex")

        records.write(pub, [CREDITS_FINAL], previous=None, kept_types=frozenset({T.INTRO}))

        assert (T.INTRO, 2_000, 20_000) in _served(db, 8)
        assert (T.INTRO, 990, 29_306) not in _served(db, 8)

    def test_a_publisher_without_records_doesnt_read_the_episodes_back(self, tmp_path):
        # The Inspector's reads: only a job's publisher has markers.db's records to compare an episode with.
        folder = tmp_path / "Plex Media Server"
        db, _parts = _multi_episode_db(folder)
        pub = _publisher(tmp_path, folder)
        ours = _write_one(pub, [INTRO], path=SHARED_FILE)
        _exec(db, "DELETE FROM taggings WHERE metadata_item_id=8")
        assert pub.shows_many([("7", ours, frozenset(), pub.result.item_files)]) == {"7": Shown.OURS}

    def test_an_update_moves_every_episode(self, tmp_path):
        folder = tmp_path / "Plex Media Server"
        db, parts = _multi_episode_db(folder)
        records = _Records()
        pub = _recording_publisher(tmp_path, folder, records)
        records.write(pub, [INTRO])

        records.write(pub, [OTHER_INTRO], previous=[INTRO])

        for key in (7, 8):
            assert _served(db, key) == [(T.INTRO, 50_000, 80_000)]
            assert _part_markers(db, parts[key], "pv:intros") == [{"startTimeOffset": 50_000, "endTimeOffset": 80_000}]

    def test_removal_clears_ours_from_every_episode_and_leaves_plexs_own_rows(self, tmp_path):
        folder = tmp_path / "Plex Media Server"
        db, parts = _multi_episode_db(folder)
        records = _Records()
        pub = _recording_publisher(tmp_path, folder, records)
        ours = records.write(pub, [INTRO, CREDITS_FINAL])
        # Plex's own detection replaced our credits on the second episode since.
        _exec(
            db,
            "UPDATE taggings SET time_offset=1154521, end_time_offset=1188521, extra_data=? "
            "WHERE metadata_item_id=8 AND text='credits'",
            CREDITS_ROW_EXTRA,
        )

        assert records.write(pub, [], previous=ours) == []

        assert _served(db, 7) == []
        assert _served(db, 8) == [(T.CREDITS, 1_156_521, 1_186_521)]
        assert pub.result.siblings == {"8": ([], frozenset())}
        for key in (7, 8):
            assert _part_markers(db, parts[key], "pv:intros") is None

    def test_an_episode_record_that_cant_be_read_refuses_the_write(self, tmp_path):
        folder = tmp_path / "Plex Media Server"
        db, _parts = _multi_episode_db(folder)
        records = _Records()
        pub = _recording_publisher(tmp_path, folder, records)
        ours = records.write(pub, [INTRO])
        before = _rows(db, "SELECT * FROM taggings"), _rows(db, "SELECT extra_data FROM media_parts")

        def locked(_item_id):
            raise sqlite3.OperationalError("database is locked")  # markers.db, not Plex

        pub._item_record = locked
        with pytest.raises(PublishError, match="what this app left on Plex item 8") as ei:
            records.write(pub, [OTHER_INTRO], previous=ours)

        assert ei.value.state is None
        assert (_rows(db, "SELECT * FROM taggings"), _rows(db, "SELECT extra_data FROM media_parts")) == before

    @pytest.mark.parametrize("redetect", ["keep_plex", "restore"])
    def test_an_episode_with_plexs_own_detection_keeps_it_only_when_set_to_keep(self, tmp_path, redetect):
        folder = tmp_path / "Plex Media Server"
        db, parts = _multi_episode_db(folder)
        _insert_taggings(db, (8, 563, 0, "intro", 990, 29_306, INTRO_ROW_EXTRA))
        _set_part_extra(db, parts[8], encode_extra_data({"pv:intros": NATIVE_INTROS}))
        records = _Records()
        pub = _recording_publisher(tmp_path, folder, records, redetect=redetect)

        ours = records.write(pub, [INTRO, CREDITS_FINAL])

        kept = redetect == "keep_plex"
        assert (ours, pub.result.kept_types) == ([INTRO, CREDITS_FINAL], frozenset())  # the item's own answer
        assert pub.result.siblings == {
            "8": ([CREDITS_FINAL], frozenset({T.INTRO})) if kept else ([INTRO, CREDITS_FINAL], frozenset())
        }
        assert _served(db, 7) == [(T.INTRO, 11_000, 37_000), (T.CREDITS, 1_299_000, DUR)]
        assert _served(db, 8) == [NATIVE_INTRO_ROW if kept else (T.INTRO, 11_000, 37_000), (T.CREDITS, 1_299_000, DUR)]
        part_intros = json.loads(_rows(db, "SELECT extra_data FROM media_parts WHERE id=?", parts[8])[0][0])
        assert (part_intros["pv:intros"] == NATIVE_INTROS) is kept
        # Read back against its own record: the kept episode asks for no write, so no run rewrites it again and again.
        assert records.shown(pub) is Shown.OURS
        assert pub.sibling_kept_types("7") == ({T.INTRO} if kept else frozenset())  # for the job to release it
        records.write(pub, [INTRO, CREDITS_FINAL], previous=ours)
        assert pub.result.changed is False

    def test_a_type_kept_on_an_episode_only_goes_back_to_ours_once_the_server_is_set_to_use_ours(self, tmp_path):
        folder = tmp_path / "Plex Media Server"
        db, parts = _multi_episode_db(folder)
        _insert_taggings(db, (8, 563, 0, "intro", 990, 29_306, INTRO_ROW_EXTRA))
        _set_part_extra(db, parts[8], encode_extra_data({"pv:intros": NATIVE_INTROS}))
        records = _Records()
        ours = records.write(_recording_publisher(tmp_path, folder, records, redetect="keep_plex"), [INTRO])
        assert records.rows["8"].kept_types == {T.INTRO}
        pub = _recording_publisher(tmp_path, folder, records, redetect="restore")

        records.write(pub, [INTRO], previous=ours)

        assert pub.result.changed is True
        assert pub.result.siblings == {"8": ([INTRO], frozenset())}
        assert _served(db, 8) == _served(db, 7) == [(T.INTRO, 11_000, 37_000)]
        assert records.shown(pub) is Shown.OURS
        assert pub.sibling_kept_types("7") == frozenset()

    def test_an_episode_whose_record_cant_be_read_says_nothing(self, tmp_path):
        folder = tmp_path / "Plex Media Server"
        _db, _parts = _multi_episode_db(folder)
        records = _Records()
        pub = _recording_publisher(tmp_path, folder, records)
        records.write(pub, [INTRO])

        def broken(_item_id):
            raise sqlite3.OperationalError("disk I/O error")

        pub._item_record = broken
        assert records.shown(pub) is Shown.OURS

    def test_plex_redetecting_an_episode_under_use_ours_is_noticed_and_put_back(self, tmp_path):
        folder = tmp_path / "Plex Media Server"
        db, _parts = _multi_episode_db(folder)
        records = _Records()
        pub = _recording_publisher(tmp_path, folder, records)
        ours = records.write(pub, [INTRO])
        _exec(db, "UPDATE taggings SET time_offset=990, end_time_offset=29306 WHERE metadata_item_id=8")

        assert records.shown(pub) is Shown.REPLACED
        records.write(pub, [INTRO], previous=ours)
        assert _served(db, 8) == [(T.INTRO, 11_000, 37_000)]

    def test_an_episode_still_showing_ours_follows_a_new_decision_while_plex_keeps_its_own_on_the_item(self, tmp_path):
        # Plex re-detected the intro on the first episode only: that one is kept there, but the second episode's
        # intro is still ours (its own record says so), so a new decision moves it.
        folder = tmp_path / "Plex Media Server"
        db, _parts = _multi_episode_db(folder)
        records = _Records()
        pub = _recording_publisher(tmp_path, folder, records, redetect="keep_plex")
        ours = records.write(pub, [INTRO])
        _exec(db, "UPDATE taggings SET time_offset=990, end_time_offset=29306 WHERE metadata_item_id=7")
        ours = records.write(pub, [INTRO], previous=ours)
        assert (pub.result.kept_types, pub.result.siblings) == ({T.INTRO}, {"8": ([INTRO], frozenset())})

        records.write(pub, [OTHER_INTRO], previous=ours)

        assert _served(db, 7) == [NATIVE_INTRO_ROW]
        assert _served(db, 8) == [(T.INTRO, 50_000, 80_000)]
        assert records.shown(pub) is Shown.OURS

    def test_a_type_kept_on_the_item_goes_to_an_episode_without_plexs_rows_and_is_read_back_per_episode(self, tmp_path):
        folder = tmp_path / "Plex Media Server"
        db, _parts = _multi_episode_db(folder)
        _insert_taggings(db, (7, 563, 0, "intro", 990, 29_306, INTRO_ROW_EXTRA))
        records = _Records()
        pub = _recording_publisher(tmp_path, folder, records, redetect="keep_plex")

        ours = records.write(pub, [INTRO, CREDITS_FINAL], previous=None)

        assert (ours, pub.result.kept_types) == ([CREDITS_FINAL], {T.INTRO})
        assert pub.result.siblings == {"8": ([INTRO, CREDITS_FINAL], frozenset())}
        assert _served(db, 7) == [NATIVE_INTRO_ROW, (T.CREDITS, 1_299_000, DUR)]
        assert _served(db, 8) == [(T.INTRO, 11_000, 37_000), (T.CREDITS, 1_299_000, DUR)]  # no Plex intro to keep
        assert records.shown(pub) is Shown.OURS
        _exec(db, "DELETE FROM taggings WHERE metadata_item_id=8 AND text='intro'")
        assert records.shown(pub) is Shown.MISSING

    def test_a_type_kept_on_the_item_and_not_decided_is_copied_once_and_then_asks_nothing_of_the_episode(
        self, tmp_path
    ):
        # Plex's own intro on the first episode only, no intro decided: the second episode shows a copy of it, and its
        # own record lists it as ours, so the read-back never asks for a write that changes nothing.
        folder = tmp_path / "Plex Media Server"
        db, _parts = _multi_episode_db(folder)
        _insert_taggings(db, (7, 563, 0, "intro", 990, 29_306, INTRO_ROW_EXTRA))
        records = _Records()
        pub = _recording_publisher(tmp_path, folder, records, redetect="keep_plex")
        ours = records.write(pub, [CREDITS_FINAL], kept_types=frozenset({T.INTRO}))

        assert records.shown(pub) is Shown.OURS
        records.write(pub, [CREDITS_FINAL], previous=ours)
        assert pub.result.changed is False
        assert _served(db, 8) == [NATIVE_INTRO_ROW, (T.CREDITS, 1_299_000, DUR)]
