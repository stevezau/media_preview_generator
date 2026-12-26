"""What PlexMarkerPublisher writes to Plex's database, against a real SQLite file."""

from __future__ import annotations

import dataclasses
import json
import sqlite3

import pytest

from media_preview_generator.marker_types import Marker
from media_preview_generator.markers.settings import ServerMarkersSettings
from media_preview_generator.plex_db.codec import encode_extra_data, merge_part_extra_data
from media_preview_generator.plex_db.database import LocalPlexDb
from media_preview_generator.plex_db.errors import Capability, PublishError
from media_preview_generator.plex_db.plan import Shown
from tests.markers.plex_db_fixture import (
    CREDITS_FINAL_ROW_EXTRA,
    CREDITS_ROW_EXTRA,
    DUR,
    INTRO_ROW_EXTRA,
    NATIVE_INTROS,
    PLEX_VERSION,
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
    CREDITS_NONFINAL,
    INTRO,
    INTRO_PAYLOAD,
    INTROS_V6,
    T,
    _committed_once_the_publisher_asks_for_the_lock,
    short_wait_slice,  # noqa: F401 - fixtures
)

pytestmark = pytest.mark.usefixtures("plex_holds_the_database")


class TestWrite:
    def test_writes_taggings_and_parts_and_never_touches_tags(self, tmp_path):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder)
        tags_before = _rows(db, "SELECT * FROM tags ORDER BY id")
        pub = _publisher(tmp_path, folder)
        ours = pub.write(
            "7", [CREDITS_FINAL, INTRO], previous=[], duration_ms=DUR, canonical_path="/data/tv/S01E01.mkv"
        )
        assert ours == [INTRO, CREDITS_FINAL]  # sorted by start
        rows = _rows(
            db,
            "SELECT metadata_item_id, tag_id, [index], text, time_offset, end_time_offset, thumb_url, "
            "typeof(created_at), extra_data FROM taggings ORDER BY [index]",
        )
        # Plex's own numbering: by text, then start, so credits come before intro.
        assert rows == [
            (7, 563, 0, "credits", 1_297_000, DUR, "", "integer", CREDITS_FINAL_ROW_EXTRA),
            (7, 563, 1, "intro", 11_000, 37_000, "", "integer", INTRO_ROW_EXTRA),
        ]
        assert _rows(db, "SELECT * FROM tags ORDER BY id") == tags_before
        extra = json.loads(_rows(db, "SELECT extra_data FROM media_parts WHERE id=1")[0][0])
        assert json.loads(extra["pv:intros"])["MediaPartMarkersArray"]["MediaPartMarker"] == [
            {"startTimeOffset": 11_000, "endTimeOffset": 37_000}
        ]

    def test_replaces_native_rows_of_managed_types_only(self, tmp_path):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder)
        _insert_taggings(
            db,
            (7, 563, 0, "intro", 76508, 112748, "n"),
            (7, 563, 1, "credits", 1264953, 1296953, "n"),
            (7, 999, 0, "bookmark", 5, 6, "b"),
            (7, 999, 1, "intro", 7, 8, "other tag"),
            (8, 563, 0, "intro", 1, 2, "other item"),
        )
        _publisher(tmp_path, folder).write(
            "7", [INTRO], previous=[], duration_ms=DUR, canonical_path="/data/tv/S01E01.mkv"
        )
        rows = _rows(
            db,
            "SELECT metadata_item_id, tag_id, text, time_offset, extra_data FROM taggings ORDER BY metadata_item_id, tag_id, text",
        )
        assert rows == [
            (7, 563, "credits", 1264953, "n"),  # Plex's own credits stay: we have no credits decision
            (7, 563, "intro", 11_000, '{"pv:version":"5","url":"pv%3Aversion=5"}'),
            (7, 999, "bookmark", 5, "b"),
            (7, 999, "intro", 7, "other tag"),  # same text on another tag: not a marker row
            (8, 563, "intro", 1, "other item"),
        ]

    def test_previously_published_type_now_undecided_is_removed(self, tmp_path):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder)
        pub = _publisher(tmp_path, folder)
        pub.write("7", [INTRO, CREDITS_FINAL], previous=[], duration_ms=DUR, canonical_path="/data/tv/S01E01.mkv")
        pub.write("7", [INTRO], previous=[INTRO, CREDITS_FINAL], duration_ms=DUR, canonical_path="/data/tv/S01E01.mkv")
        assert [r[0] for r in _rows(db, "SELECT text FROM taggings")] == ["intro"]
        extra = json.loads(_rows(db, "SELECT extra_data FROM media_parts WHERE id=1")[0][0])
        assert "pv:credits" not in extra and extra["pv:intros"] == INTRO_PAYLOAD

    @pytest.mark.parametrize(
        ("tag_row", "state"),
        [(None, Capability.NEEDS_PLEX_DETECTION_ONCE), ("null-only", Capability.NEEDS_PLEX_DETECTION_ONCE)],
    )
    def test_missing_marker_tag_row_never_creates_one(self, tmp_path, tag_row, state):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder, tag_row=tag_row)
        before = _rows(db, "SELECT COUNT(*) FROM tags")[0][0]
        with pytest.raises(PublishError) as ei:
            _publisher(tmp_path, folder).write(
                "7", [INTRO], previous=[], duration_ms=DUR, canonical_path="/data/tv/S01E01.mkv"
            )
        assert ei.value.state is state
        assert _rows(db, "SELECT COUNT(*) FROM tags")[0][0] == before
        assert _rows(db, "SELECT COUNT(*) FROM taggings")[0][0] == 0

    def test_missing_column_is_unsupported_schema_and_writes_nothing(self, tmp_path):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder)
        _exec(db, "ALTER TABLE taggings RENAME COLUMN end_time_offset TO end_offset_ms")
        with pytest.raises(PublishError) as ei:
            _publisher(tmp_path, folder).write(
                "7", [INTRO], previous=[], duration_ms=DUR, canonical_path="/data/tv/S01E01.mkv"
            )
        assert ei.value.state is Capability.UNSUPPORTED_SCHEMA
        assert _rows(db, "SELECT COUNT(*) FROM taggings") == [(0,)]
        assert _rows(db, "SELECT extra_data FROM media_parts") == [(None,)]

    def test_unknown_native_marker_version_on_the_item_is_unsupported_schema(self, tmp_path):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder, parts=(("/data/tv/S01E01.mkv", INTROS_V6),))
        with pytest.raises(PublishError) as ei:
            _publisher(tmp_path, folder).write(
                "7", [INTRO], previous=[], duration_ms=DUR, canonical_path="/data/tv/S01E01.mkv"
            )
        assert ei.value.state is Capability.UNSUPPORTED_SCHEMA
        assert _rows(db, "SELECT extra_data FROM media_parts WHERE id=1") == [(INTROS_V6,)]

    def test_failure_mid_transaction_rolls_back(self, tmp_path, monkeypatch):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder)
        _insert_taggings(db, (7, 563, 0, "intro", 76508, 112748, "n"))
        executed = []
        original = LocalPlexDb._connect

        def connect(self, *, read_only, **kwargs):
            # Refuse the media_parts UPDATE, which runs after the DELETE and INSERT: both must be rolled back.
            c = original(self, read_only=read_only, **kwargs)
            c.set_trace_callback(executed.append)
            c.set_authorizer(
                lambda action, table, *_: (
                    sqlite3.SQLITE_DENY
                    if table == "media_parts" and action == sqlite3.SQLITE_UPDATE
                    else sqlite3.SQLITE_OK
                )
            )
            return c

        monkeypatch.setattr(LocalPlexDb, "_connect", connect)
        with pytest.raises(PublishError):
            _publisher(tmp_path, folder).write(
                "7", [INTRO], previous=[], duration_ms=DUR, canonical_path="/data/tv/S01E01.mkv"
            )
        assert any(sql.startswith("DELETE FROM taggings") for sql in executed)
        assert any(sql.startswith("INSERT INTO taggings") for sql in executed)
        assert executed[-1] == "ROLLBACK"
        assert _rows(db, "SELECT text, time_offset FROM taggings") == [("intro", 76508)]
        assert _rows(db, "SELECT extra_data FROM media_parts WHERE id=1") == [(None,)]

    def test_merges_extra_data_plex_wrote_while_we_waited_for_the_lock(self, tmp_path):
        # Plex analyses a new file right when the webhook follow-up runs; its fresh ma:* keys must survive our write.
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder, parts=(("/data/tv/S01E01.mkv", '{"ma:container":"mkv","url":"ma%3Acontainer=mkv"}'),))
        locker = sqlite3.connect(db, check_same_thread=False, isolation_level=None)
        locker.execute("BEGIN IMMEDIATE")
        locker.execute(
            "UPDATE media_parts SET extra_data=? WHERE id=1",
            ('{"ma:container":"mkv","ma:x":"1","url":"ma%3Acontainer=mkv&ma%3Ax=1"}',),
        )
        with _committed_once_the_publisher_asks_for_the_lock(locker):
            _publisher(tmp_path, folder).write(
                "7", [INTRO], previous=[], duration_ms=DUR, canonical_path="/data/tv/S01E01.mkv"
            )
        assert _rows(db, "SELECT COUNT(*) FROM taggings")[0][0] == 1
        extra = json.loads(_rows(db, "SELECT extra_data FROM media_parts WHERE id=1")[0][0])
        assert extra["ma:x"] == "1" and extra["ma:container"] == "mkv"
        assert json.loads(extra["pv:intros"])["MediaPartMarkersArray"]["MediaPartMarker"] == [
            {"startTimeOffset": 11_000, "endTimeOffset": 37_000}
        ]

    def test_parts_changed_while_waiting_for_the_lock_writes_nothing(self, tmp_path):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder)
        locker = sqlite3.connect(db, check_same_thread=False, isolation_level=None)
        locker.execute("BEGIN IMMEDIATE")
        locker.execute("UPDATE media_parts SET file='/data/tv/S01E01.PROPER.mkv' WHERE id=1")
        with (
            _committed_once_the_publisher_asks_for_the_lock(locker),
            pytest.raises(PublishError, match="changed") as ei,
        ):
            _publisher(tmp_path, folder).write(
                "7", [INTRO], previous=[], duration_ms=DUR, canonical_path="/data/tv/S01E01.mkv"
            )
        assert ei.value.state is None
        assert _rows(db, "SELECT COUNT(*) FROM taggings")[0][0] == 0
        assert _rows(db, "SELECT extra_data FROM media_parts WHERE id=1") == [(None,)]


class TestSavedSettingsBeforeEveryWrite:
    """With a ``settings_provider`` the switch and the confirmation are read at each check, not when the job started."""

    @pytest.mark.parametrize(
        ("saved", "state"),
        [
            (ServerMarkersSettings(False, None, "2026-09-13T00:00:00+00:00", "restore"), Capability.DISABLED),
            (ServerMarkersSettings(True, None, None, "restore"), Capability.NEEDS_CONFIRMATION),
        ],
        ids=["turned-off", "confirmation-cleared"],
    )
    def test_a_job_started_before_the_change_writes_nothing(self, tmp_path, saved, state):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder)
        live = {"settings": ServerMarkersSettings(True, None, "2026-09-13T00:00:00+00:00", "restore")}
        pub = _publisher(tmp_path, folder, settings_provider=lambda: live["settings"])
        assert _write_one(pub, [INTRO]) == [INTRO]
        live["settings"] = saved
        with pytest.raises(PublishError) as ei:
            _write_one(pub, [INTRO, CREDITS_FINAL], previous=[INTRO])
        assert ei.value.state is state
        assert pub.capability().state is state
        assert _served(db) == [(T.INTRO, 11_000, 37_000)]

    def test_without_a_provider_the_settings_given_at_creation_count(self, tmp_path):
        folder = tmp_path / "Plex Media Server"
        _make_db(folder)
        assert _publisher(tmp_path, folder, enabled=False).capability().state is Capability.DISABLED
        on = _publisher(
            tmp_path, folder, enabled=False, settings_provider=lambda: ServerMarkersSettings(True, None, "t", "restore")
        )
        assert on.capability().state is Capability.READY


class TestCreditsTimes:
    def test_several_credits_are_stored_in_start_order_whatever_the_input_order(self, tmp_path):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder)
        _write_one(_publisher(tmp_path, folder), [CREDITS_FINAL, CREDITS_NONFINAL])
        assert _part_markers(db, 1, "pv:credits") == [
            {"startTimeOffset": 1_198_000, "endTimeOffset": 1_252_000},
            {"startTimeOffset": 1_297_000, "endTimeOffset": DUR, "final": True},
        ]

    def test_non_final_credits_row_is_shifted_on_both_edges(self, tmp_path):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder)
        _write_one(_publisher(tmp_path, folder), [CREDITS_NONFINAL])
        assert _rows(db, "SELECT [index], text, time_offset, end_time_offset, extra_data FROM taggings") == [
            (0, "credits", 1_198_000, 1_252_000, '{"pv:version":"4","url":"pv%3Aversion=4"}')
        ]
        assert _part_markers(db, 1, "pv:credits") == [{"startTimeOffset": 1_198_000, "endTimeOffset": 1_252_000}]

    @pytest.mark.parametrize(
        ("end_ms", "stored_end", "final"),
        [(DUR - 2_000, DUR - 2_000, True), (DUR - 2_001, DUR - 1, False)],
        ids=["within-2s-of-end-is-final", "just-outside-is-not"],
    )
    def test_final_means_ending_within_2s_of_the_file_end(self, tmp_path, end_ms, stored_end, final):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder)
        _write_one(_publisher(tmp_path, folder), [Marker(T.CREDITS, 1_290_000, end_ms, ("chapters",))])
        [(end, extra)] = _rows(db, "SELECT end_time_offset, extra_data FROM taggings")
        assert end == stored_end
        assert ('"pv:final":"1"' in extra) is final
        expected = {"startTimeOffset": 1_288_000, "endTimeOffset": stored_end} | ({"final": True} if final else {})
        assert _part_markers(db, 1, "pv:credits") == [expected]

    @pytest.mark.parametrize("duration_ms", [None, 0, -5])
    def test_credits_with_unknown_duration_write_nothing(self, tmp_path, duration_ms):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder)
        with pytest.raises(PublishError, match="duration"):
            _write_one(_publisher(tmp_path, folder), [INTRO, CREDITS_FINAL], duration_ms=duration_ms)
        assert _rows(db, "SELECT COUNT(*) FROM taggings")[0][0] == 0
        assert _rows(db, "SELECT extra_data FROM media_parts WHERE id=1") == [(None,)]
        with pytest.raises(PublishError, match="duration"):
            merge_part_extra_data(None, [CREDITS_FINAL], {T.CREDITS}, duration_ms)

    def test_intro_needs_no_duration(self, tmp_path):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder)
        _write_one(_publisher(tmp_path, folder), [INTRO], duration_ms=0)
        assert _rows(db, "SELECT text, time_offset, end_time_offset FROM taggings") == [("intro", 11_000, 37_000)]

    @pytest.mark.parametrize("start_ms", [0, 1_999, 2_000])
    @pytest.mark.parametrize("end_ms", [50_000, DUR], ids=["ends-early", "to-the-end"])
    def test_credits_in_the_first_2s_read_back_as_the_ones_written(self, tmp_path, start_ms, end_ms):
        # Plex plays credits 2 s after the stored start, so the soonest it can show them is 2 s in.
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder)
        pub = _publisher(tmp_path, folder, redetect="keep_plex")
        typed = Marker(T.CREDITS, start_ms, end_ms, ("user",))

        ours = _write_one(pub, [typed])

        assert ours == [dataclasses.replace(typed, start_ms=2_000)]
        assert _served(db) == [(T.CREDITS, 2_000, end_ms)]
        assert pub.shows("7", [typed]) is Shown.OURS
        assert _write_one(pub, [typed], previous=[typed]) == ours
        assert (pub.result.changed, pub.result.kept_types) == (False, frozenset())

    @pytest.mark.parametrize("end_ms", [1_500, 2_000])
    def test_credits_over_before_plex_could_show_them_are_left_out(self, tmp_path, end_ms):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder)
        over = Marker(T.CREDITS, 0, end_ms, ("user",))
        assert _write_one(_publisher(tmp_path, folder), [INTRO, over]) == [INTRO]
        assert _served(db) == [(T.INTRO, 11_000, 37_000)]


class TestIndex:
    """[index] follows Plex's rule over every marker row of the item: by text, then start."""

    def test_publishing_intro_beside_native_credits_keeps_indexes_unique(self, tmp_path, sql_log):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder)
        c0, c1, _i2 = _insert_taggings(
            db,
            (7, 563, 0, "credits", 1_182_721, 1_212_721, CREDITS_ROW_EXTRA),
            (7, 563, 1, "credits", 1_246_721, 1_318_496, CREDITS_FINAL_ROW_EXTRA),
            (7, 563, 2, "intro", 1_237, 29_554, INTRO_ROW_EXTRA),
        )
        _write_one(_publisher(tmp_path, folder), [INTRO])
        assert _rows(db, "SELECT id, [index], text, time_offset FROM taggings WHERE tag_id=563 ORDER BY [index]")[
            :2
        ] == [
            (c0, 0, "credits", 1_182_721),
            (c1, 1, "credits", 1_246_721),
        ]
        assert _rows(db, "SELECT [index], text, time_offset FROM taggings WHERE text='intro'") == [(2, "intro", 11_000)]
        assert not [sql for sql in _writes(sql_log) if sql.startswith("UPDATE taggings")]

    def test_kept_rows_are_renumbered_only_when_their_index_changes(self, tmp_path, sql_log):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder)
        credits_id, intro_id = _insert_taggings(
            db,
            (7, 563, 0, "credits", 1_182_721, 1_212_721, CREDITS_ROW_EXTRA),
            (7, 563, 1, "intro", 1_237, 29_554, INTRO_ROW_EXTRA),
        )
        _write_one(_publisher(tmp_path, folder), [CREDITS_NONFINAL, CREDITS_FINAL])
        assert _rows(db, "SELECT [index], text, time_offset FROM taggings ORDER BY [index]") == [
            (0, "credits", 1_198_000),
            (1, "credits", 1_297_000),
            (2, "intro", 1_237),
        ]
        assert _rows(db, "SELECT id FROM taggings WHERE text='intro'") == [(intro_id,)]
        updates = [sql for sql in _writes(sql_log) if sql.startswith("UPDATE taggings")]
        assert updates == [f"UPDATE taggings SET [index]=2 WHERE id={intro_id}"]
        assert credits_id not in [r[0] for r in _rows(db, "SELECT id FROM taggings")]


class TestNoOp:
    def test_a_part_key_holding_plex_s_value_is_replaced(self, tmp_path):
        # Same keys before and after, different value: still a change to write.
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder, parts=(("/data/tv/S01E01.mkv", encode_extra_data({"pv:intros": NATIVE_INTROS})),))
        _insert_taggings(db, (7, 563, 0, "intro", 11_000, 37_000, INTRO_ROW_EXTRA))
        _write_one(_publisher(tmp_path, folder), [INTRO])
        assert _rows(db, "SELECT extra_data FROM media_parts") == [(encode_extra_data({"pv:intros": INTRO_PAYLOAD}),)]

    def test_only_a_kept_row_index_changing_is_still_written(self, tmp_path, sql_log):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder)
        credits_id, _intro_id = _insert_taggings(
            db,
            (7, 563, 5, "credits", 1_182_721, 1_212_721, CREDITS_ROW_EXTRA),
            (7, 563, 1, "intro", 11_000, 37_000, INTRO_ROW_EXTRA),
        )
        _set_part_extra(db, 1, encode_extra_data({"pv:intros": INTRO_PAYLOAD}))
        _write_one(_publisher(tmp_path, folder), [INTRO])
        assert _writes(sql_log) == [f"UPDATE taggings SET [index]=0 WHERE id={credits_id}"]
        assert _rows(db, "SELECT text, [index] FROM taggings ORDER BY [index]") == [("credits", 0), ("intro", 1)]

    def test_unchanged_publish_writes_nothing(self, tmp_path, sql_log):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder)
        pub = _publisher(tmp_path, folder)
        _write_one(pub, [INTRO, CREDITS_FINAL])
        before = _rows(db, "SELECT id, created_at, [index] FROM taggings ORDER BY id")
        parts_before = _rows(db, "SELECT extra_data FROM media_parts")
        sql_log.clear()
        assert _write_one(pub, [INTRO, CREDITS_FINAL], previous=[INTRO, CREDITS_FINAL]) == [INTRO, CREDITS_FINAL]
        assert _writes(sql_log) == []
        assert not [sql for sql in sql_log if sql.startswith(("BEGIN", "COMMIT"))]  # not even the write lock
        assert _rows(db, "SELECT id, created_at, [index] FROM taggings ORDER BY id") == before
        assert _rows(db, "SELECT extra_data FROM media_parts") == parts_before

    @pytest.mark.parametrize("difference", ["index", "part-key"])
    def test_same_rows_with_a_stale_index_or_part_are_rewritten(self, tmp_path, difference):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder)
        indexes = (1, 0) if difference == "index" else (0, 1)
        _insert_taggings(
            db,
            (7, 563, indexes[0], "credits", 1_297_000, DUR, CREDITS_FINAL_ROW_EXTRA),
            (7, 563, indexes[1], "intro", 11_000, 37_000, INTRO_ROW_EXTRA),
        )
        payloads = {"pv:credits": CREDITS_FINAL_PAYLOAD, "pv:intros": INTRO_PAYLOAD}
        if difference == "index":
            _set_part_extra(db, 1, encode_extra_data(payloads))
        _write_one(_publisher(tmp_path, folder), [INTRO, CREDITS_FINAL])
        assert _rows(db, "SELECT text, [index] FROM taggings ORDER BY [index]") == [("credits", 0), ("intro", 1)]
        assert _rows(db, "SELECT extra_data FROM media_parts") == [(encode_extra_data(payloads),)]


class TestPlexVersionDetail:
    @pytest.mark.parametrize(("plex_pass", "version"), [(True, PLEX_VERSION), (None, None)])
    def test_capability_reports_the_plex_version(self, tmp_path, plex_pass, version):
        folder = tmp_path / "Plex Media Server"
        _make_db(folder)
        report = _publisher(tmp_path, folder, plex_pass=plex_pass).capability()
        assert report.state is Capability.READY and report.details["plex_version"] == version
