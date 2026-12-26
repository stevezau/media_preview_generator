"""When the publisher may write: Plex's version and schema, write guards and Windows drives."""

from __future__ import annotations

import os
import sqlite3
from pathlib import Path

import pytest

from media_preview_generator.markers.models import Marker
from media_preview_generator.markers.publishers.base import (
    Capability,
    ItemNotFoundError,
    PublishError,
)
from media_preview_generator.nodes.server import winplatform
from media_preview_generator.plex_db.codec import encode_extra_data, merge_part_extra_data
from media_preview_generator.plex_db.locks import plex_db_path
from tests.markers.plex_db_fixture import (
    DUR,
    NATIVE_CREDITS,
    NATIVE_INTROS,
    ON_WINDOWS,
    _exec,
    _make_db,
    _part_markers,
    _publisher,
    _rows,
    _served,
    _write_one,
    linux_mount_table,
    windows_only,
)
from tests.markers.plex_db_publisher_helpers import (
    BOTH_NATIVE,
    INTRO,
    INTROS_V6,
    INTROS_V6_VALUE,
    T,
    _plex_json,
    short_wait_slice,  # noqa: F401 - fixtures
)

# What a test's database folder reports as its filesystem: the fake mount table's root, or the Windows volume's own.
LOCAL_FS = "ntfs" if ON_WINDOWS else "ext4"


pytestmark = pytest.mark.usefixtures("plex_holds_the_database")


class TestCapability:
    @pytest.mark.parametrize(
        ("kwargs", "db", "state"),
        [
            ({"enabled": False}, True, Capability.DISABLED),
            ({"confirmed": None}, True, Capability.NEEDS_CONFIRMATION),
            ({}, False, Capability.MISCONFIGURED),
            pytest.param({"fs": "nfs4"}, True, Capability.NEEDS_LOCAL_DB, marks=linux_mount_table),
            ({"plex_pass": False}, True, Capability.NEEDS_PASS),
            ({}, "no-tag", Capability.NEEDS_PLEX_DETECTION_ONCE),
            ({}, True, Capability.READY),
            ({"plex_pass": None}, True, Capability.READY),  # Plex unreachable right now: DB checks still pass
        ],
    )
    def test_matrix(self, tmp_path, kwargs, db, state):
        folder = tmp_path / "Plex Media Server"
        if db:
            _make_db(folder, tag_row=None if db == "no-tag" else "''")
        report = _publisher(tmp_path, folder, **kwargs).capability()
        assert report.state is state, report.message
        if state is Capability.READY:
            assert report.details["fs_type"] == LOCAL_FS and report.details["db_path"].endswith(
                "com.plexapp.plugins.library.db"
            )
            # Plex unreachable: prefs aren't fetched (no second connection attempt just for UI details).
            unreachable = kwargs.get("plex_pass", True) is None
            expected = {"intro": None, "credits": None} if unreachable else {"intro": "never", "credits": "never"}
            assert report.details["detection"] == expected

    def test_empty_config_folder_is_misconfigured(self, tmp_path):
        pub = _publisher(tmp_path, "")
        assert pub.capability().state is Capability.MISCONFIGURED

    def test_unknown_marker_version_anywhere_in_the_library_blocks_writes(self, tmp_path):
        # The library-wide sample runs here (cached per job), not on every write.
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder)
        _exec(db, "INSERT INTO metadata_items (id, metadata_type, title) VALUES (8, 4, 'Other')")
        _exec(db, "INSERT INTO media_items (id, metadata_item_id) VALUES (50, 8)")
        _exec(
            db,
            "INSERT INTO media_parts (id, media_item_id, file, extra_data) VALUES (50, 50, '/data/tv/o.mkv', ?)",
            INTROS_V6,
        )
        report = _publisher(tmp_path, folder).capability()
        assert report.state is Capability.UNSUPPORTED_SCHEMA and "version 6" in report.message


class TestWriteGuards:
    @pytest.mark.parametrize(
        ("kwargs", "state"),
        [
            ({"enabled": False}, Capability.DISABLED),
            ({"confirmed": None}, Capability.NEEDS_CONFIRMATION),
            pytest.param({"fs": "nfs4"}, Capability.NEEDS_LOCAL_DB, marks=linux_mount_table),
            pytest.param({"fs": "fakeowner"}, Capability.NEEDS_LOCAL_DB, marks=linux_mount_table),
            pytest.param({"fs": "vboxsf"}, Capability.NEEDS_LOCAL_DB, marks=linux_mount_table),  # unknown type
            # The type can't be told.
            pytest.param(
                {"mountinfo_path": "/nonexistent/mountinfo"}, Capability.NEEDS_LOCAL_DB, marks=linux_mount_table
            ),
            pytest.param({"stacked_nfs": True}, Capability.NEEDS_LOCAL_DB, marks=linux_mount_table),
        ],
        ids=["disabled", "unconfirmed", "nfs4", "fakeowner", "unknown-fs", "no-mountinfo", "nfs-stacked-on-ext4"],
    )
    def test_write_rechecks_settings_and_filesystem(self, tmp_path, kwargs, state):
        # capability() is cached per job; a caller that skips it must still never write.
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder)
        kwargs = dict(kwargs)  # the parametrize dict is shared by both journal modes
        if kwargs.pop("stacked_nfs", False):
            top = os.path.realpath(folder).replace(" ", "\\040")  # mountinfo escapes spaces
            kwargs["mountinfo_lines"] = (
                f"100 22 0:50 / {top} rw - ext4 /dev/sda1 rw\n101 100 0:51 / {top} rw - nfs4 nas:/p rw\n"
            )
        pub = _publisher(tmp_path, folder, **kwargs)
        with pytest.raises(PublishError) as ei:
            _write_one(pub, [INTRO])
        assert ei.value.state is state
        assert pub.capability().state is state
        assert _rows(db, "SELECT COUNT(*) FROM taggings")[0][0] == 0
        assert _rows(db, "SELECT extra_data FROM media_parts WHERE id=1") == [(None,)]

    def test_write_without_database_is_misconfigured_and_creates_no_file(self, tmp_path):
        folder = tmp_path / "Plex Media Server"
        with pytest.raises(PublishError) as ei:
            _write_one(_publisher(tmp_path, folder), [INTRO])
        assert ei.value.state is Capability.MISCONFIGURED
        assert not os.path.exists(plex_db_path(str(folder)))

    @linux_mount_table
    def test_symlinked_config_folder_is_judged_by_its_real_mount(self, tmp_path):
        nas = tmp_path / "nas"
        _make_db(nas / "Plex Media Server")
        (tmp_path / "config").symlink_to(nas)
        folder = tmp_path / "config" / "Plex Media Server"
        pub = _publisher(
            tmp_path, folder, mountinfo_lines=f"90 22 0:77 / {os.path.realpath(nas)} rw - nfs4 nas:/x rw\n"
        )
        report = pub.capability()
        assert report.state is Capability.NEEDS_LOCAL_DB and report.details["fs_type"] == "nfs4"
        with pytest.raises(PublishError) as ei:
            _write_one(pub, [INTRO])
        assert ei.value.state is Capability.NEEDS_LOCAL_DB

    def test_config_folder_with_uri_special_characters(self, tmp_path):
        # Windows forbids "?" in a name; "#", "%" and "&" still mean something in a URI there.
        name = "Plex #2 &x=1 100%" if ON_WINDOWS else "Plex #2 ?x=1 100%"
        folder = tmp_path / name / "Plex Media Server"
        db = _make_db(folder)
        pub = _publisher(tmp_path, folder)
        assert pub.capability().state is Capability.READY
        _write_one(pub, [INTRO])
        assert _rows(db, "SELECT text FROM taggings") == [("intro",)]

    @pytest.mark.parametrize(
        ("markers", "previous"),
        [([], []), ([Marker(T.RECAP, 1_000, 9_000, ("chapters",))], [Marker(T.PREVIEW, 5, 3_005, ("chapters",))])],
        ids=["nothing", "unsupported-types-only"],
    )
    def test_nothing_to_manage_never_opens_the_database(self, tmp_path, markers, previous):
        pub = _publisher(tmp_path, tmp_path / "missing" / "Plex Media Server", enabled=False)
        assert _write_one(pub, markers, previous=previous) == []

    def test_item_id_may_be_a_metadata_key(self, tmp_path):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder)
        pub = _publisher(tmp_path, folder)
        _write_one(pub, [INTRO], item_id="/library/metadata/7")
        assert _rows(db, "SELECT metadata_item_id FROM taggings") == [(7,)]
        assert _served(db) == [(T.INTRO, 11_000, 37_000)]

    @pytest.mark.parametrize("item_id", ["", "abc", "/library/metadata/", "7a"])
    def test_non_numeric_item_id_is_not_found(self, tmp_path, item_id):
        folder = tmp_path / "Plex Media Server"
        _make_db(folder)
        pub = _publisher(tmp_path, folder)
        with pytest.raises(ItemNotFoundError):
            _write_one(pub, [INTRO], item_id=item_id)

    def test_deleted_parts_are_neither_versions_nor_rewritten(self, tmp_path):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder, parts=(("/data/tv/S01E01.mkv", None), ("/data/tv/S01E01.old.mkv", None)))
        _exec(db, "UPDATE media_parts SET deleted_at=1700000000 WHERE id=2")
        asked: list[str] = []
        pub = _publisher(tmp_path, folder, sibling_markers=asked.append)
        assert _write_one(pub, [INTRO]) == [INTRO]
        assert asked == []  # the deleted file is no version, so nothing is looked up for it
        assert _part_markers(db, 1, "pv:intros") == [{"startTimeOffset": 11_000, "endTimeOffset": 37_000}]
        assert _rows(db, "SELECT extra_data FROM media_parts WHERE id=2") == [(None,)]


class TestCapabilityDetails:
    def _db_with_other_part(self, tmp_path, extra):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder)
        _exec(db, "INSERT INTO media_items (id, metadata_item_id) VALUES (50, 8)")
        _exec(db, "INSERT INTO media_parts (id, media_item_id, file, extra_data) VALUES (50, 50, '/o.mkv', ?)", extra)
        return folder

    def test_unknown_credits_version_in_the_library_blocks_writes(self, tmp_path):
        folder = self._db_with_other_part(
            tmp_path, _plex_json({"pv:credits": NATIVE_CREDITS.replace('"version":4', '"version":5')})
        )
        report = _publisher(tmp_path, folder).capability()
        assert report.state is Capability.UNSUPPORTED_SCHEMA and "version 5" in report.message

    @pytest.mark.parametrize(
        "extra", [BOTH_NATIVE, _plex_json({"pv:intros": "", "pv:credits": ""}), 'not json but mentions "pv:intros":"{']
    )
    def test_tested_or_cleared_library_data_is_ready(self, tmp_path, extra):
        folder = self._db_with_other_part(tmp_path, extra)
        assert _publisher(tmp_path, folder).capability().state is Capability.READY

    def test_missing_column_is_unsupported_schema(self, tmp_path):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder)
        _exec(db, "ALTER TABLE media_parts RENAME COLUMN deleted_at TO removed_at")
        report = _publisher(tmp_path, folder).capability()
        assert report.state is Capability.UNSUPPORTED_SCHEMA and "media_parts" in report.message

    def test_unreadable_database_is_misconfigured(self, tmp_path):
        folder = tmp_path / "Plex Media Server"
        db = Path(plex_db_path(str(folder)))
        db.parent.mkdir(parents=True)
        db.write_bytes(b"this is not a sqlite database" * 10)
        report = _publisher(tmp_path, folder).capability()
        assert report.state is Capability.MISCONFIGURED and "not a database" in report.message

    def test_ready_details_survive_detection_prefs_failing(self, tmp_path):
        folder = tmp_path / "Plex Media Server"
        _make_db(folder)
        pub = _publisher(tmp_path, folder, plex_pass=True)
        pub._server.get_marker_detection_prefs.side_effect = RuntimeError("down")
        report = pub.capability()
        pub._server.get_marker_detection_prefs.assert_called_once_with()
        assert report.state is Capability.READY
        assert report.details["detection"] == {"intro": None, "credits": None}
        assert report.details["plex_pass"] is True

    @linux_mount_table
    def test_network_share_report_names_the_filesystem(self, tmp_path):
        folder = tmp_path / "Plex Media Server"
        _make_db(folder)
        pub = _publisher(tmp_path, folder, fs="cifs")
        report = pub.capability()
        assert report.state is Capability.NEEDS_LOCAL_DB
        # Loudness, voice activity and chapter thumbnails show the same sentence, so it names no feature.
        assert report.message == (
            "Plex's database is on a network share (cifs). This app must run on the same machine as Plex to write to "
            "it; Plex stays read-only."
        )
        assert report.details["fs_type"] == "cifs"
        pub._server.get_server_status.assert_not_called()


class TestSchemaGuards:
    def test_newest_parts_are_sampled_first(self, tmp_path):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder)
        good = _plex_json({"pv:intros": NATIVE_INTROS})
        conn = sqlite3.connect(db)
        conn.execute("INSERT INTO media_items (id, metadata_item_id) VALUES (100, 8)")
        conn.executemany(
            "INSERT INTO media_parts (id, media_item_id, file, extra_data) VALUES (?, 100, ?, ?)",
            [(100 + n, f"/o{n}.mkv", good) for n in range(60)] + [(200, "/newest.mkv", INTROS_V6)],
        )
        conn.commit()
        conn.close()
        report = _publisher(tmp_path, folder).capability()
        assert report.state is Capability.UNSUPPORTED_SCHEMA and "version 6" in report.message

    def test_an_older_url_form_part_is_sampled_beside_the_newest_json_ones(self, tmp_path):
        # Plex's credits final migration rewrites parts where they are, so a URL-encoded part keeps its old id: it
        # must not fall out of the sample behind newer JSON parts.
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder)
        good = _plex_json({"pv:intros": NATIVE_INTROS})
        conn = sqlite3.connect(db)
        conn.execute("INSERT INTO media_items (id, metadata_item_id) VALUES (100, 8)")
        conn.executemany(
            "INSERT INTO media_parts (id, media_item_id, file, extra_data) VALUES (?, 100, ?, ?)",
            [(100, "/old.mkv", encode_extra_data({"pv:intros": INTROS_V6_VALUE}, url_form=True))]
            + [(101 + n, f"/o{n}.mkv", good) for n in range(60)],
        )
        conn.commit()
        conn.close()
        report = _publisher(tmp_path, folder).capability()
        assert report.state is Capability.UNSUPPORTED_SCHEMA and "version 6" in report.message

    def test_two_marker_tag_rows_are_unsupported(self, tmp_path):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder)
        _exec(db, "INSERT INTO tags (id, tag, tag_type) VALUES (900, '', 12)")
        pub = _publisher(tmp_path, folder)
        assert pub.capability().state is Capability.UNSUPPORTED_SCHEMA
        with pytest.raises(PublishError) as ei:
            _write_one(pub, [INTRO])
        assert ei.value.state is Capability.UNSUPPORTED_SCHEMA
        assert _rows(db, "SELECT COUNT(*) FROM taggings")[0][0] == 0

    @pytest.mark.parametrize("table", ["taggings", "media_parts"])
    def test_a_trigger_on_a_table_we_write_is_unsupported(self, tmp_path, table):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder)
        _exec(db, f"CREATE TRIGGER surprise AFTER UPDATE ON {table} BEGIN SELECT 1; END")
        pub = _publisher(tmp_path, folder)
        report = pub.capability()
        assert report.state is Capability.UNSUPPORTED_SCHEMA and table in report.message
        with pytest.raises(PublishError) as ei:
            _write_one(pub, [INTRO])
        assert ei.value.state is Capability.UNSUPPORTED_SCHEMA

    def test_plex_s_own_triggers_on_other_tables_are_fine(self, tmp_path):
        # PMS 1.43.4 has fts4 triggers on metadata_items and tags only.
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder)
        _exec(db, "CREATE TRIGGER fts4_like AFTER UPDATE ON metadata_items BEGIN SELECT 1; END")
        _exec(db, "CREATE TRIGGER fts4_tags_like AFTER UPDATE ON tags BEGIN SELECT 1; END")
        assert _publisher(tmp_path, folder).capability().state is Capability.READY

    @pytest.mark.parametrize(
        "existing",
        [_plex_json({"ma:x": 1}), _plex_json({"ma:y": True}), _plex_json({"pv:intros": None}), _plex_json({"url": 5})],
        ids=["int", "bool", "null-marker", "non-string-url"],
    )
    def test_non_string_extra_data_values_are_unsupported(self, existing):
        with pytest.raises(PublishError) as ei:
            merge_part_extra_data(existing, [INTRO], {T.INTRO}, DUR)
        assert ei.value.state is Capability.UNSUPPORTED_SCHEMA

    def test_deleted_media_item_is_ignored_even_if_its_part_is_not(self, tmp_path):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder, parts=(("/data/tv/S01E01.mkv", None), ("/data/tv/S01E01.old.mkv", None)))
        _exec(db, "UPDATE media_items SET deleted_at=1700000000 WHERE id=2")
        _write_one(_publisher(tmp_path, folder), [INTRO])
        assert _rows(db, "SELECT extra_data FROM media_parts WHERE id=2") == [(None,)]

    @pytest.mark.parametrize(
        ("table", "column"),
        [
            ("media_items", "deleted_at"),
            ("media_items", "proxy_type"),
            ("media_items", "duration"),
            ("media_parts", "size"),
        ],
    )
    def test_media_items_columns_we_read_are_required(self, tmp_path, table, column):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder)
        _exec(db, f"ALTER TABLE {table} RENAME COLUMN {column} TO renamed_{column}")
        report = _publisher(tmp_path, folder).capability()
        assert report.state is Capability.UNSUPPORTED_SCHEMA and column in report.message

    def test_detection_prefs_are_not_fetched_when_plex_is_unreachable(self, tmp_path):
        folder = tmp_path / "Plex Media Server"
        _make_db(folder)
        pub = _publisher(tmp_path, folder, plex_pass=None)
        report = pub.capability()
        assert report.state is Capability.READY
        assert report.details["detection"] == {"intro": None, "credits": None}
        pub._server.get_marker_detection_prefs.assert_not_called()


def _unc(path: Path) -> Path:
    """``path`` through this machine's administrative share: the same file, on a network drive."""
    drive, rest = os.path.splitdrive(str(path))
    unc = Path(rf"\\localhost\{drive[0]}${rest}")
    if not unc.is_dir():
        pytest.skip("the administrative share isn't reachable here")
    return unc


@windows_only
class TestWindowsDrives:
    """What the mount-table tests refuse on Linux, refused through the drive type on Windows."""

    def test_a_database_on_a_network_drive_is_refused(self, tmp_path):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder)
        pub = _publisher(tmp_path, _unc(folder))
        report = pub.capability()
        assert report.state is Capability.NEEDS_LOCAL_DB and "network share (network drive)" in report.message
        assert report.details["fs_type"] == "network drive"
        pub._server.get_server_status.assert_not_called()
        with pytest.raises(PublishError) as ei:
            _write_one(pub, [INTRO])
        assert ei.value.state is Capability.NEEDS_LOCAL_DB
        assert _rows(db, "SELECT COUNT(*) FROM taggings")[0][0] == 0

    def test_a_symlinked_config_folder_is_judged_by_where_it_points(self, tmp_path):
        nas = tmp_path / "nas"
        _make_db(nas / "Plex Media Server")
        (tmp_path / "config").symlink_to(_unc(nas), target_is_directory=True)
        report = _publisher(tmp_path, tmp_path / "config" / "Plex Media Server").capability()
        assert report.state is Capability.NEEDS_LOCAL_DB and report.details["fs_type"] == "network drive"

    @pytest.mark.parametrize(
        ("kind", "label"),
        [
            (winplatform.DRIVE_UNKNOWN, "unknown drive"),
            (winplatform.DRIVE_REMOVABLE, "removable drive"),
            (winplatform.DRIVE_RAMDISK, "ram disk"),
        ],
        ids=["unknown", "removable", "ramdisk"],
    )
    def test_a_drive_that_isnt_a_fixed_disk_is_refused(self, tmp_path, monkeypatch, kind, label):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder)
        monkeypatch.setattr(winplatform, "drive_type", lambda _path: kind)
        pub = _publisher(tmp_path, folder)
        report = pub.capability()
        assert report.state is Capability.NEEDS_LOCAL_DB and f"local disk ({label})" in report.message
        with pytest.raises(PublishError):
            _write_one(pub, [INTRO])
        assert _rows(db, "SELECT COUNT(*) FROM taggings")[0][0] == 0

    def test_an_unwritable_database_names_the_windows_users(self, tmp_path):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder)
        db.chmod(0o444)
        try:
            report = _publisher(tmp_path, folder).capability()
        finally:
            db.chmod(0o666)
        assert report.state is Capability.MISCONFIGURED
        assert os.environ["USERNAME"].lower() in report.details["writer_uid"].lower()
        assert "\\" in report.details["db_owner_uid"]


class TestPlexVersionRules:
    @pytest.mark.parametrize(
        ("version", "expected"),
        [
            ("1.43.3.1", "Loudness analysis needs Plex 1.43.4 or newer. Update Plex."),
            ("", "Loudness analysis couldn't read Plex's version. Check the Plex connection, then try again."),
            (None, "Loudness analysis couldn't read Plex's version. Check the Plex connection, then try again."),
        ],
    )
    def test_version_refusal_names_what_to_do(self, version, expected):
        from media_preview_generator.plex_db.errors import pms_version_refusal

        assert pms_version_refusal("Loudness analysis", version) == expected
