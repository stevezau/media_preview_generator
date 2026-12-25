"""PlexMarkerPublisher against a real SQLite file with Plex 1.43's schema."""

from __future__ import annotations

import contextlib
import dataclasses
import json
import os
import sqlite3
import subprocess
import sys
import threading
import time
import urllib.parse
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import MagicMock, patch

import pytest

from media_preview_generator.markers.decide import FileLimits
from media_preview_generator.markers.models import Marker, MarkerType
from media_preview_generator.markers.publishers import plex_db
from media_preview_generator.markers.publishers.base import (
    UNREADABLE_IN_A_ROW,
    Capability,
    DatabaseBusyError,
    ItemNotFoundError,
    MarkerPublisher,
    PublishError,
    Shown,
    cancellable_waits,
    stopped_unreadable,
)
from media_preview_generator.markers.publishers.plex_db import (
    LocalPlexDb,
    PlexMarkerPublisher,
    encode_extra_data,
    merge_part_extra_data,
    plex_db_path,
)
from media_preview_generator.markers.settings import ServerMarkersSettings
from media_preview_generator.nodes.server import winplatform
from media_preview_generator.servers.base import ServerConfig, ServerType

T = MarkerType
FIX = Path(__file__).resolve().parents[1] / "fixtures" / "markers"
DUR = 1_320_000
INTRO = Marker(T.INTRO, 11_000, 37_000, ("chapters",))
CREDITS_FINAL = Marker(T.CREDITS, 1_299_000, DUR, ("chapters",))
CREDITS_NONFINAL = Marker(T.CREDITS, 1_200_000, 1_250_000, ("theintrodb", "skipdb"))
NATIVE_INTROS = (
    '{"MediaPartMarkersArray":{"attributeName":"intros","version":5,'
    '"MediaPartMarker":[{"startTimeOffset":990,"endTimeOffset":29306}]}}'
)
NATIVE_CREDITS = (
    '{"MediaPartMarkersArray":{"attributeName":"credits","version":4,'
    '"MediaPartMarker":[{"startTimeOffset":1154521,"endTimeOffset":1188521}]}}'
)


def _plex_json(d: dict) -> str:
    # Plex stores compact JSON; the capability sample's LIKE '%"pv:intros":"{%' only matches that form.
    return json.dumps(d, separators=(",", ":"))


BOTH_NATIVE = _plex_json({"pv:credits": NATIVE_CREDITS, "pv:intros": NATIVE_INTROS, "url": "z"})
INTROS_V6_VALUE = NATIVE_INTROS.replace('"version":5', '"version":6')
INTROS_V6 = _plex_json({"pv:intros": INTROS_V6_VALUE})
# What we store for INTRO / CREDITS_FINAL (credits start = served - 2000 ms).
INTRO_PAYLOAD = (
    '{"MediaPartMarkersArray":{"attributeName":"intros","version":5,'
    '"MediaPartMarker":[{"startTimeOffset":11000,"endTimeOffset":37000}]}}'
)
CREDITS_FINAL_PAYLOAD = (
    '{"MediaPartMarkersArray":{"attributeName":"credits","version":4,'
    '"MediaPartMarker":[{"startTimeOffset":1297000,"endTimeOffset":1320000,"final":true}]}}'
)
INTRO_ROW_EXTRA = '{"pv:version":"5","url":"pv%3Aversion=5"}'
CREDITS_ROW_EXTRA = '{"pv:version":"4","url":"pv%3Aversion=4"}'
CREDITS_FINAL_ROW_EXTRA = '{"pv:final":"1","pv:version":"4","url":"pv%3Afinal=1&pv%3Aversion=4"}'
_JOURNAL_MODE = "delete"
PLEX_VERSION = "1.43.4.10903-e5521bd8c"
ON_WINDOWS = sys.platform == "win32"
# What a test's database folder reports as its filesystem: the fake mount table's root, or the Windows volume's own.
LOCAL_FS = "ntfs" if ON_WINDOWS else "ext4"
# These tests write a Linux mount table (/proc/self/mountinfo) to stand for the disk the database is on. Windows has
# none: there the drive type decides, and TestWindowsDrives refuses the same setups through it.
linux_mount_table = pytest.mark.skipif(
    ON_WINDOWS, reason="simulates a Linux mount table; Windows decides by drive type (TestWindowsDrives)"
)
windows_only = pytest.mark.skipif(not ON_WINDOWS, reason="Windows drive types and locks")


@pytest.fixture(autouse=True, params=["delete", "wal"])
def journal_mode(request, monkeypatch):
    """Every DB test runs on both journal modes: SQLite's default and WAL, which Plex uses."""
    monkeypatch.setitem(globals(), "_JOURNAL_MODE", request.param)
    return request.param


@pytest.fixture(autouse=True)
def short_wait_slice(monkeypatch):
    """Lock waits poll every 50 ms, not 1 s: a timeout or cancel is noticed that much sooner, so tests can wait less."""
    monkeypatch.setattr(plex_db, "WAIT_SLICE_S", 0.05)


# TestLockDomain overrides plex_holds_the_database and uses the real probe.
pytestmark = pytest.mark.usefixtures("plex_holds_the_database")


def _writes(log: list[str]) -> list[str]:
    return [sql for sql in log if sql.split(None, 1)[0].upper() in {"INSERT", "UPDATE", "DELETE", "REPLACE"}]


@contextlib.contextmanager
def _committed_once_the_publisher_asks_for_the_lock(locker: sqlite3.Connection):
    """Commit ``locker``'s open write (another program holding Plex's write lock) as soon as the publisher asks for
    that lock (``LocalPlexDb._begin_write``): after the publisher's read before the lock, and before it holds the lock,
    however slow the machine. A timer let a slow start read after the commit, so the lock was never waited for."""
    asked = threading.Event()
    begin_write = LocalPlexDb._begin_write

    def asking(conn, deadline):
        asked.set()
        begin_write(conn, deadline)

    def commit():
        asked.wait()
        locker.execute("COMMIT")
        locker.close()

    committer = threading.Thread(target=commit, daemon=True)
    with patch.object(LocalPlexDb, "_begin_write", staticmethod(asking)):
        committer.start()
        try:
            yield
        finally:
            asked.set()  # a publisher that never asked: the other program's write still lands
            committer.join(timeout=30)


def _make_db(
    folder: Path,
    *,
    tag_row: str | None = "''",
    parts=(("/data/tv/S01E01.mkv", None),),
    metadata_item_id=7,
    journal_mode: str | None = None,
):
    db = Path(plex_db_path(str(folder)))
    db.parent.mkdir(parents=True)
    conn = sqlite3.connect(db)
    conn.execute(f"PRAGMA journal_mode={journal_mode or _JOURNAL_MODE}")
    # The schema is 48 CREATE TABLE/INDEX statements; each fsyncs its own autocommit
    # transaction by default. synchronous=OFF plus one BEGIN...COMMIT around the load
    # collapses that to a single fsync. Test DBs are throwaway, so durability doesn't
    # matter here -- this only touches how the fixture loads the schema, not the
    # journal mode or sync setting the publisher tests under it are exercising.
    conn.execute("PRAGMA synchronous=OFF")
    conn.executescript("BEGIN;\n" + (FIX / "plex_schema_1_43.sql").read_text() + "\nCOMMIT;")
    conn.execute("INSERT INTO metadata_items (id, metadata_type, title) VALUES (?, 4, 'Ep')", (metadata_item_id,))
    if tag_row is not None:
        conn.execute("INSERT INTO tags (id, tag, tag_type) VALUES (562, NULL, 12)")
        if tag_row == "''":
            conn.execute("INSERT INTO tags (id, tag, tag_type) VALUES (563, '', 12)")
    for n, (file, extra) in enumerate(parts, start=1):
        conn.execute("INSERT INTO media_items (id, metadata_item_id) VALUES (?, ?)", (n, metadata_item_id))
        conn.execute(
            "INSERT INTO media_parts (id, media_item_id, file, extra_data) VALUES (?, ?, ?, ?)", (n, n, file, extra)
        )
    conn.commit()
    conn.close()
    return db


def _mountinfo(tmp_path, fs="ext4", extra_lines=""):
    p = tmp_path / "mountinfo"
    p.write_text(f"22 1 259:2 / / rw - {fs} /dev/root rw\n{extra_lines}")
    return str(p)


def _as_spans(decided):
    """A sibling's decided markers as the store holds them: a tuple of spans per type (a lone marker is one span)."""
    if decided is None:
        return None
    return {mtype: m if isinstance(m, tuple) else (m,) for mtype, m in decided.items()}


def _publisher(
    tmp_path,
    folder,
    *,
    enabled=True,
    confirmed="2026-09-13T00:00:00+00:00",
    fs="ext4",
    plex_pass=True,
    sibling_markers=None,
    mappings=None,
    libraries=None,
    mountinfo_lines="",
    mountinfo_path=None,
    settings_provider=None,
    redetect="restore",
):
    server = MagicMock()
    server.get_server_status.return_value = (
        None if plex_pass is None else {"plex_pass": plex_pass, "version": PLEX_VERSION}
    )
    server.get_marker_detection_prefs.return_value = {"intro": "never", "credits": "never"}
    cfg = ServerConfig(
        id="plex-1",
        type=ServerType.PLEX,
        name="Plex",
        enabled=True,
        url="http://p",
        auth={},
        output={"plex_config_folder": str(folder)},
        path_mappings=mappings or [],
        libraries=list(libraries or []),
    )
    settings = ServerMarkersSettings(enabled, None, confirmed, redetect)
    return PlexMarkerPublisher(
        server,
        cfg,
        settings,
        sibling_markers=None if sibling_markers is None else (lambda path: _as_spans(sibling_markers(path))),
        settings_provider=settings_provider,
        mountinfo_path=mountinfo_path or _mountinfo(tmp_path, fs, mountinfo_lines),
    )


def _rows(db, sql, *params):
    conn = sqlite3.connect(db)
    try:
        return conn.execute(sql, params).fetchall()
    finally:
        conn.close()


def _served(db, item=7):
    """What Plex serves for the item: its intro/credits rows on the marker tag, in served times (start order)."""
    rows = _rows(
        db,
        "SELECT text, time_offset, end_time_offset, t.extra_data FROM taggings t JOIN tags g ON g.id = t.tag_id "
        "WHERE t.metadata_item_id=? AND g.tag_type=12 AND g.tag='' AND t.text IN ('intro','credits') "
        "ORDER BY t.time_offset",
        item,
    )
    out = []
    for text, start, end, extra in rows:
        mtype = MarkerType.INTRO if text == "intro" else MarkerType.CREDITS
        out.append((mtype, *plex_db._served_times(mtype, int(start), int(end), plex_db._row_is_final(extra))))
    return out


class TestExtraDataEncoding:
    def test_rebuilding_native_extra_data_is_byte_identical(self):
        native = (FIX / "plex_part_extra_data_native.json").read_text().strip()
        d = json.loads(native)
        d.pop("url")
        assert encode_extra_data(d) == native

    def test_merge_writes_both_keys_and_rebuilds_url(self):
        native = (FIX / "plex_part_extra_data_native.json").read_text().strip()
        out = json.loads(merge_part_extra_data(native, [INTRO, CREDITS_FINAL], {T.INTRO, T.CREDITS}, DUR))
        assert out["pv:intros"] == (
            '{"MediaPartMarkersArray":{"attributeName":"intros","version":5,'
            '"MediaPartMarker":[{"startTimeOffset":11000,"endTimeOffset":37000}]}}'
        )
        assert out["pv:credits"] == (
            '{"MediaPartMarkersArray":{"attributeName":"credits","version":4,'
            '"MediaPartMarker":[{"startTimeOffset":1297000,"endTimeOffset":1320000,"final":true}]}}'
        )
        assert out["ma:container"] == "mkv" and out["pv:deepAnalysisDate"] == "1651985592"
        assert list(out) == sorted(k for k in out if k != "url") + ["url"]
        rebuilt = dict(out)
        rebuilt.pop("url")
        assert json.loads(encode_extra_data(rebuilt))["url"] == out["url"]
        assert "pv%3Aintros=%7B%22MediaPartMarkersArray" in out["url"]

    @pytest.mark.parametrize(
        ("existing", "wanted", "managed", "previous", "intros", "credits"),
        [
            (None, [INTRO], {T.INTRO}, [], "set", "absent"),
            ("", [CREDITS_FINAL], {T.CREDITS}, [], "absent", "set"),
            (BOTH_NATIVE, [INTRO], {T.INTRO}, [], "set", "keep"),
            # We removed our intro: the key goes, so Plex's own detection may analyse the part again.
            (_plex_json({"pv:intros": INTRO_PAYLOAD, "url": "z"}), [], {T.INTRO}, [INTRO], "absent", "absent"),
            # Plex re-detected since we published: its intro stays.
            (BOTH_NATIVE, [], {T.INTRO}, [INTRO], "native", "keep"),
            (_plex_json({"pv:intros": "", "url": "z"}), [INTRO], {T.INTRO}, [], "set", "absent"),  # cleared earlier
            (BOTH_NATIVE, [INTRO, CREDITS_NONFINAL], {T.INTRO, T.CREDITS}, [], "set", "set"),
        ],
        ids=["add-intro", "add-credits", "keep-other-type", "remove-ours", "keep-redetected", "over-empty", "both"],
    )
    def test_merge_matrix(self, existing, wanted, managed, previous, intros, credits):
        out = json.loads(merge_part_extra_data(existing, wanted, managed, DUR, previous=previous))
        expect = {
            "set": lambda v: v.startswith('{"MediaPartMarkersArray"') and v not in (NATIVE_INTROS, NATIVE_CREDITS),
            "absent": lambda v: v is None,
            "keep": lambda v: v == NATIVE_CREDITS,
            "native": lambda v: v == NATIVE_INTROS,
        }
        assert expect[intros](out.get("pv:intros"))
        assert expect[credits](out.get("pv:credits"))
        assert "url" in out

    def test_non_final_credits_shifts_end_and_omits_final(self):
        out = json.loads(merge_part_extra_data(None, [CREDITS_NONFINAL], {T.CREDITS}, DUR))
        marker = json.loads(out["pv:credits"])["MediaPartMarkersArray"]["MediaPartMarker"]
        assert marker == [{"startTimeOffset": 1_198_000, "endTimeOffset": 1_252_000}]

    @pytest.mark.parametrize(
        "existing",
        [
            "{not json",
            "[1, 2]",
            INTROS_V6,  # the type we write
            _plex_json({"pv:credits": NATIVE_CREDITS.replace('"version":4', '"version":5')}),  # a type we only keep
            _plex_json({"pv:credits": NATIVE_CREDITS.replace('"credits","version"', '"outros","version"')}),
            _plex_json({"pv:intros": "not json"}),
        ],
        ids=["not-json", "not-object", "intro-v6", "credits-v5-kept", "wrong-attribute", "marker-value-not-json"],
    )
    def test_unknown_existing_data_raises_unsupported_schema(self, existing):
        with pytest.raises(PublishError) as ei:
            merge_part_extra_data(existing, [INTRO], {T.INTRO}, DUR)
        assert ei.value.state is Capability.UNSUPPORTED_SCHEMA


# A real part Plex 1.43.4's one-time CreditsFinalAttributeMigration rewrote in its older URL-encoded form (first
# database optimize): our non-final credits there got "final":1.
URL_FORM_PART = (FIX / "plex_part_extra_data_url_form.txt").read_text().strip()
# The same part as this app wrote it before the migration: the credits entry without "final".
URL_FORM_PART_NOT_FINAL = URL_FORM_PART.replace("%2C%22final%22%3A1%7D%5D", "%7D%5D")
URL_INTRO = Marker(T.INTRO, 127_000, 214_000, ("chapters",))
URL_CREDITS = Marker(T.CREDITS, 1_326_000, 1_415_000, ("chapters",))
URL_DUR = 1_422_004
INTRO_PAYLOAD_URL = (
    "%7B%22MediaPartMarkersArray%22%3A%7B%22attributeName%22%3A%22intros%22%2C%22version%22%3A5%2C"
    "%22MediaPartMarker%22%3A%5B%7B%22startTimeOffset%22%3A11000%2C%22endTimeOffset%22%3A37000%7D%5D%7D%7D"
)
CREDITS_NONFINAL_PAYLOAD = (
    '{"MediaPartMarkersArray":{"attributeName":"credits","version":4,'
    '"MediaPartMarker":[{"startTimeOffset":1198000,"endTimeOffset":1252000}]}}'
)


class TestUrlFormExtraData:
    """Plex's older URL-encoded extra_data (``k=v&...``, sorted keys, no ``url`` field) is read and written back as is."""

    def test_rebuilding_plex_s_url_form_is_byte_identical(self):
        fields, url_form = plex_db.decode_extra_data(URL_FORM_PART)
        assert url_form is True
        assert fields["pv:credits"] == (
            '{"MediaPartMarkersArray":{"attributeName":"credits","version":4,'
            '"MediaPartMarker":[{"startTimeOffset":1324000,"endTimeOffset":1417000,"final":1}]}}'
        )
        assert sorted(fields) == ["ma:container", "ma:videoProfile", "pv:chapters", "pv:credits", "pv:intros"]
        assert encode_extra_data(fields, url_form=True) == URL_FORM_PART

    def test_json_form_keeps_its_url_field_and_is_not_url_form(self):
        native = (FIX / "plex_part_extra_data_native.json").read_text().strip()
        fields, url_form = plex_db.decode_extra_data(native)
        assert url_form is False and fields == json.loads(native)

    def test_our_changed_credits_are_written_back_in_the_part_s_url_form(self):
        # The refused parts: Plex flagged our non-final credits final; "Use ours" writes our flag back.
        out = merge_part_extra_data(
            URL_FORM_PART, [URL_INTRO, URL_CREDITS], {T.INTRO, T.CREDITS}, URL_DUR, previous=[URL_INTRO, URL_CREDITS]
        )
        assert out == URL_FORM_PART_NOT_FINAL

    def test_a_final_1_entry_serving_the_wanted_final_credits_is_left_byte_for_byte(self):
        # Plex writes "final":1 as well as true; either way the entry serves its stored end.
        final_credits = Marker(T.CREDITS, 1_326_000, 1_417_000, ("chapters",))
        out = merge_part_extra_data(URL_FORM_PART, [URL_INTRO, final_credits], {T.INTRO, T.CREDITS}, 1_418_000)
        assert out == URL_FORM_PART

    @pytest.mark.parametrize("final", [True, 1], ids=["true", "1"])
    def test_both_final_spellings_read_as_final(self, final):
        value = json.dumps(
            {
                "MediaPartMarkersArray": {
                    "attributeName": "credits",
                    "version": 4,
                    "MediaPartMarker": [{"startTimeOffset": 1_297_000, "endTimeOffset": DUR, "final": final}],
                }
            },
            separators=(",", ":"),
        )
        assert plex_db._part_entries(T.CREDITS, value) == [(1_299_000, DUR, True)]

    @pytest.mark.parametrize("url_form", [False, True], ids=["json", "url-form"])
    @pytest.mark.parametrize("other_keys", [True, False], ids=["other-keys", "no-other-keys"])
    @pytest.mark.parametrize(
        ("marker", "key", "payload"),
        [
            (INTRO, "pv:intros", INTRO_PAYLOAD),
            (CREDITS_FINAL, "pv:credits", CREDITS_FINAL_PAYLOAD),
            (CREDITS_NONFINAL, "pv:credits", CREDITS_NONFINAL_PAYLOAD),
        ],
        ids=["intro", "credits-final", "credits-not-final"],
    )
    def test_merge_keeps_the_part_s_form_and_its_other_keys(self, url_form, other_keys, marker, key, payload):
        # Plex's own marker of the same type is on the part; without other keys it is the part's only key.
        native = NATIVE_INTROS if key == "pv:intros" else NATIVE_CREDITS
        others = {"ma:container": "mkv", "pv:chapters": '{"Chapters":{"Chapter":[]}}'} if other_keys else {}
        existing = encode_extra_data({**others, key: native}, url_form=url_form)
        out = merge_part_extra_data(existing, [marker], {marker.type}, DUR)
        assert out == encode_extra_data({**others, key: payload}, url_form=url_form)
        assert out.startswith("{") is not url_form

    def test_url_form_output_literal(self):
        out = merge_part_extra_data("ma%3Acontainer=mkv", [INTRO], {T.INTRO}, DUR)
        assert out == f"ma%3Acontainer=mkv&pv%3Aintros={INTRO_PAYLOAD_URL}"

    @pytest.mark.parametrize(
        ("other_keys", "expected"),
        [(True, "ma%3Acontainer=mkv"), (False, "")],
        ids=["other-keys-stay", "nothing-left"],
    )
    def test_removing_ours_from_a_url_form_part(self, other_keys, expected):
        fields = {"pv:intros": INTRO_PAYLOAD, **({"ma:container": "mkv"} if other_keys else {})}
        out = merge_part_extra_data(encode_extra_data(fields, url_form=True), [], {T.INTRO}, DUR, previous=[INTRO])
        assert out == expected

    @pytest.mark.parametrize(
        "existing",
        [
            "ma%3Acontainer",  # no "="
            "pv%3Aintros=x&ma%3Acontainer=mkv",  # keys not sorted
            "ma%3acontainer=mkv",  # lower-case escape
            "ma:container=mkv",  # ":" not escaped
            "ma%3Acontainer=a+b",  # "+" Plex escapes as %2B
            "ma%3Acontainer=%FF",  # not UTF-8
            "ma%3Acontainer=mkv&ma%3Acontainer=avi",  # a key twice
            "ma%3Acontainer=mkv&url=x",  # a url field belongs to the JSON form
            f"pv%3Aintros={urllib.parse.quote(INTROS_V6_VALUE, safe='')}",  # the untested marker version
        ],
        ids=[
            "no-equals",
            "unsorted",
            "lower-case",
            "unescaped",
            "plus",
            "not-utf8",
            "duplicate",
            "url-key",
            "intro-v6",
        ],
    )
    def test_anything_plex_would_not_write_is_still_unsupported(self, existing):
        with pytest.raises(PublishError) as ei:
            merge_part_extra_data(existing, [INTRO], {T.INTRO}, DUR)
        assert ei.value.state is Capability.UNSUPPORTED_SCHEMA

    @pytest.mark.parametrize(
        ("extra", "final"),
        [
            (CREDITS_FINAL_ROW_EXTRA, True),
            (CREDITS_ROW_EXTRA, False),
            ("pv%3Afinal=1&pv%3Aversion=4", True),
            ("pv%3Aversion=4", False),
            (None, False),
            ("not readable", False),
        ],
        ids=["json-final", "json-not-final", "url-final", "url-not-final", "none", "unreadable"],
    )
    def test_taggings_final_flag_in_either_form(self, extra, final):
        assert plex_db._row_is_final(extra) is final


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
        conn = sqlite3.connect(db)
        conn.execute(
            "INSERT INTO taggings (metadata_item_id, tag_id, [index], text, time_offset, end_time_offset, "
            "thumb_url, created_at, extra_data) VALUES (7, 563, 0, 'intro', 76508, 112748, '', 1, 'n'), "
            "(7, 563, 1, 'credits', 1264953, 1296953, '', 1, 'n'), (7, 999, 0, 'bookmark', 5, 6, '', 1, 'b'), "
            "(7, 999, 1, 'intro', 7, 8, '', 1, 'other tag'), (8, 563, 0, 'intro', 1, 2, '', 1, 'other item')"
        )
        conn.commit()
        conn.close()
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

    def test_unknown_item_raises_not_found(self, tmp_path):
        folder = tmp_path / "Plex Media Server"
        _make_db(folder)
        with pytest.raises(PublishError, match="not found"):
            _publisher(tmp_path, folder).write("999", [INTRO], previous=[], duration_ms=DUR, canonical_path="/x.mkv")

    def test_missing_column_is_unsupported_schema_and_writes_nothing(self, tmp_path):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder)
        conn = sqlite3.connect(db)
        conn.execute("ALTER TABLE taggings RENAME COLUMN end_time_offset TO end_offset_ms")
        conn.commit()
        conn.close()
        with pytest.raises(PublishError) as ei:
            _publisher(tmp_path, folder).write(
                "7", [INTRO], previous=[], duration_ms=DUR, canonical_path="/data/tv/S01E01.mkv"
            )
        assert ei.value.state is Capability.UNSUPPORTED_SCHEMA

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
        conn = sqlite3.connect(db)
        conn.execute(
            "INSERT INTO taggings (metadata_item_id, tag_id, [index], text, time_offset, end_time_offset, "
            "thumb_url, created_at, extra_data) VALUES (7, 563, 0, 'intro', 76508, 112748, '', 1, 'n')"
        )
        conn.commit()
        conn.close()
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

    @pytest.mark.parametrize(
        "sibling",
        [None, {}, {T.INTRO: Marker(T.INTRO, 14_000, 40_000, ("chapters",))}],
        ids=["undecided", "decided-without-intro", "disagrees"],
    )
    def test_the_first_version_holding_a_type_decides_it_without_waiting(self, tmp_path, sibling):
        # The calling file is the item's first version (lowest media_item_id): a sibling never checked, decided
        # without the type, or disagreeing by more than 2 s neither holds the write back nor changes its times.
        db, pub = self._write(tmp_path, sibling)
        ours = pub.write("7", [INTRO], previous=[], duration_ms=DUR, canonical_path="/data/tv/S01E01 - 1080p.mkv")
        assert ours == [INTRO]
        assert _rows(db, "SELECT text, time_offset, end_time_offset FROM taggings") == [("intro", 11_000, 37_000)]
        assert [json.loads(r[0])["pv:intros"] for r in _rows(db, "SELECT extra_data FROM media_parts ORDER BY id")] == [
            INTRO_PAYLOAD,
            INTRO_PAYLOAD,
        ]

    def test_a_disagreeing_first_version_wins_over_the_calling_file(self, tmp_path):
        # Plex numbered the 2160p version first; its intro is 3 s later than the calling 1080p file's.
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder, parts=tuple(reversed(self.PARTS)))
        first = {T.INTRO: Marker(T.INTRO, 14_000, 40_000, ("chapters",))}
        pub = _publisher(tmp_path, folder, sibling_markers=lambda path: first if path.endswith("2160p.mkv") else None)
        ours = pub.write("7", [INTRO], previous=[], duration_ms=DUR, canonical_path="/data/tv/S01E01 - 1080p.mkv")
        assert [(m.type, m.start_ms, m.end_ms) for m in ours] == [(T.INTRO, 14_000, 40_000)]
        assert _rows(db, "SELECT text, time_offset, end_time_offset FROM taggings") == [("intro", 14_000, 40_000)]

    def test_a_type_only_a_sibling_holds_is_written_from_it(self, tmp_path):
        # The calling file found nothing (NO_EVIDENCE) and takes its old credits off; the item still shows the version
        # that has an intro. (With nothing decided and nothing of ours on record, write doesn't read Plex at all: the
        # sibling's own run already left its markers on every part.)
        db, pub = self._write(tmp_path, {T.INTRO: INTRO})
        ours = pub.write(
            "7", [], previous=[CREDITS_FINAL], duration_ms=DUR, canonical_path="/data/tv/S01E01 - 1080p.mkv"
        )
        assert ours == [INTRO]
        assert _rows(db, "SELECT text, time_offset, end_time_offset FROM taggings") == [("intro", 11_000, 37_000)]

    def test_no_version_holding_a_type_leaves_it_off(self, tmp_path):
        db, pub = self._write(tmp_path, {})
        assert pub.write("7", [], previous=[], duration_ms=DUR, canonical_path="/data/tv/S01E01 - 1080p.mkv") == []
        assert _rows(db, "SELECT COUNT(*) FROM taggings")[0][0] == 0

    def test_stacked_parts_in_one_version_are_refused(self, tmp_path):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder)
        conn = sqlite3.connect(db)
        conn.execute("INSERT INTO media_parts (id, media_item_id, file) VALUES (2, 1, '/data/tv/S01E01-cd2.mkv')")
        conn.commit()
        conn.close()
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
        conn = sqlite3.connect(db)
        conn.execute("INSERT INTO metadata_items (id, metadata_type, title) VALUES (8, 4, 'Other')")
        conn.execute("INSERT INTO media_items (id, metadata_item_id) VALUES (50, 8)")
        conn.execute(
            "INSERT INTO media_parts (id, media_item_id, file, extra_data) VALUES (50, 50, '/data/tv/o.mkv', ?)",
            (INTROS_V6,),
        )
        conn.commit()
        conn.close()
        report = _publisher(tmp_path, folder).capability()
        assert report.state is Capability.UNSUPPORTED_SCHEMA and "version 6" in report.message


def _insert_taggings(db, *rows):
    """Insert (metadata_item_id, tag_id, index, text, start, end, extra_data) rows; returns their ids."""
    return [
        _exec(
            db,
            "INSERT INTO taggings (metadata_item_id, tag_id, [index], text, time_offset, end_time_offset, thumb_url, "
            "created_at, extra_data) VALUES (?, ?, ?, ?, ?, ?, '', 1, ?)",
            *row,
        )
        for row in rows
    ]


def _part_markers(db, part_id, key):
    value = json.loads(_rows(db, "SELECT extra_data FROM media_parts WHERE id=?", part_id)[0][0]).get(key)
    return value if not value else json.loads(value)["MediaPartMarkersArray"]["MediaPartMarker"]


def _part_payload_for(marker):
    return json.loads(merge_part_extra_data(None, [marker], {marker.type}, DUR))[plex_db._PART_KEY[marker.type]]


def _set_part_extra(db, part_id, extra):
    _exec(db, "UPDATE media_parts SET extra_data=? WHERE id=?", extra, part_id)


def _exec(db, sql, *params):
    conn = sqlite3.connect(db)
    try:
        cur = conn.execute(sql, params)
        conn.commit()
        return cur.lastrowid
    finally:
        conn.close()


def _write_one(
    pub, markers, *, previous=(), duration_ms=DUR, path="/data/tv/S01E01.mkv", item_id="7", own_previous=None
):
    prior = None if previous is None else list(previous)
    kwargs = {} if own_previous is None else {"own_previous": list(own_previous)}
    return pub.write(item_id, list(markers), previous=prior, duration_ms=duration_ms, canonical_path=path, **kwargs)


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
        assert (pub.last_write_changed, pub.last_kept_types) == (False, frozenset())

    @pytest.mark.parametrize("end_ms", [1_500, 2_000])
    def test_credits_over_before_plex_could_show_them_are_left_out(self, tmp_path, end_ms):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder)
        over = Marker(T.CREDITS, 0, end_ms, ("user",))
        assert _write_one(_publisher(tmp_path, folder), [INTRO, over]) == [INTRO]
        assert _served(db) == [(T.INTRO, 11_000, 37_000)]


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
        conn = sqlite3.connect(db)
        conn.execute("UPDATE media_parts SET deleted_at=1700000000 WHERE id=2")
        conn.commit()
        conn.close()
        # No sibling lookup: counted as a version, never decided, it would make intro not desired.
        assert _write_one(_publisher(tmp_path, folder), [INTRO]) == [INTRO]
        assert _part_markers(db, 1, "pv:intros") == [{"startTimeOffset": 11_000, "endTimeOffset": 37_000}]
        assert _rows(db, "SELECT extra_data FROM media_parts WHERE id=2") == [(None,)]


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


class TestMultiVersionMatrix:
    A, B, C = "/data/tv/E - 1080p.mkv", "/data/tv/E - 2160p.mkv", "/data/tv/E - 720p.mkv"

    def _db(self, tmp_path, files):
        folder = tmp_path / "Plex Media Server"
        return folder, _make_db(folder, parts=tuple((f, None) for f in files))

    @pytest.mark.parametrize(
        ("d_start", "d_end", "kept"),
        [
            (2_000, 0, True),
            (0, 2_000, True),
            (0, -2_000, True),
            (-2_000, -2_000, True),
            (2_001, 0, False),
            (-2_001, 0, False),
            (0, 2_001, False),
            (0, -2_001, False),
        ],
    )
    def test_what_the_item_shows_stays_within_2s_of_the_first_versions_times(self, tmp_path, d_start, d_end, kept):
        # A (the first version) decides the intro; what this app already left on the item is B's times. Within 2 s on
        # both edges they stay (versions don't rewrite each other); past it, A's times are written.
        folder, db = self._db(tmp_path, (self.A, self.B))
        shown = Marker(T.INTRO, INTRO.start_ms + d_start, INTRO.end_ms + d_end, ("chapters",))
        pub = _publisher(tmp_path, folder, sibling_markers=lambda p: {T.INTRO: shown} if p == self.B else None)
        ours = _write_one(pub, [INTRO], previous=[shown], path=self.A)
        want = shown if kept else INTRO
        assert ours == [want]
        assert _rows(db, "SELECT time_offset, end_time_offset FROM taggings") == [(want.start_ms, want.end_ms)]
        assert _part_markers(db, 2, "pv:intros") == [{"startTimeOffset": want.start_ms, "endTimeOffset": want.end_ms}]

    def test_a_lone_holder_shows_exactly_what_it_decided(self, tmp_path):
        # The tolerance exists so versions don't rewrite each other; with no other version holding the type there is
        # nothing to keep the item's old times for (observed: one-version items kept intros ending at 113.0 s after
        # the decision moved to 110.5-112.4 s).
        folder, db = self._db(tmp_path, (self.A, self.B))
        shown = Marker(T.INTRO, INTRO.start_ms + 500, INTRO.end_ms, ("chapters",))
        pub = _publisher(tmp_path, folder, sibling_markers=lambda p: {} if p == self.B else None)
        assert _write_one(pub, [INTRO], previous=[shown], path=self.A) == [INTRO]
        assert _rows(db, "SELECT time_offset, end_time_offset FROM taggings") == [(11_000, 37_000)]

    @pytest.mark.parametrize(
        ("sibling", "written"),
        [
            ({T.INTRO: INTRO, T.CREDITS: CREDITS_FINAL}, [INTRO, CREDITS_FINAL]),  # its credits are the item's too
            ({T.INTRO: INTRO, T.RECAP: Marker(T.RECAP, 0, 9_000, ("chapters",))}, [INTRO]),  # Plex can't show recaps
        ],
        ids=["extra-supported-type", "extra-unsupported-type"],
    )
    def test_each_type_is_judged_on_its_own(self, tmp_path, sibling, written):
        folder, db = self._db(tmp_path, (self.A, self.B))
        pub = _publisher(tmp_path, folder, sibling_markers=lambda p: sibling if p == self.B else None)
        assert _write_one(pub, [INTRO], path=self.A) == written
        assert _rows(db, "SELECT text FROM taggings ORDER BY text") == sorted((m.type.value,) for m in written)

    def test_each_type_takes_the_first_version_holding_it(self, tmp_path):
        # Plex numbered B first. Both hold both types: B's credits (3 s later than A's) win, and the intros are equal.
        folder, db = self._db(tmp_path, (self.B, self.A))
        late_credits = Marker(T.CREDITS, CREDITS_FINAL.start_ms + 3_000, DUR, ("chapters",))
        sibling = {T.INTRO: INTRO, T.CREDITS: late_credits}
        pub = _publisher(tmp_path, folder, sibling_markers=lambda p: sibling if p == self.B else None)
        assert _write_one(pub, [INTRO, CREDITS_FINAL], path=self.A) == [INTRO, late_credits]
        assert _rows(db, "SELECT text, time_offset FROM taggings ORDER BY text") == [
            ("credits", late_credits.start_ms - 2_000),
            ("intro", 11_000),
        ]

    def test_the_lowest_media_item_id_wins_among_three_versions(self, tmp_path):
        folder, db = self._db(tmp_path, (self.C, self.A, self.B))
        c_intro = Marker(T.INTRO, 20_000, 46_000, ("chapters",))
        decided = {self.B: {T.INTRO: INTRO}, self.C: {T.INTRO: c_intro}}
        pub = _publisher(tmp_path, folder, sibling_markers=decided.get)
        assert _write_one(pub, [INTRO], path=self.A) == [c_intro]
        assert _rows(db, "SELECT time_offset, end_time_offset FROM taggings") == [(20_000, 46_000)]

    def test_a_locked_version_outranks_an_unlocked_first_version(self, tmp_path):
        # The user's own times beat a detector's wherever they sit in Plex's order: A (first) read the intro 3 s
        # from where the user locked it on B, and the item shows B's.
        folder, db = self._db(tmp_path, (self.A, self.B))
        locked_b = Marker(T.INTRO, 14_000, 40_000, ("user",), locked=True)
        pub = _publisher(tmp_path, folder, sibling_markers=lambda p: {T.INTRO: locked_b} if p == self.B else None)
        ours = _write_one(pub, [INTRO], path=self.A)
        assert [(m.start_ms, m.end_ms, m.locked) for m in ours] == [(14_000, 40_000, False)]  # A's own lock flag
        assert _rows(db, "SELECT time_offset, end_time_offset FROM taggings") == [(14_000, 40_000)]

    def test_removal_publishes_when_the_other_version_is_decided_empty(self, tmp_path):
        folder, db = self._db(tmp_path, (self.A, self.B))
        _insert_taggings(db, (7, 563, 0, "intro", 11_000, 37_000, INTRO_ROW_EXTRA))
        _set_part_extra(db, 1, _plex_json({"pv:intros": INTRO_PAYLOAD}))
        _set_part_extra(db, 2, _plex_json({"pv:intros": INTRO_PAYLOAD}))
        pub = _publisher(tmp_path, folder, sibling_markers=lambda p: {} if p == self.B else None)
        assert _write_one(pub, [], previous=[INTRO], path=self.A) == []
        assert _rows(db, "SELECT COUNT(*) FROM taggings")[0][0] == 0
        assert _part_markers(db, 1, "pv:intros") is None and _part_markers(db, 2, "pv:intros") is None

    def test_removal_never_waits_for_an_undecided_version(self, tmp_path):
        folder, db = self._db(tmp_path, (self.A, self.B))
        _insert_taggings(db, (7, 563, 0, "intro", 11_000, 37_000, INTRO_ROW_EXTRA))
        pub = _publisher(tmp_path, folder, sibling_markers=lambda p: None)
        assert _write_one(pub, [], previous=[INTRO], path=self.A) == []
        assert _rows(db, "SELECT COUNT(*) FROM taggings")[0][0] == 0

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


class TestAnUndecidedVersionNeverHoldsTheItemBack:
    """A version with no decision takes no part, wherever its file is: on disk and never checked, deleted (Plex lists
    a deleted file until its next scan), or on a disk that isn't mounted. Its own run, when it comes, publishes the
    item again under the same rule.

    Plex's parts carry Plex's own paths; only the path-mapped local paths are looked up.
    """

    @pytest.fixture
    def disks(self, tmp_path):
        for disk in ("disk1", "disk2"):
            (tmp_path / disk / "tv").mkdir(parents=True)
        (tmp_path / "disk1" / "tv" / "A.mkv").write_bytes(b"a")
        return tmp_path

    def _publisher(self, tmp_path, disks: tuple[str, ...]):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder, parts=(("/plexmedia/tv/A.mkv", None), ("/plexmedia/tv/B.mkv", None)))
        mappings = [{"plex_prefix": "/plexmedia", "local_prefix": (tmp_path / disk).as_posix()} for disk in disks]
        return db, _publisher(tmp_path, folder, mappings=mappings, sibling_markers=lambda _path: None)

    @pytest.mark.parametrize(
        ("disks_mapped", "b_on", "b_folder_removed"),
        [
            (("disk1",), None, False),  # deleted: its folder is still there
            (("disk1",), "disk1", False),  # on disk, never checked
            (("disk1",), None, True),  # its folder is missing too: an unmounted disk looks like this
            (("disk1", "disk2"), None, False),
            (("disk1", "disk2"), "disk2", False),  # moved to the other disk
        ],
        ids=["deleted", "unchecked", "folder-missing", "deleted-from-both-disks", "on-the-other-disk"],
    )
    def test_the_decision_is_written_whatever_became_of_the_other_version(
        self, tmp_path, disks, disks_mapped, b_on, b_folder_removed
    ):
        if b_on:
            (tmp_path / b_on / "tv" / "B.mkv").write_bytes(b"b")
        if b_folder_removed:
            (tmp_path / "disk1" / "tv" / "A.mkv").unlink()
            (tmp_path / "disk1" / "tv").rmdir()
        db, pub = self._publisher(tmp_path, disks_mapped)
        path = (tmp_path / "disk1" / "tv" / "A.mkv").as_posix()
        assert _write_one(pub, [INTRO], path=path) == [INTRO]
        assert _rows(db, "SELECT time_offset, end_time_offset FROM taggings") == [(11_000, 37_000)]
        assert not hasattr(pub, "last_unchecked_versions")  # nothing for the job to wait on or retry

    def test_a_decided_version_that_disagrees_takes_the_first_versions_times(self, tmp_path, disks):
        (tmp_path / "disk1" / "tv" / "B.mkv").write_bytes(b"b")
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder, parts=(("/plexmedia/tv/A.mkv", None), ("/plexmedia/tv/B.mkv", None)))
        late = {T.INTRO: Marker(T.INTRO, INTRO.start_ms + 5_000, INTRO.end_ms, ("chapters",))}
        pub = _publisher(
            tmp_path,
            folder,
            mappings=[{"plex_prefix": "/plexmedia", "local_prefix": (tmp_path / "disk1").as_posix()}],
            sibling_markers=lambda _path: late,
        )
        assert _write_one(pub, [INTRO], path=(tmp_path / "disk1" / "tv" / "A.mkv").as_posix()) == [INTRO]
        assert _rows(db, "SELECT time_offset, end_time_offset FROM taggings") == [(11_000, 37_000)]

    def test_a_windows_plex_s_paths_find_the_app_s_file(self, tmp_path, disks):
        # Plex on Windows stores D:\ paths; the app maps them onto its own (forward-slash) paths.
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder, parts=((r"D:\Media\tv\A.mkv", None), (r"D:\Media\tv\B.mkv", None)))
        local = (tmp_path / "disk1").as_posix()
        pub = _publisher(
            tmp_path,
            folder,
            mappings=[{"plex_prefix": "D:\\Media", "local_prefix": local}],
            sibling_markers=lambda _p: None,
        )
        assert _write_one(pub, [INTRO], path=f"{local}/tv/A.mkv") == [INTRO]
        assert _rows(db, "SELECT time_offset, end_time_offset FROM taggings") == [(11_000, 37_000)]


class TestCapabilityDetails:
    def _db_with_other_part(self, tmp_path, extra):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder)
        conn = sqlite3.connect(db)
        conn.execute("INSERT INTO media_items (id, metadata_item_id) VALUES (50, 8)")
        conn.execute(
            "INSERT INTO media_parts (id, media_item_id, file, extra_data) VALUES (50, 50, '/o.mkv', ?)", (extra,)
        )
        conn.commit()
        conn.close()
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
        conn = sqlite3.connect(db)
        conn.execute("ALTER TABLE media_parts RENAME COLUMN deleted_at TO removed_at")
        conn.commit()
        conn.close()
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
        pub = _publisher(tmp_path, folder, plex_pass=None)
        pub._server.get_marker_detection_prefs.side_effect = RuntimeError("down")
        report = pub.capability()
        assert report.state is Capability.READY
        assert report.details["detection"] == {"intro": None, "credits": None}
        assert report.details["plex_pass"] is None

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

    @pytest.fixture(autouse=True)
    def journal_mode(self):
        """Overrides the module fixture: each test picks its journal mode explicitly."""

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
            "from media_preview_generator.markers.publishers.plex_db import _flock_request, _flock_type\n"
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


class TestUrlFormParts:
    """Parts Plex rewrote in its URL-encoded form publish, read back and clean up like JSON ones."""

    MIGRATED_ROWS = (
        (7, 563, 0, "credits", 1_324_000, 1_417_000, CREDITS_FINAL_ROW_EXTRA),
        (7, 563, 1, "intro", 127_000, 214_000, INTRO_ROW_EXTRA),
    )

    def _migrated(self, tmp_path):
        """The refused item: our markers after Plex's CreditsFinalAttributeMigration flagged the credits final."""
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder, parts=(("/data/tv/S01E01.mkv", URL_FORM_PART),))
        _insert_taggings(db, *self.MIGRATED_ROWS)
        return folder, db

    def test_use_ours_writes_our_flag_back_in_url_form(self, tmp_path, sql_log):
        folder, db = self._migrated(tmp_path)
        intro_id = _rows(db, "SELECT id FROM taggings WHERE text='intro'")[0][0]
        pub = _publisher(tmp_path, folder)
        ours = _write_one(pub, [URL_INTRO, URL_CREDITS], previous=[URL_INTRO, URL_CREDITS], duration_ms=URL_DUR)
        assert ours == [URL_INTRO, URL_CREDITS] and pub.last_write_changed is True
        assert _rows(db, "SELECT extra_data FROM media_parts") == [(URL_FORM_PART_NOT_FINAL,)]
        assert _rows(db, "SELECT text, time_offset, end_time_offset, extra_data FROM taggings ORDER BY [index]") == [
            ("credits", 1_324_000, 1_417_000, CREDITS_ROW_EXTRA),
            ("intro", 127_000, 214_000, INTRO_ROW_EXTRA),
        ]
        assert _rows(db, "SELECT id FROM taggings WHERE text='intro'") == [(intro_id,)]  # served our times already
        assert f"UPDATE media_parts SET extra_data='{URL_FORM_PART_NOT_FINAL}' WHERE id=1" in _writes(sql_log)

    def test_a_second_run_writes_nothing_and_reads_back_as_ours(self, tmp_path, sql_log):
        folder, db = self._migrated(tmp_path)
        pub = _publisher(tmp_path, folder)
        item_row = _write_one(pub, [URL_INTRO, URL_CREDITS], previous=[URL_INTRO, URL_CREDITS], duration_ms=URL_DUR)
        sql_log.clear()
        assert _write_one(pub, [URL_INTRO, URL_CREDITS], previous=item_row, duration_ms=URL_DUR) == item_row
        assert _writes(sql_log) == [] and pub.last_write_changed is False
        assert pub.shows("7", item_row) is Shown.OURS

    def test_keep_plex_s_keeps_the_credits_plex_flagged_final(self, tmp_path, sql_log):
        # Plex's migration made our credits serve a 2 s later end: not provably ours any more, so Plex's under Keep
        # Plex's, and the URL-encoded part is left exactly as Plex wrote it.
        folder, db = self._migrated(tmp_path)
        before = _rows(db, "SELECT * FROM taggings"), _rows(db, "SELECT extra_data FROM media_parts")
        pub = _publisher(tmp_path, folder, redetect="keep_plex")
        ours = _write_one(pub, [URL_INTRO, URL_CREDITS], previous=[URL_INTRO, URL_CREDITS], duration_ms=URL_DUR)
        assert ours == [URL_INTRO] and pub.last_kept_types == frozenset({T.CREDITS})
        assert (_rows(db, "SELECT * FROM taggings"), _rows(db, "SELECT extra_data FROM media_parts")) == before
        assert _rows(db, "SELECT extra_data FROM media_parts") == [(URL_FORM_PART,)]
        assert _writes(sql_log) == []

    def test_plex_s_final_rows_read_back_as_replaced_until_written_again(self, tmp_path):
        # The migration's final flag moves the served credits end 2 s later than what we left there.
        folder, _db = self._migrated(tmp_path)
        assert _publisher(tmp_path, folder).shows("7", [URL_INTRO, URL_CREDITS]) is Shown.REPLACED

    def test_removing_ours_keeps_the_url_form_and_every_other_key(self, tmp_path):
        folder, db = self._migrated(tmp_path)
        pub = _publisher(tmp_path, folder)
        item_row = _write_one(pub, [URL_INTRO, URL_CREDITS], previous=[URL_INTRO, URL_CREDITS], duration_ms=URL_DUR)
        assert _write_one(pub, [], previous=item_row, duration_ms=URL_DUR) == []
        assert _rows(db, "SELECT COUNT(*) FROM taggings")[0][0] == 0
        # What is left: the part as Plex wrote it, up to the pv:credits key.
        expected = URL_FORM_PART[: URL_FORM_PART.index("&pv%3Acredits=")]
        assert expected.startswith("ma%3Acontainer=mkv&ma%3AvideoProfile=high&pv%3Achapters=")
        assert _rows(db, "SELECT extra_data FROM media_parts") == [(expected,)]

    def test_each_version_keeps_its_own_form(self, tmp_path):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(
            folder,
            parts=(("/data/a.mkv", "ma%3Acontainer=mkv"), ("/data/b.mkv", _plex_json({"ma:container": "mp4"}))),
        )
        pub = _publisher(
            tmp_path, folder, sibling_markers=lambda path: {T.INTRO: INTRO} if path == "/data/b.mkv" else None
        )
        assert _write_one(pub, [INTRO], path="/data/a.mkv") == [INTRO]
        assert _rows(db, "SELECT extra_data FROM media_parts ORDER BY id") == [
            (f"ma%3Acontainer=mkv&pv%3Aintros={INTRO_PAYLOAD_URL}",),
            (encode_extra_data({"ma:container": "mp4", "pv:intros": INTRO_PAYLOAD}),),
        ]

    @pytest.mark.parametrize(
        ("extra", "state"),
        [
            (URL_FORM_PART, Capability.READY),
            (f"pv%3Aintros={urllib.parse.quote(INTROS_V6_VALUE, safe='')}", Capability.UNSUPPORTED_SCHEMA),
        ],
        ids=["tested-versions", "intro-v6"],
    )
    def test_the_library_sample_reads_url_form_parts_too(self, tmp_path, extra, state):
        folder = tmp_path / "Plex Media Server"
        _make_db(folder, parts=(("/data/tv/S01E01.mkv", None), ("/data/tv/o.mkv", extra)))
        report = _publisher(tmp_path, folder).capability()
        assert report.state is state
        assert state is Capability.READY or "version 6" in report.message


class TestKeepPlexs:
    """``on_plex_redetect`` per type: a type Plex re-detected over ours stays Plex's while the server keeps them."""

    NATIVE_INTRO = (T.INTRO, 990, 29_306)

    @staticmethod
    def _plex_redetects_the_intro(db) -> None:
        conn = sqlite3.connect(db)
        try:
            conn.execute("DELETE FROM taggings WHERE text='intro'")
            conn.commit()
        finally:
            conn.close()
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
            assert (ours, pub.last_kept_types, pub.last_write_changed) == ([CREDITS_FINAL], {T.INTRO}, False)
            assert _served(db) == [self.NATIVE_INTRO, (T.CREDITS, 1_299_000, DUR)]
            assert not [sql for sql in sql_log if sql.startswith("BEGIN")]  # not even the write lock
            assert json.loads(_rows(db, "SELECT extra_data FROM media_parts")[0][0])["pv:intros"] == NATIVE_INTROS
        else:
            assert (ours, pub.last_kept_types, pub.last_write_changed) == ([INTRO, CREDITS_FINAL], frozenset(), True)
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
        assert pub.last_kept_types == ({T.INTRO} if kept else frozenset())
        assert _served(db)[0] == (self.NATIVE_INTRO if kept else (T.INTRO, 11_000, 37_000))

    def test_kept_ends_once_plex_has_no_rows_of_the_type(self, tmp_path):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder)
        pub = _publisher(tmp_path, folder, redetect="keep_plex")
        ours = pub.write(
            "7", [INTRO], previous=[], duration_ms=DUR, canonical_path="/data/tv/S01E01.mkv", kept_types={T.INTRO}
        )
        assert (ours, pub.last_kept_types) == ([INTRO], frozenset())
        assert _served(db) == [(T.INTRO, 11_000, 37_000)]

    @pytest.mark.parametrize(
        ("redetect", "native", "own_previous", "ours", "kept", "served_intro"),
        [
            # Nothing of ours recorded: Plex's intro is kept (it may be Plex's own, or ours before markers.db was reset).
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
        assert (_write_one(pub, [INTRO], own_previous=own_previous), pub.last_kept_types) == (ours, kept)
        assert _served(db) == [(T.INTRO, *served_intro)]

    def test_plexs_rows_of_a_type_we_dont_show_are_left_alone_and_not_recorded_as_kept(self, tmp_path):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder)
        _insert_taggings(db, (7, 563, 0, "credits", 1_182_721, 1_212_721, CREDITS_ROW_EXTRA))
        pub = _publisher(tmp_path, folder, redetect="keep_plex")
        assert (_write_one(pub, [INTRO]), pub.last_kept_types) == ([INTRO], frozenset())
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
            return (ours, pub.last_write_changed, sorted(taggings), parts), pub.last_kept_types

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
        assert (_write_one(pub, [newer], previous=[INTRO]), pub.last_kept_types) == ([newer], frozenset())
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
        assert (ours, pub.last_kept_types, pub.last_write_changed) == ([], kept, False)

    # Plex's credits start and end after the 2498304 ms file does, so they can never fire.
    # Ours, from the credit text, start at 2464 s.
    BONES_DUR = 2_498_304
    BONES_LIMITS = FileLimits(BONES_DUR)
    OUR_BONES_CREDITS = Marker(T.CREDITS, 2_464_000, BONES_DUR, ("credits_text",))
    # Stored 2 s before where Plex serves them (Plex serves credits 2578083–2615648 ms).
    BONES_PLEX_CREDITS = (7, 563, 0, "credits", 2_576_083, 2_615_648, CREDITS_FINAL_ROW_EXTRA)
    SANE_PLEX_CREDITS = (7, 563, 0, "credits", 2_466_000, BONES_DUR, CREDITS_FINAL_ROW_EXTRA)

    @staticmethod
    def _tagging(row: tuple) -> plex_db._TaggingRow:
        _item, _tag, index, text, start, end, extra = row
        return plex_db._TaggingRow(1, index, text, start, end, None, extra)

    @pytest.mark.parametrize("kept_before", [frozenset(), frozenset({T.CREDITS})], ids=["first-write", "kept-before"])
    def test_plexs_marker_that_cant_be_right_is_not_kept(self, kept_before):
        rows = [self._tagging(self.BONES_PLEX_CREDITS)]
        wanted = [self.OUR_BONES_CREDITS]

        kept = plex_db._kept_types(rows, wanted, [], [], kept_before, True, limits=self.BONES_LIMITS)

        assert kept == frozenset()

    def test_plexs_marker_that_can_be_right_is_still_kept(self):
        rows = [self._tagging(self.SANE_PLEX_CREDITS)]

        kept = plex_db._kept_types(rows, [self.OUR_BONES_CREDITS], [], [], frozenset(), True, limits=self.BONES_LIMITS)

        assert kept == frozenset({T.CREDITS})

    def test_plexs_movie_credits_twenty_minutes_before_the_end_are_kept(self):
        # Only an impossible marker is refused: our 900 s movie cap is a rule for our own answers.
        movie_dur = 7_200_000
        row = self._tagging((7, 563, 0, "credits", movie_dur - 1_202_000, movie_dur, CREDITS_FINAL_ROW_EXTRA))
        ours = Marker(T.CREDITS, movie_dur - 600_000, movie_dur, ("credits_text",))

        kept = plex_db._kept_types([row], [ours], [], [], frozenset(), True, limits=FileLimits(movie_dur))

        assert kept == frozenset({T.CREDITS})

    def test_one_sane_row_keeps_the_type_beside_an_impossible_one(self):
        rows = [self._tagging(self.SANE_PLEX_CREDITS), self._tagging(self.BONES_PLEX_CREDITS)]

        kept = plex_db._kept_types(rows, [self.OUR_BONES_CREDITS], [], [], frozenset(), True, limits=self.BONES_LIMITS)

        assert kept == frozenset({T.CREDITS})

    def test_without_the_files_limits_plexs_marker_is_kept_as_before(self):
        # An app older than its agent sends no limits: nothing to check against.
        rows = [self._tagging(self.BONES_PLEX_CREDITS)]
        assert plex_db._kept_types(rows, [self.OUR_BONES_CREDITS], [], [], frozenset(), True) == {T.CREDITS}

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

        assert (written, pub.last_kept_types) == (ours, kept)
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

        assert (written, pub.last_kept_types, pub.last_replaced_own_types) == ([locked], frozenset(), frozenset())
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
    """Plex's markers belong to the metadata item, so they outlive a file replacement (markers detected against the old Blu-ray files stay after Sonarr replaces them). A type's
    rows are stale when BOTH hold: no live part carries Plex's own detection record of them (``pv:intros`` /
    ``pv:credits`` holding those times), and every row was created before every live part was last updated (the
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
        return plex_db.LocalPlexDb(lambda: str(db)).read_item(7, deadline=time.monotonic() + 5).stale_types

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

    @pytest.mark.parametrize(
        ("stale", "unanswerable"),
        [(frozenset({T.INTRO}), False), (None, True)],
        ids=["read-answers", "agent-older-than-the-answer"],
    )
    def test_the_publisher_says_when_its_setup_can_never_tell(self, tmp_path, monkeypatch, stale, unanswerable):
        # An agent older than ``stale_types`` reads the item without it: the pipeline stops asking it for the job.
        folder, _db = self._item(tmp_path, self.BONES_INTRO)
        pub = _publisher(tmp_path, folder, redetect="keep_plex")
        monkeypatch.setattr(pub._db, "read_item", lambda key, *, deadline: plex_db.ItemRead(True, [], stale))
        assert pub.types_not_made_for_file("7") == stale
        assert pub.stale_types_unanswerable is unanswerable

    def test_a_busy_database_isnt_a_setup_that_can_never_tell(self, tmp_path, monkeypatch):
        monkeypatch.setattr(plex_db, "STALE_READ_WAIT_S", 0.3)
        folder, db = self._item(tmp_path, self.BONES_INTRO)
        pub = _publisher(tmp_path, folder, redetect="keep_plex")
        lock = plex_db._db_lock(str(db))
        lock.acquire()
        try:
            assert pub.types_not_made_for_file("7") is None
        finally:
            lock.release()
        assert pub.stale_types_unanswerable is False

    def test_the_publishers_read_gives_up_quickly_on_a_busy_database(self, tmp_path, monkeypatch):
        # Asked before detection, for every Plex-kept file: a busy database means "can't tell", never a 120 s wait.
        monkeypatch.setattr(plex_db, "STALE_READ_WAIT_S", 0.5)
        folder, db = self._item(tmp_path, self.BONES_INTRO)
        pub = _publisher(tmp_path, folder, redetect="keep_plex")
        lock = plex_db._db_lock(str(db))
        lock.acquire()  # another task of ours holds the database
        start = time.monotonic()
        try:
            answer = pub.types_not_made_for_file("7")
        finally:
            lock.release()
        assert answer is None
        assert time.monotonic() - start < 0.5 + plex_db.WAIT_SLICE_S + 0.5

    def test_a_shorter_db_timeout_bounds_the_read(self, tmp_path, monkeypatch):
        # The Inspector builds its publisher with a shorter db_timeout_s: a page load waits that long, not the job's.
        monkeypatch.setattr(plex_db, "STALE_READ_WAIT_S", 30.0)
        folder, db = self._item(tmp_path, self.BONES_INTRO)
        pub = _publisher(tmp_path, folder, redetect="keep_plex")
        pub._db_timeout_s = 0.3
        lock = plex_db._db_lock(str(db))
        lock.acquire()
        start = time.monotonic()
        try:
            answer = pub.types_not_made_for_file("7")
        finally:
            lock.release()
        assert answer is None
        assert time.monotonic() - start < 0.3 + plex_db.WAIT_SLICE_S + 0.5

    def test_the_publishers_read_stops_when_the_job_is_cancelled(self, tmp_path, monkeypatch):
        monkeypatch.setattr(plex_db, "STALE_READ_WAIT_S", 30.0)
        folder, db = self._item(tmp_path, self.BONES_INTRO)
        pub = _publisher(tmp_path, folder, redetect="keep_plex")
        cancelled, answers = threading.Event(), []

        def ask():
            with cancellable_waits(cancelled.is_set):
                answers.append(pub.types_not_made_for_file("7"))

        lock = plex_db._db_lock(str(db))
        lock.acquire()
        try:
            reader = threading.Thread(target=ask)
            reader.start()
            time.sleep(0.3)
            start = time.monotonic()
            cancelled.set()
            reader.join(10)
            assert time.monotonic() - start < plex_db.WAIT_SLICE_S + 0.5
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
        row = plex_db._TaggingRow(1, 0, "intro", 322_622, 354_901, None, INTRO_ROW_EXTRA, self.MARKERS_AT)

        answer = plex_db._kept_types(
            [row], wanted, [], [], kept_before, True, limits=FileLimits(self.BONES_DUR), stale=frozenset({T.INTRO})
        )

        assert answer == kept

    def test_kept_types_keep_a_fresh_type(self):
        row = plex_db._TaggingRow(1, 0, "intro", 322_622, 354_901, None, INTRO_ROW_EXTRA, self.MARKERS_AT)
        kept = plex_db._kept_types(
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
        assert (written, pub.last_kept_types) == ([self.OUR_INTRO], frozenset())
        assert pub.last_replaced_stale_types == frozenset({T.INTRO})
        assert _served(db) == [(T.INTRO, 60_000, 95_000)]

    def test_nothing_stale_replaced_says_nothing(self, tmp_path):
        folder, _db = self._item(tmp_path, self.BONES_INTRO, record=self.INTRO_RECORD)
        pub, _written = self._write(tmp_path, folder, [self.OUR_INTRO])
        assert pub.last_replaced_stale_types == frozenset()

    def test_stale_plex_intro_stays_without_an_answer_of_ours(self, tmp_path):
        folder, db = self._item(tmp_path, self.BONES_INTRO)
        pub, written = self._write(tmp_path, folder, [], kept_types=frozenset({T.INTRO}))
        assert (written, pub.last_kept_types) == ([], frozenset({T.INTRO}))
        assert _served(db) == [(T.INTRO, 322_622, 354_901)]

    def test_fresh_plex_intro_with_its_record_is_kept(self, tmp_path):
        folder, db = self._item(tmp_path, self.BONES_INTRO, record=self.INTRO_RECORD)
        pub, written = self._write(tmp_path, folder, [self.OUR_INTRO])
        assert (written, pub.last_kept_types) == ([], frozenset({T.INTRO}))
        assert _served(db) == [(T.INTRO, 322_622, 354_901)]

    def test_stale_and_impossible_credits_are_never_kept(self, tmp_path):
        folder, db = self._item(tmp_path, self.BONES_CREDITS)
        ours = Marker(T.CREDITS, 2_464_000, self.BONES_DUR, ("credits_text",))
        pub, written = self._write(tmp_path, folder, [ours], kept_types=frozenset({T.CREDITS}))
        assert (written, pub.last_kept_types) == ([ours], frozenset())

    def test_a_write_from_an_app_that_sends_no_file_times_still_writes(self, tmp_path):
        # An older app's request carries parts without ``updated_at``: that is not "Plex changed the item's files".
        folder, db = self._item(tmp_path, self.BONES_INTRO)
        request_parts = [
            p._replace(updated_at=None)
            for p in plex_db.LocalPlexDb(lambda: str(db)).read_item(7, deadline=time.monotonic() + 5).parts
        ]
        result = plex_db.LocalPlexDb(lambda: str(db)).write_item(
            plex_db.WriteRequest(7, request_parts, [self.OUR_INTRO], [], self.BONES_DUR, [], (1,), frozenset(), True),
            deadline=time.monotonic() + 5,
        )
        assert result.ours == [self.OUR_INTRO]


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
    """The item's versions a write records (``last_item_files``) and the read-back compares with Plex's parts now."""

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
        assert pub.last_item_files == (self.A, self.B)  # sorted, as markers.db stores them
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
        assert pub.last_item_files == (self.A,)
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
        assert pub.last_item_files is None
        _write_one(pub, [INTRO], path=self.A)
        with pytest.raises(ItemNotFoundError):
            _write_one(pub, [INTRO], path=self.A, item_id="8")
        assert pub.last_item_files is None


class TestSqliteErrors:
    def test_plex_holding_the_write_lock_past_the_timeout_is_unreachable(self, tmp_path, monkeypatch):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder)
        monkeypatch.setattr(plex_db, "BUSY_TIMEOUT_S", 0.2)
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
        from media_preview_generator.markers.publishers.plex_db import unwritable_message

        details = {"unwritable": ["/plex/db"], "writer_uid": "1000", "db_owner_uid": owner}
        message = unwritable_message(details)
        assert message == says
        assert never_says not in message

    @pytest.mark.skipif(sys.platform != "win32" and os.geteuid() == 0, reason="root bypasses file permissions")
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
        err = plex_db.publish_error_from_sqlite(exc)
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
        assert str(plex_db.publish_error_from_sqlite(exc)) == (
            "Database damaged: Plex's database needs repairing before this app can use it "
            "(database disk image is malformed)"
        )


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


class TestLockTimeouts:
    def _paused_writer(self, tmp_path, monkeypatch):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder)
        pub = _publisher(tmp_path, folder)
        inside, release = threading.Event(), threading.Event()
        real_begin = plex_db.LocalPlexDb._begin_write

        # Only the write connection is exclusive; the read before it is shared and wouldn't keep a second writer out.
        def paused_begin(conn, deadline):
            real_begin(conn, deadline)
            inside.set()
            release.wait(10)

        monkeypatch.setattr(plex_db.LocalPlexDb, "_begin_write", staticmethod(paused_begin))
        writer = threading.Thread(target=_write_one, args=(pub, [INTRO]))
        writer.start()
        assert inside.wait(5)
        return db, pub, writer, release

    def test_calls_waiting_on_the_database_lock_give_up_after_the_timeout(self, tmp_path, monkeypatch):
        monkeypatch.setattr(plex_db, "BUSY_TIMEOUT_S", 0.5)
        db, pub, writer, release = self._paused_writer(tmp_path, monkeypatch)
        try:
            start = time.monotonic()
            with pytest.raises(DatabaseBusyError) as ei:
                _write_one(pub, [INTRO])
            assert ei.value.state is Capability.UNREACHABLE
            # The task holding the lock isn't waiting for Plex: it is ours that is still busy.
            assert str(ei.value) == "Another task is still using this Plex database; trying again on the next job"
            assert time.monotonic() - start < 0.5 + 1.0
            start = time.monotonic()
            assert pub.capability().state is Capability.UNREACHABLE
            assert time.monotonic() - start < 0.5 + 1.0
        finally:
            release.set()
            writer.join(10)
        assert _rows(db, "SELECT text FROM taggings") == [("intro",)]

    def test_no_convoy_behind_plex_s_write_lock(self, tmp_path, monkeypatch):
        # Every call waits at most BUSY_TIMEOUT_S in total, however many threads queue on the same database.
        monkeypatch.setattr(plex_db, "BUSY_TIMEOUT_S", 0.5)
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder)
        pub = _publisher(tmp_path, folder)
        results = []

        def timed(name, call):
            start = time.monotonic()
            try:
                outcome = call()
            except PublishError as exc:
                outcome = exc.state
            results.append((name, time.monotonic() - start, outcome))

        locker = sqlite3.connect(db, isolation_level=None, check_same_thread=False)
        locker.execute("BEGIN IMMEDIATE")  # Plex writing
        try:
            threads = [
                threading.Thread(target=timed, args=(f"w{n}", lambda: _write_one(pub, [INTRO]))) for n in range(4)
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
        assert all(elapsed < 0.5 + 0.5 for _name, elapsed, _outcome in results), results
        assert {outcome for name, _e, outcome in results if name.startswith("w")} == {Capability.UNREACHABLE}

    def test_one_deadline_covers_both_the_lock_wait_and_plex_s_write_lock(self, tmp_path, monkeypatch):
        # A write that gets this process's lock late must not then wait a full BUSY_TIMEOUT_S on Plex.
        monkeypatch.setattr(plex_db, "BUSY_TIMEOUT_S", 0.8)
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder)
        pub = _publisher(tmp_path, folder)
        locker = sqlite3.connect(db, isolation_level=None, check_same_thread=False)
        locker.execute("BEGIN IMMEDIATE")  # Plex writing for longer than we wait
        lock = plex_db._db_lock(str(db))
        lock.acquire()
        threading.Timer(0.6, lock.release).start()  # another task of ours finishing
        start = time.monotonic()
        try:
            with pytest.raises(PublishError) as ei:
                _write_one(pub, [INTRO])
        finally:
            locker.execute("ROLLBACK")
            locker.close()
        assert ei.value.state is Capability.UNREACHABLE
        assert time.monotonic() - start < 0.8 + 0.3  # two full waits would take 0.6 + 0.8

    @staticmethod
    def _four_items(folder):
        """Four episodes, each its own Plex item (7-10), as the four files production saw fail."""
        db = _make_db(folder, parts=(("/data/tv/S01E01.mkv", None),))
        conn = sqlite3.connect(db)
        for n in (2, 3, 4):
            conn.execute("INSERT INTO metadata_items (id, metadata_type, title) VALUES (?, 4, 'Ep')", (6 + n,))
            conn.execute("INSERT INTO media_items (id, metadata_item_id) VALUES (?, ?)", (n, 6 + n))
            conn.execute(
                "INSERT INTO media_parts (id, media_item_id, file) VALUES (?, ?, ?)", (n, n, f"/data/tv/S01E0{n}.mkv")
            )
        conn.commit()
        conn.close()
        return db, [(str(6 + n), f"/data/tv/S01E0{n}.mkv") for n in (1, 2, 3, 4)]

    def _write_all_while_plex_holds_its_write_lock(self, tmp_path, hold_s):
        """Four files published at once while another program holds Plex's write lock for ``hold_s``."""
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
        time.sleep(hold_s)
        locker.execute("ROLLBACK")
        locker.close()
        for thread in threads:
            thread.join(30)
        return db, results

    def test_every_file_queued_behind_a_write_blocked_by_plex_names_plex_as_the_cause(self, tmp_path, monkeypatch):
        # The holder waits in BEGIN IMMEDIATE; the three behind it wait for this process's lock. None of them may
        # blame "another Intro & Credits task": that task is only waiting for Plex too.
        monkeypatch.setattr(plex_db, "BUSY_TIMEOUT_S", 0.3)
        db, results = self._write_all_while_plex_holds_its_write_lock(tmp_path, 0.8)
        assert len(results) == 4
        for result in results.values():
            assert isinstance(result, DatabaseBusyError) and result.state is Capability.UNREACHABLE, results
            assert str(result).startswith("Plex's database was busy (held by another program) for "), results
            assert str(result).endswith(" s; trying again on the next job")
        assert _rows(db, "SELECT COUNT(*) FROM taggings")[0][0] == 0

    def test_a_busy_stretch_is_counted_from_its_start_across_writes(self, tmp_path, monkeypatch):
        # The second write starts waiting right after the first gave up: Plex has been busy since the first began.
        monkeypatch.setattr(plex_db, "BUSY_TIMEOUT_S", 1.0)
        # Real time: the messages round to whole seconds, and a fast clock let a slow runner's sleep overshoot change
        # them (macOS CI read 2 s for the first write).
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder)
        pub = _publisher(tmp_path, folder)
        locker = sqlite3.connect(db, isolation_level=None, check_same_thread=False)
        locker.execute("BEGIN IMMEDIATE")
        try:
            messages = []
            for _ in range(2):
                with pytest.raises(DatabaseBusyError) as ei:
                    _write_one(pub, [INTRO])
                messages.append(str(ei.value))
        finally:
            locker.execute("ROLLBACK")
        assert messages == [
            "Plex's database was busy (held by another program) for 1 s; trying again on the next job",
            "Plex's database was busy (held by another program) for 2 s; trying again on the next job",
        ]
        _write_one(pub, [INTRO])  # Plex let go: the stretch is over
        locker.execute("BEGIN IMMEDIATE")
        try:
            with pytest.raises(DatabaseBusyError, match=r"for 1 s;"):
                _write_one(pub, [], previous=[INTRO])
        finally:
            locker.execute("ROLLBACK")
            locker.close()

    def test_version_check_runs_with_no_plex_connection_or_lock_held(self, tmp_path):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder, parts=(("/data/tv/A.mkv", None), ("/data/tv/B.mkv", None)))
        seen = []

        def sibling(path):
            seen.append((plex_db._db_lock(str(db)).locked(), set(getattr(plex_db._thread_state, "open", set()))))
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
        monkeypatch.setattr(plex_db, "_shm_dms_locked_elsewhere", lambda _db: True)

    def test_files_that_give_up_in_the_lock_probe_are_retried_as_busy(self, tmp_path, monkeypatch):
        # The first write waits in BEGIN IMMEDIATE holding this process's lock; the three that
        # arrive later give up in the lock probe (file_checks), whose report used to lose the busy type. The first
        # waits longer than the others, so they all give up in the probe, whatever the threads' timing.
        monkeypatch.setattr(plex_db, "BUSY_TIMEOUT_S", 0.3)
        folder = tmp_path / "Plex Media Server"
        db, items = TestLockTimeouts._four_items(folder)
        publishers = [_publisher(tmp_path, folder) for _ in items]
        publishers[0]._db_timeout_s = 1.0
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

        locker = sqlite3.connect(db, isolation_level=None, check_same_thread=False)
        locker.execute("BEGIN IMMEDIATE")
        try:
            first = threading.Thread(target=publish, args=(publishers[0], *items[0]))
            first.start()
            time.sleep(0.2)  # the first write now waits in BEGIN IMMEDIATE, holding this process's lock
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
        monkeypatch.setattr(plex_db, "BUSY_TIMEOUT_S", 30.0)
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

        lock = plex_db._db_lock(str(db))
        lock.acquire()  # another task of ours holds the database
        try:
            writer = threading.Thread(target=publish)
            writer.start()
            time.sleep(0.3)
            start = time.monotonic()
            cancelled.set()
            writer.join(10)
            assert time.monotonic() - start < plex_db.WAIT_SLICE_S + 0.5
        finally:
            lock.release()
        [error] = outcome
        # Not busy: a cancelled job queues no retry for it.
        assert type(error) is PublishError and str(error) == plex_db.WAIT_CANCELLED
        assert _rows(db, "SELECT COUNT(*) FROM taggings")[0][0] == 0


class TestLockSerialisation:
    """The real probe against every kind of open connection (read, capability, write)."""

    @pytest.fixture(autouse=True)
    def plex_holds_the_database(self):
        """Overrides the module fixture: the real probe runs."""

    @pytest.fixture(autouse=True)
    def journal_mode(self):
        """Overrides the module fixture: WAL only, the probe needs a -shm file."""

    @pytest.mark.parametrize("holder", ["capability", "write"])
    def test_probe_waits_for_every_open_connection(self, tmp_path, monkeypatch, holder):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder, journal_mode="wal")
        pub = _publisher(tmp_path, folder)
        inside, release, probed = threading.Event(), threading.Event(), threading.Event()
        pause_in = {"capability": "_check_library_marker_versions", "write": "_plan"}[holder]
        real_pause, real_probe = getattr(LocalPlexDb, pause_in), plex_db._shm_dms_locked_elsewhere
        paused = []

        def pausing(*args, **kwargs):
            if not paused:
                paused.append(True)
                inside.set()
                release.wait(10)
            return real_pause(*args, **kwargs)

        monkeypatch.setattr(LocalPlexDb, pause_in, staticmethod(pausing) if pause_in != "_plan" else pausing)
        monkeypatch.setattr(plex_db, "_shm_dms_locked_elsewhere", lambda path: (probed.set(), real_probe(path))[1])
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
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder, journal_mode="wal")

        def failing_fcntl(*_args):
            raise OSError("no locks here")

        with _another_process_holding(db):
            monkeypatch.setattr(plex_db.fcntl, "fcntl", failing_fcntl)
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
        lock = plex_db._db_lock(str(db))
        lock.acquire()
        try:
            start = time.monotonic()
            with pytest.raises(PublishError) as ei:
                plex_db.shm_lock_held_elsewhere(str(db), deadline=time.monotonic() + 0.2)
            assert ei.value.state is Capability.UNREACHABLE and time.monotonic() - start < 2.0
        finally:
            lock.release()

    def test_capability_reports_a_busy_database_lock_instead_of_raising(self, tmp_path, monkeypatch):
        monkeypatch.setattr(plex_db, "BUSY_TIMEOUT_S", 0.3)
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder, journal_mode="wal")
        lock = plex_db._db_lock(str(db))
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
        with pytest.raises(sqlite3.OperationalError), database._database(read_only=True, deadline=time.monotonic() + 5):
            pass
        assert plex_db.shm_lock_held_elsewhere(str(db)) is False  # runs; no holder in this test

    def test_probe_inside_our_own_open_connection_is_refused(self, tmp_path):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder, journal_mode="wal")
        with LocalPlexDb(lambda: str(db))._database(read_only=True, deadline=time.monotonic() + 5):
            with pytest.raises(RuntimeError, match="open connection"):
                plex_db.shm_lock_held_elsewhere(str(db))

    def test_one_lock_for_every_path_to_the_same_database(self, tmp_path):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder, journal_mode="wal")
        dotted = f"{folder}/../{folder.name}/Plug-in Support/Databases/{db.name}"
        (tmp_path / "symlinked").symlink_to(folder)
        via_symlink = tmp_path / "symlinked" / "Plug-in Support" / "Databases" / db.name
        hardlink = tmp_path / "second-mount.db"  # same inode, like a second bind mount of the folder
        os.link(db, hardlink)
        lock = plex_db._db_lock(str(db))
        assert all(plex_db._db_lock(str(p)) is lock for p in (dotted, via_symlink, hardlink))
        missing = tmp_path / "missing" / "x.db"
        assert plex_db._db_lock(f"{tmp_path}/missing/../missing/x.db") is plex_db._db_lock(str(missing))
        assert plex_db._db_lock(str(missing)) is not lock


class TestPlexVersionDetail:
    @pytest.mark.parametrize(("plex_pass", "version"), [(True, PLEX_VERSION), (None, None)])
    def test_capability_reports_the_plex_version(self, tmp_path, plex_pass, version):
        folder = tmp_path / "Plex Media Server"
        _make_db(folder)
        report = _publisher(tmp_path, folder, plex_pass=plex_pass).capability()
        assert report.state is Capability.READY and report.details["plex_version"] == version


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
        # t8rr2/added_version.py: A publishes alone; B is added to the item with different credits. A came first in
        # Plex's order, so its credits stay and B's part gets them too.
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

    def test_the_other_versions_disagreement_changes_nothing_then_a_type_comes_off_everywhere(self, tmp_path):
        # t8rr2/partial.py: agree on intro, B's credits move 19 s; later both intros go to review (nobody holds the
        # type) and the credits agree again.
        decided = {self.B: {T.INTRO: INTRO, T.CREDITS: CREDITS_FINAL}}
        db, pub = self._item(tmp_path, (self.A, self.B), decided)
        item_row = _write_one(pub, [INTRO, CREDITS_FINAL], path=self.A)
        assert item_row == [INTRO, CREDITS_FINAL]
        decided[self.B] = {T.INTRO: INTRO, T.CREDITS: self.EARLY_CREDITS}
        item_row = _write_one(pub, [INTRO, CREDITS_FINAL], previous=item_row, path=self.A)
        assert item_row == [INTRO, CREDITS_FINAL]  # A is first: its credits stay
        assert [r[2] for r in self._rows_and_parts(db)[0]] == ["credits", "intro"]
        decided[self.B] = {T.CREDITS: CREDITS_FINAL}  # both versions' intros in review, credits agree again
        item_row = _write_one(pub, [CREDITS_FINAL], previous=item_row, path=self.A)
        assert item_row == [CREDITS_FINAL]
        rows, parts = self._rows_and_parts(db)
        assert [(r[2], r[3]) for r in rows] == [("credits", 1_297_000)]  # our intro row is gone
        assert all("pv:intros" not in extra and extra["pv:credits"] == CREDITS_FINAL_PAYLOAD for extra in parts)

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
        monkeypatch.setattr(plex_db, "BUSY_TIMEOUT_S", 0.2)
        locker = sqlite3.connect(db, isolation_level=None)
        locker.execute("BEGIN IMMEDIATE")
        try:
            with pytest.raises(PublishError) as ei:
                _write_one(pub, [INTRO], previous=item_row, path=self.A)
        finally:
            locker.execute("ROLLBACK")
            locker.close()
        assert ei.value.state is Capability.UNREACHABLE and PlexMarkerPublisher.atomic_writes is True
        assert self._rows_and_parts(db) == before
        # The next run passes the kept item row: credits are no longer wanted and our old rows go.
        monkeypatch.setattr(plex_db, "BUSY_TIMEOUT_S", 30.0)
        assert _write_one(pub, [INTRO], previous=item_row, path=self.A) == [INTRO]
        rows, parts = self._rows_and_parts(db)
        assert [r[2] for r in rows] == ["intro"] and "pv:credits" not in parts[0]

    def test_the_returned_set_is_sorted_by_start_whatever_the_type(self, tmp_path):
        folder = tmp_path / "Plex Media Server"
        _make_db(folder)
        early_credits = Marker(T.CREDITS, 5_000, 9_000, ("user",))  # a user-locked oddity: credits before the intro
        assert _write_one(_publisher(tmp_path, folder), [INTRO, early_credits]) == [early_credits, INTRO]

    def test_only_plex_is_atomic(self):
        assert PlexMarkerPublisher.atomic_writes is True
        assert MarkerPublisher.atomic_writes is False


class TestRoundTwoLows:
    def test_pv_final_zero_is_not_final(self, tmp_path):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder)
        _insert_taggings(
            db,
            (
                7,
                563,
                0,
                "credits",
                1_297_000,
                DUR,
                '{"pv:final":"0","pv:version":"4","url":"pv%3Afinal=0&pv%3Aversion=4"}',
            ),
        )
        assert _served(db) == [(T.CREDITS, 1_299_000, DUR - 2_000)]


class TestAgreeingVersionsDoNotPingPong:
    """Versions that agree within 2 s keep what this app already left on the item (combined review, MED ping-pong)."""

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

    def test_two_locked_versions_settle_on_one_answer_instead_of_alternating(self, tmp_path, sql_log):
        # A locked type skips the "keep what the item shows" shortcut, so the user's own times always reach the
        # server -- except when every other version is locked too. Both times are then the user's own deliberate
        # choices, the item can show only one, and they are inside the window this app already calls one answer, so
        # the first one to land stays. Letting each version write its own makes the runs alternate forever, and each
        # rewrite bumps the item version, which invalidates the other version's publish basis: the loop never
        # converges. Measured before the sibling test existed: 6 COMMITs over these 6 runs.
        locked_a = Marker(T.CREDITS, 1_299_000, DUR, ("user",), locked=True)
        locked_b = Marker(T.CREDITS, 1_300_500, DUR + 800, ("user",), locked=True)  # 1.5 s later, also the user's
        decided = {self.A: {T.CREDITS: locked_a}, self.B: {T.CREDITS: locked_b}}
        db, pub = self._item(tmp_path, decided)
        item_row: list[Marker] = []
        for run in range(6):
            path, credits, duration = (self.A, locked_a, DUR) if run % 2 == 0 else (self.B, locked_b, DUR + 800)
            item_row = _write_one(pub, [credits], previous=item_row, duration_ms=duration, path=path)
            assert [(m.start_ms, m.end_ms, m.locked) for m in item_row] == [(1_299_000, DUR, True)]
        assert sql_log.count("COMMIT") == 1
        assert _rows(db, "SELECT time_offset, end_time_offset FROM taggings") == [(1_297_000, DUR)]

    def test_locking_both_versions_over_the_detectors_times_still_reaches_plex(self, tmp_path):
        # The item is showing what the *detector* decided, and the user then locks both versions within 2 s of it.
        # Keeping ``prior`` because "the versions agree" would keep the detector's times forever and no edit would
        # ever land -- the original bug, narrowed. ``prior`` has to *be* a locked version's own times, not merely
        # agree with them. (The Whole-season "Edit every row" flow is how both versions get locked in one sitting.)
        detector = Marker(T.CREDITS, 1_299_000, DUR, ("chapters",))
        locked_a = Marker(T.CREDITS, 1_299_800, DUR, ("user",), locked=True)
        locked_b = Marker(T.CREDITS, 1_300_000, DUR, ("user",), locked=True)
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder, parts=((self.A, None), (self.B, None)))
        decided = {self.A: {T.CREDITS: detector}, self.B: {T.CREDITS: detector}}
        pub = _publisher(tmp_path, folder, sibling_markers=decided.get)
        item_row = _write_one(pub, [detector], path=self.A)
        assert _rows(db, "SELECT time_offset FROM taggings") == [(1_297_000,)]

        decided.update({self.A: {T.CREDITS: locked_a}, self.B: {T.CREDITS: locked_b}})
        item_row = _write_one(pub, [locked_a], previous=item_row, path=self.A)

        assert [(m.start_ms, m.end_ms, m.locked) for m in item_row] == [(1_299_800, DUR, True)]
        assert _rows(db, "SELECT time_offset FROM taggings") == [(1_297_800,)]
        # ... and the other locked version then keeps them rather than starting an alternation.
        assert _write_one(pub, [locked_b], previous=item_row, path=self.B) == item_row
        assert pub.last_write_changed is False

    def test_re_editing_the_version_the_item_shows_lands_although_both_are_locked(self, tmp_path):
        # Two locked versions have settled on A's times. The user opens A again and nudges it 900 ms. "First to land
        # stays" must not swallow that: nothing new landed, and it is the user's own most recent edit to the very
        # version they opened. ``prior`` is A's old times, which stop being any locked version's once A moves.
        locked_a = Marker(T.CREDITS, 1_299_800, DUR, ("user",), locked=True)
        locked_b = Marker(T.CREDITS, 1_300_000, DUR, ("user",), locked=True)
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder, parts=((self.A, None), (self.B, None)))
        decided = {self.A: {T.CREDITS: locked_a}, self.B: {T.CREDITS: locked_b}}
        pub = _publisher(tmp_path, folder, sibling_markers=decided.get)
        item_row = _write_one(pub, [locked_a], path=self.A)
        item_row = _write_one(pub, [locked_b], previous=item_row, path=self.B)
        assert [(m.start_ms, m.end_ms) for m in item_row] == [(1_299_800, DUR)]

        re_nudged = Marker(T.CREDITS, 1_300_700, DUR, ("user",), locked=True)
        decided[self.A] = {T.CREDITS: re_nudged}
        item_row = _write_one(pub, [re_nudged], previous=item_row, path=self.A)

        assert [(m.start_ms, m.end_ms, m.locked) for m in item_row] == [(1_300_700, DUR, True)]
        assert pub.last_write_changed is True
        assert _rows(db, "SELECT time_offset FROM taggings") == [(1_298_700,)]
        # ... and it settles again on the new times.
        assert _write_one(pub, [locked_b], previous=item_row, path=self.B) == item_row
        assert pub.last_write_changed is False

    def test_three_versions_with_two_locked_settle_too(self, tmp_path, sql_log):
        # ``any``, not ``all``: with a third, unlocked version in the item, "every other version is locked" is false
        # for both locked ones, so both would take the exempt branch and alternate forever. Measured with ``all``:
        # 4 COMMITs over these 6 runs.
        C = "/data/tv/E - 720p.mkv"
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder, parts=((self.A, None), (self.B, None), (C, None)))
        locked_a = Marker(T.CREDITS, 1_299_000, DUR, ("user",), locked=True)
        locked_b = Marker(T.CREDITS, 1_300_500, DUR, ("user",), locked=True)
        unlocked_c = Marker(T.CREDITS, 1_299_500, DUR, ("chapters",))
        decided = {self.A: {T.CREDITS: locked_a}, self.B: {T.CREDITS: locked_b}, C: {T.CREDITS: unlocked_c}}
        pub = _publisher(tmp_path, folder, sibling_markers=decided.get)
        item_row: list[Marker] = []

        for run in range(6):
            path, credits = [(self.A, locked_a), (self.B, locked_b), (C, unlocked_c)][run % 3]
            item_row = _write_one(pub, [credits], previous=item_row, path=path)
            assert [(m.start_ms, m.end_ms) for m in item_row] == [(1_299_000, DUR)]  # the first writer's times stay

        assert sql_log.count("COMMIT") == 1
        assert _rows(db, "SELECT time_offset FROM taggings") == [(1_297_000,)]

    def test_a_locked_version_beside_an_unlocked_one_writes_the_users_times(self, tmp_path):
        # The other half of the sibling test: one version locked, the other not. Only the locked version's times are
        # the user's, so they win -- and the unlocked version's own run then keeps them, so this converges too.
        locked_a = Marker(T.CREDITS, 1_300_500, DUR, ("user",), locked=True)
        decided = {self.A: {T.CREDITS: locked_a}, self.B: {T.CREDITS: self.CREDITS_B}}
        db, pub = self._item(tmp_path, decided)

        item_row = _write_one(pub, [locked_a], previous=[self.CREDITS_A], path=self.A)
        assert [(m.start_ms, m.end_ms, m.locked) for m in item_row] == [(1_300_500, DUR, True)]

        # The unlocked version's own run keeps those times, and carries *its* lock flag, not the sibling's: a lock
        # belongs to the file the user edited. Its next write lets Plex keep its own markers of the type again, and
        # the locked version's next write undoes that -- documented in ``agreed_across_versions``.
        unlocked_run = _write_one(pub, [self.CREDITS_B], previous=item_row, duration_ms=DUR + 800, path=self.B)
        assert [(m.start_ms, m.end_ms, m.locked) for m in unlocked_run] == [(1_300_500, DUR, False)]
        assert _rows(db, "SELECT time_offset FROM taggings") == [(1_298_500,)]

    @pytest.mark.parametrize(
        ("mine", "sibling", "kept"),
        [
            (1_300_500, 1_301_500, True),  # what we left (1_299_000) is 1.5 s from the first version's decision
            (1_301_500, 1_300_500, False),  # ... or 2.5 s from it: the first version's times are written
        ],
        ids=["within-2s-of-the-first-version", "past-2s-of-the-first-version"],
    )
    def test_what_the_item_shows_gives_way_once_the_first_versions_times_moved_past_2s(
        self, tmp_path, mine, sibling, kept
    ):
        # Only the first version's times count: how far the other version sits from what the item shows is no reason
        # to rewrite it, since the item never shows that version's times while the first one holds the type.
        mine_credits = Marker(T.CREDITS, mine, DUR, ("chapters",))
        decided = {self.B: {T.CREDITS: Marker(T.CREDITS, sibling, DUR, ("chapters",))}}
        db, pub = self._item(tmp_path, decided)
        item_row = _write_one(pub, [mine_credits], previous=[self.CREDITS_A], path=self.A)
        assert item_row == [self.CREDITS_A if kept else mine_credits]
        assert _rows(db, "SELECT time_offset FROM taggings") == [((1_299_000 if kept else mine) - 2_000,)]

    def test_previous_of_another_type_or_unknown_is_never_kept(self, tmp_path):
        decided = {self.B: {T.INTRO: INTRO}}
        _db, pub = self._item(tmp_path, decided)
        assert _write_one(pub, [INTRO], previous=[CREDITS_FINAL], path=self.A) == [INTRO]
        assert _write_one(pub, [INTRO], previous=None, path=self.A) == [INTRO]


class TestOneVersionShowsWhatWasDecided:
    """The 2 s window only stops versions rewriting each other's times. Production (intros served
    ending later than decided, and credits): one-version items kept
    their earlier times too, although there was no other version to agree with. There is no churn to damp there: a
    file's decision moves only when its evidence or the rules change (a run reuses stored answers), and the pipeline
    doesn't publish a decision that didn't (``pipeline._publish_to``'s unchanged test)."""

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

    def test_an_undecided_version_takes_no_part_so_the_decision_is_written(self, tmp_path):
        # B was never decided (deleted, or never checked): A stands alone, and shows exactly what it decided.
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder, parts=((self.A, None), (self.B, None)))
        pub = _publisher(tmp_path, folder, sibling_markers={}.get)
        shown = _write_one(pub, [self.SHOWN], path=self.A)

        item_row = _write_one(pub, [self.DECIDED], previous=shown, path=self.A)

        assert item_row == [self.DECIDED]
        assert _rows(db, "SELECT time_offset, end_time_offset FROM taggings") == [(6_000, 112_075)]

    def test_with_another_version_agreeing_the_item_keeps_what_it_shows(self, tmp_path):
        # The window's purpose, unchanged: B decided alike, so A's new times within 2 s don't rewrite the item.
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder, parts=((self.A, None), (self.B, None)))
        decided = {self.B: {T.INTRO: self.SHOWN}}
        pub = _publisher(tmp_path, folder, sibling_markers=decided.get)
        shown = _write_one(pub, [self.SHOWN], path=self.A)
        assert shown == [self.SHOWN]
        decided[self.B] = {T.INTRO: self.DECIDED}

        item_row = _write_one(pub, [self.DECIDED], previous=shown, path=self.A)

        assert item_row == [self.SHOWN]
        assert _rows(db, "SELECT time_offset, end_time_offset FROM taggings") == [(6_000, 113_000)]


class TestOwnPreviousAfterTheItemChanged:
    """A file moved to another Plex item: its part's keys it left behind go (combined review, MED merge/split)."""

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


class TestServedTimesDecideWhatIsAlreadyThere:
    """No rewrite when Plex already serves the desired times; no write lock for a no-op."""

    A, B = "/data/tv/E - 1080p.mkv", "/data/tv/E - 2160p.mkv"
    CREDITS = Marker(T.CREDITS, 1_295_324, DUR - 1_000, ("chapters",))  # final for A, not final for B (1.5 s longer)

    def test_a_final_flag_flip_from_another_runtime_does_not_rewrite(self, tmp_path, sql_log):
        # rr-final/flag_pingpong.py: intros disagree (A's, the first version's, is the item's), credits agree; each
        # caller's runtime flips the credits' final flag.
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
        assert "COMMIT" in sql_log and pub.last_write_changed is True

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
        assert _writes(sql_log) == [] and pub.last_write_changed is False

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
        assert item_row == [self.CREDITS] and pub.last_write_changed is False
        assert _write_one(pub, [self.CREDITS], previous=item_row, path=self.A) == [self.CREDITS]
        assert pub.last_write_changed is False
        assert (_rows(db, "SELECT * FROM taggings"), _rows(db, "SELECT extra_data FROM media_parts")) == before
        assert _writes(sql_log) == []

    def test_a_no_op_write_never_takes_plex_s_write_lock(self, tmp_path, monkeypatch, sql_log):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder)
        pub = _publisher(tmp_path, folder)
        item_row = _write_one(pub, [INTRO, CREDITS_FINAL])
        sql_log.clear()
        monkeypatch.setattr(plex_db, "BUSY_TIMEOUT_S", 0.5)
        locker = sqlite3.connect(db, isolation_level=None)
        locker.execute("BEGIN IMMEDIATE")  # Plex writing for longer than our deadline
        try:
            start = time.monotonic()
            assert _write_one(pub, [INTRO, CREDITS_FINAL], previous=item_row) == [INTRO, CREDITS_FINAL]
            assert time.monotonic() - start < 0.5
        finally:
            locker.execute("ROLLBACK")
            locker.close()
        assert not [sql for sql in sql_log if sql.startswith("BEGIN")]

    def test_a_real_change_still_waits_for_and_takes_the_write_lock(self, tmp_path, monkeypatch, sql_log):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder)
        pub = _publisher(tmp_path, folder)
        monkeypatch.setattr(plex_db, "BUSY_TIMEOUT_S", 0.5)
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
        files, ours, kept = pub.last_item_files, [INTRO, CREDITS_FINAL], frozenset()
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
            LocalPlexDb._database,
            PlexMarkerPublisher._local_checks,
            (LocalPlexDb._check_schema),
        )

        def counting_database(self, **kwargs):
            opened.append(kwargs["read_only"])
            return real_database(self, **kwargs)

        monkeypatch.setattr(LocalPlexDb, "_database", counting_database)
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
        real_database = LocalPlexDb._database
        opened = []

        def busy_after_the_first(self, **kwargs):
            opened.append(1)
            if len(opened) == 2:
                raise PublishError("Another task is still using this Plex database",
                                   state=Capability.UNREACHABLE)  # fmt: skip
            return real_database(self, **kwargs)

        monkeypatch.setattr(LocalPlexDb, "_database", busy_after_the_first)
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
            monkeypatch.setattr(plex_db, "shm_lock_held_elsewhere", lambda _db, **_kw: False)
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
            monkeypatch.setattr(plex_db, "shm_lock_held_elsewhere", lambda _db, **_kw: False)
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
            monkeypatch.setattr(plex_db, "shm_lock_held_elsewhere", lambda _db, **_kw: False)
        elif case == "database-busy":

            def busy(self, **kwargs):
                raise PublishError("Another task is still using this Plex database",
                                   state=Capability.UNREACHABLE)  # fmt: skip

            monkeypatch.setattr(LocalPlexDb, "_database", busy)
        assert pub.item_missing(item_id) is missing

    def test_a_write_waiting_for_the_database_gets_it_between_items(self, tmp_path, monkeypatch):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder)
        reader, writer = _publisher(tmp_path, folder), _publisher(tmp_path, folder)
        real_shown = LocalPlexDb._shown_in
        reading = threading.Event()

        def slow(self, *args):
            reading.set()
            time.sleep(0.01)
            return real_shown(self, *args)

        monkeypatch.setattr(LocalPlexDb, "_shown_in", slow)
        # The write gives up if it never gets the lock. Only the write: a read-back that waited 0.5 s for a slow
        # runner's commit would give up its other items and end before the write did.
        writer._db_timeout_s = 0.5
        finished = {}

        def read_back():
            # Longer on Windows, whose runner commits the write in up to ~0.7 s.
            reader.shows_many(self._items(range(1, 301 if ON_WINDOWS else 101)))
            finished["read"] = time.monotonic()

        thread = threading.Thread(target=read_back)
        thread.start()
        assert reading.wait(5)
        _write_one(writer, [INTRO])
        finished["write"] = time.monotonic()
        thread.join(20)
        assert finished["write"] < finished["read"] - 0.3  # the write didn't wait for the whole read-back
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
            plex_db.time,
            "sleep",
            lambda s: (
                pauses.append((s, plex_db._db_lock(str(db)).locked()))
                if s == plex_db.READ_BACK_PAUSE_S
                else real_sleep(s)
            ),
        )
        pub.shows_many(self._items([7, "x", 8, 9]))
        assert pauses == [(plex_db.READ_BACK_PAUSE_S, False)] * 2  # before items 8 and 9; none before the first read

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

    def test_every_item_marker_query_searches_by_item(self, tmp_path):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder)
        conn = sqlite3.connect(db)
        conn.executemany(
            "INSERT INTO taggings (metadata_item_id, tag_id, [index], text) VALUES (?, 563, 0, 'intro')",
            [(1000 + n,) for n in range(2000)],
        )
        conn.commit()
        conn.close()
        statements: list[str] = []
        real_connect = plex_db.LocalPlexDb._connect

        def traced(self, **kwargs):
            opened = real_connect(self, **kwargs)
            opened.set_trace_callback(statements.append)
            return opened

        pub = _publisher(tmp_path, folder)
        with patch.object(plex_db.LocalPlexDb, "_connect", traced):
            _write_one(pub, [INTRO])
            _write_one(pub, [Marker(T.INTRO, 12_000, 37_000, ("chapters",))], previous=[INTRO])
            pub.shows_many([("7", [INTRO], frozenset(), None)])
            plex_db.LocalPlexDb(lambda: str(db)).read_item(7, deadline=time.monotonic() + 5)

        item_queries = [s for s in statements if "FROM taggings WHERE metadata_item_id" in s]
        assert any(s.startswith("DELETE") for s in item_queries)
        assert any(s.startswith("SELECT") for s in item_queries)
        plans = sqlite3.connect(db)
        for statement in item_queries:
            plan = " ".join(row[3] for row in plans.execute(f"EXPLAIN QUERY PLAN {statement}"))
            assert "index_taggings_on_metadata_item_id" in plan, (statement, plan)
        plans.close()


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


SHARED_FILE = "/data/tv/Show - S03E01-E02 - Two Parter.mkv"
OTHER_INTRO = Marker(T.INTRO, 50_000, 80_000, ("chapters",))
NATIVE_INTRO_ROW = (T.INTRO, 990, 29_306)


def _add_item(db, key, files, *, section=1, metadata_type=4):
    """Another item of the library: one media item and part per file (Plex's own copy of each part)."""
    _exec(
        db,
        "INSERT INTO metadata_items (id, metadata_type, title, library_section_id) VALUES (?, ?, 'Ep', ?)",
        key,
        metadata_type,
        section,
    )
    part_ids = []
    for file in files:
        media = _exec(db, "INSERT INTO media_items (metadata_item_id) VALUES (?)", key)
        part_ids.append(_exec(db, "INSERT INTO media_parts (media_item_id, file) VALUES (?, ?)", media, file))
    return part_ids


def _multi_episode_db(folder, episodes=(8,)):
    """Item 7 (part 1) and one item per further episode, each with its own copy of the one shared file's part."""
    db = _make_db(folder, parts=((SHARED_FILE, None),))
    _exec(db, "UPDATE metadata_items SET library_section_id=1 WHERE id=7")
    parts = {7: 1}
    for key in episodes:
        parts[key] = _add_item(db, key, [SHARED_FILE])[0]
    return db, parts


class _Records:
    """markers.db's item records as a job keeps them: the written item's, and each sibling's from ``last_siblings``."""

    def __init__(self) -> None:
        self.rows: dict[str, plex_db.ItemRecord] = {}

    def lookup(self, item_id: str) -> plex_db.ItemRecord | None:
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
        self.rows["7"] = plex_db.ItemRecord(list(ours), pub.last_kept_types, pub.last_item_files)
        for other, (other_ours, other_kept) in pub.last_siblings.items():
            self.rows[other] = plex_db.ItemRecord(list(other_ours), other_kept, pub.last_item_files)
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

    def test_every_episode_holding_the_file_is_written_in_the_one_transaction(self, tmp_path, sql_log):
        folder = tmp_path / "Plex Media Server"
        db, parts = _multi_episode_db(folder, episodes=(8, 9))
        records = _Records()
        pub = _recording_publisher(tmp_path, folder, records)

        ours = records.write(pub, [INTRO, CREDITS_FINAL])

        assert (ours, pub.last_write_changed) == ([INTRO, CREDITS_FINAL], True)
        assert pub.last_siblings == {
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

        assert pub.last_siblings == {"8": ([INTRO], frozenset())}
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
        assert pub.last_siblings == {}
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
        assert pub.last_write_changed is True
        assert _served(db, 8) == _served(db, 7) == [(T.INTRO, 11_000, 37_000), (T.CREDITS, 1_299_000, DUR)]
        written = _writes(sql_log)
        assert written and not [sql for sql in written if "metadata_item_id=7" in sql or "VALUES (7," in sql]
        part_updates = [sql for sql in written if sql.startswith("UPDATE media_parts")]
        assert len(part_updates) == 1 and part_updates[0].endswith(f"WHERE id={parts[8]}")
        assert records.shown(pub) is Shown.OURS

        sql_log.clear()
        records.write(pub, [INTRO, CREDITS_FINAL], previous=ours)
        assert pub.last_write_changed is False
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
        assert pub.last_kept_types == {T.INTRO}
        assert pub.last_siblings["8"][1] == frozenset()

        # Later runs change nothing, and the copy goes once the first episode's Plex intro is gone.
        records.write(pub, [CREDITS_FINAL], previous=[CREDITS_FINAL])
        assert pub.last_write_changed is False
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
        assert pub.last_write_changed is False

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
            records.rows["8"] = plex_db.ItemRecord(list(ours), pub.last_kept_types, pub.last_item_files)
            for other, (other_ours, other_kept) in pub.last_siblings.items():
                records.rows[other] = plex_db.ItemRecord(list(other_ours), other_kept, pub.last_item_files)

        for _ in range(2):
            write_second_episode()
            assert pub.last_write_changed is False
            records.write(pub, [CREDITS_FINAL], previous=[CREDITS_FINAL])
            assert pub.last_write_changed is False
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
        assert pub.shows_many([("7", ours, frozenset(), pub.last_item_files)]) == {"7": Shown.OURS}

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
        assert pub.last_siblings == {"8": ([], frozenset())}
        for key in (7, 8):
            assert _part_markers(db, parts[key], "pv:intros") is None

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
        assert (ours, pub.last_kept_types) == ([INTRO, CREDITS_FINAL], frozenset())  # the item's own answer
        assert pub.last_siblings == {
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
        assert pub.last_write_changed is False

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

        assert pub.last_write_changed is True
        assert pub.last_siblings == {"8": ([INTRO], frozenset())}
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
        assert (pub.last_kept_types, pub.last_siblings) == ({T.INTRO}, {"8": ([INTRO], frozenset())})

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

        assert (ours, pub.last_kept_types) == ([CREDITS_FINAL], {T.INTRO})
        assert pub.last_siblings == {"8": ([INTRO, CREDITS_FINAL], frozenset())}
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
        assert pub.last_write_changed is False
        assert _served(db, 8) == [NATIVE_INTRO_ROW, (T.CREDITS, 1_299_000, DUR)]


class TestPlexVersionRules:
    @pytest.mark.parametrize(
        ("version", "expected"),
        [
            ("1.43.4.10903-e5521bd8c", ("", "")),
            ("1.43.5.11029-6bf8af3f0", ("1.43.5", "1.1.2")),
            ("1.43.6.11212-fa660d0cd", ("1.43.6", "1.2.1")),
            # Node 1.2.1 still accepts only Plex 1.43.4 to 1.43.6; 1.2.2 accepts any newer Plex.
            ("1.43.7.1", ("1.43.7", "1.2.2")),
            ("1.44.0.1", ("1.44.0", "1.2.2")),
            ("2.0.0.1-abc", ("2.0.0", "1.2.2")),
            ("1.43.6", ("", "")),
            ("", ("", "")),
            (None, ("", "")),
            ("garbage", ("", "")),
        ],
    )
    def test_node_needed_for_each_plex(self, version, expected):
        from media_preview_generator.markers.publishers.plex_db import node_needed_for_pms

        assert node_needed_for_pms(version) == expected

    @pytest.mark.parametrize(
        ("version", "expected"),
        [
            ("1.43.3.1", "Loudness analysis needs Plex 1.43.4 or newer. Update Plex."),
            ("", "Loudness analysis couldn't read Plex's version. Check the Plex connection, then try again."),
            (None, "Loudness analysis couldn't read Plex's version. Check the Plex connection, then try again."),
        ],
    )
    def test_version_refusal_names_what_to_do(self, version, expected):
        from media_preview_generator.markers.publishers.plex_db import pms_version_refusal

        assert pms_version_refusal("Loudness analysis", version) == expected


def test_versions_agree_on_two_credits_spans():
    from media_preview_generator.markers.publishers.base import agreed_across_versions

    spans = (Marker(T.CREDITS, 100_000, 160_000, ("a",)), Marker(T.CREDITS, 200_000, 300_000, ("a",)))
    nudged = tuple(Marker(T.CREDITS, m.start_ms + 400, m.end_ms + 400, ("a",)) for m in spans)
    shown = agreed_across_versions(nudged, (2, 2), [((1, 1), {T.CREDITS: spans})], spans, (T.CREDITS,))
    assert shown == list(spans)  # the item keeps both spans it already shows: the versions agree within tolerance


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

    def test_a_type_the_user_locked_is_left_alone_by_the_removal(self, tmp_path):
        db, pub = self._db_with_ours_and_plexs_intro(tmp_path)
        _insert_taggings(db, (7, 563, 2, "credits", 1_000_000, 1_100_000, CREDITS_FINAL_ROW_EXTRA))
        before = _rows(db, "SELECT * FROM taggings")
        locked = dataclasses.replace(CREDITS_FINAL, locked=True)

        assert pub.remove_server_markers("7", {T.CREDITS}, previous=[locked]) == set()
        assert _rows(db, "SELECT * FROM taggings") == before

    def test_the_rows_left_are_numbered_again(self, tmp_path):
        db, pub = self._db_with_ours_and_plexs_intro(tmp_path)
        _insert_taggings(db, (7, 563, 2, "intro", 40_000, 50_000, INTRO_ROW_EXTRA))
        _exec(db, "UPDATE taggings SET [index]=5 WHERE text='credits'")

        pub.remove_server_markers("7", {T.INTRO}, previous=[CREDITS_FINAL])

        assert _rows(db, "SELECT [index], text FROM taggings") == [(0, "credits")]

    def test_only_the_asked_types_go(self, tmp_path):
        db, pub = self._db_with_ours_and_plexs_intro(tmp_path)

        removed = pub.remove_server_markers("7", {T.CREDITS}, previous=[CREDITS_FINAL])

        assert removed == frozenset()
        assert _served(db) == [self.PLEX_INTRO, (T.CREDITS, 1_299_000, DUR)]

    def test_nothing_of_plex_s_means_no_write(self, tmp_path, sql_log):
        db, pub = self._db_with_ours_and_plexs_intro(tmp_path)
        sql_log.clear()

        removed = pub.remove_server_markers("7", {T.CREDITS}, previous=[CREDITS_FINAL])

        assert removed == frozenset()
        assert not [sql for sql in sql_log if sql.startswith("BEGIN")]
        assert not _writes(sql_log)

    def test_a_locked_type_of_ours_is_never_touched(self, tmp_path):
        db, pub = self._db_with_ours_and_plexs_intro(tmp_path)
        locked = Marker(T.INTRO, 11_000, 37_000, ("user",), True)

        removed = pub.remove_server_markers("7", {T.INTRO}, previous=[locked])

        assert removed == frozenset()
        assert _served(db) == [self.PLEX_INTRO, (T.CREDITS, 1_299_000, DUR)]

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

        with pytest.raises(PublishError, match="no record of what it sent Plex") as ei:
            pub.remove_server_markers("7", {T.INTRO}, previous=None)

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
                plex_db.RemoveOwnRequest(7, item.parts, frozenset({T.INTRO}), None), deadline=time.monotonic() + 5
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
        plan = plex_db._Plan([], [], [], [], [], frozenset(), frozenset(), deleted_ids=(mine, other_item, other_tag))
        with sqlite3.connect(db, isolation_level=None) as conn:
            conn.execute("BEGIN")
            plex_db.LocalPlexDb._apply_plan(conn, 7, 563, plan, 0)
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

    def test_files_changed_under_the_lock_remove_nothing(self, tmp_path):
        db, pub = self._db_with_ours_and_plexs_intro(tmp_path)
        item = pub._db.read_item(7, deadline=time.monotonic() + 5)
        _exec(db, "UPDATE media_parts SET file='/data/tv/other.mkv'")

        with pytest.raises(PublishError):
            pub._db.remove_own_rows(
                plex_db.RemoveOwnRequest(7, item.parts, frozenset({T.INTRO}), []), deadline=time.monotonic() + 5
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
        conn = sqlite3.connect(db)
        conn.execute("UPDATE media_items SET duration=?", (plex_ms,))
        conn.execute("UPDATE media_parts SET size=?", (plex_size,))
        conn.commit()
        conn.close()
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
        conn = sqlite3.connect(db)
        conn.execute("UPDATE media_items SET duration=?", (self.PLEX_MS,))
        conn.execute("UPDATE media_parts SET size=?", (self.FILE_SIZE,))
        conn.commit()
        conn.close()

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
        conn = sqlite3.connect(db)
        conn.execute("UPDATE media_items SET duration=? WHERE id=1", (published_ms,))
        conn.execute("UPDATE media_items SET duration=? WHERE id=2", (other_ms,))
        conn.execute("UPDATE media_parts SET size=?", (self.FILE_SIZE,))
        conn.commit()
        conn.close()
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
        # The cut-short file was replaced by the full copy and Plex hasn't looked at it again: its length is the old one.
        late = Marker(T.CREDITS, 3_000_000, self.FILE_MS, ("credits_text",))

        _db, ours = self._write(tmp_path, [late], plex_size=plex_size)

        assert ours == [late]

    def test_nothing_is_clamped_without_the_files_size(self, tmp_path):
        late = Marker(T.CREDITS, 3_000_000, self.FILE_MS, ("credits_text",))
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder)
        conn = sqlite3.connect(db)
        conn.execute("UPDATE media_items SET duration=?", (self.PLEX_MS,))
        conn.execute("UPDATE media_parts SET size=?", (self.FILE_SIZE,))
        conn.commit()
        conn.close()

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
        fresh = [plex_db.Part(1, 1, "/a.mkv", None, None, 5, 1_129_000, 123)]
        old = [plex_db.Part(1, 1, "/a.mkv", None, None, None, None, None)]

        assert plex_db._same_files(old, fresh)
        assert plex_db._same_files(fresh, old)

    def test_a_write_from_an_older_app_goes_through(self, tmp_path):
        folder = tmp_path / "Plex Media Server"
        db = _make_db(folder)
        conn = sqlite3.connect(db)
        conn.execute("UPDATE media_items SET duration=?", (TestCutShortServerLength.FILE_MS,))
        conn.execute("UPDATE media_parts SET size=?", (TestCutShortServerLength.FILE_SIZE,))
        conn.commit()
        conn.close()
        pub = _publisher(tmp_path, folder)
        item = pub._db.read_item(7, deadline=time.monotonic() + 5)
        old_parts = [p._replace(duration_ms=None, size=None, updated_at=None) for p in item.parts]
        request = plex_db.WriteRequest(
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

        pub._db.write_item(request, deadline=time.monotonic() + 5)

        assert [mtype for mtype, *_ in _served(db)] == [T.INTRO]
