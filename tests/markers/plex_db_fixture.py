"""A Plex library database on disk, the fake mount table and a publisher for it, shared by the marker and node tests."""

from __future__ import annotations

import json
import sqlite3
import sys
from pathlib import Path
from unittest.mock import MagicMock

import pytest

from media_preview_generator.markers.models import MarkerType
from media_preview_generator.markers.publishers.plex_db import PlexMarkerPublisher
from media_preview_generator.markers.settings import ServerMarkersSettings
from media_preview_generator.plex_db import codec
from media_preview_generator.plex_db.locks import plex_db_path
from media_preview_generator.servers.base import ServerConfig, ServerType
from tests.nodes.recording import recording

FIX = Path(__file__).resolve().parents[1] / "fixtures" / "markers"

DUR = 1_320_000

NATIVE_INTROS = (
    '{"MediaPartMarkersArray":{"attributeName":"intros","version":5,'
    '"MediaPartMarker":[{"startTimeOffset":990,"endTimeOffset":29306}]}}'
)

NATIVE_CREDITS = (
    '{"MediaPartMarkersArray":{"attributeName":"credits","version":4,'
    '"MediaPartMarker":[{"startTimeOffset":1154521,"endTimeOffset":1188521}]}}'
)

INTRO_ROW_EXTRA = '{"pv:version":"5","url":"pv%3Aversion=5"}'

CREDITS_ROW_EXTRA = '{"pv:version":"4","url":"pv%3Aversion=4"}'

CREDITS_FINAL_ROW_EXTRA = '{"pv:final":"1","pv:version":"4","url":"pv%3Afinal=1&pv%3Aversion=4"}'

PLEX_VERSION = "1.43.4.10903-e5521bd8c"

ON_WINDOWS = sys.platform == "win32"

# These tests write a Linux mount table (/proc/self/mountinfo) to stand for the disk the database is on. Windows has
# none: there the drive type decides, and TestWindowsDrives refuses the same setups through it.
linux_mount_table = pytest.mark.skipif(
    ON_WINDOWS, reason="simulates a Linux mount table; Windows decides by drive type (TestWindowsDrives)"
)

windows_only = pytest.mark.skipif(not ON_WINDOWS, reason="Windows drive types and locks")


def _writes(log: list[str]) -> list[str]:
    return [sql for sql in log if sql.split(None, 1)[0].upper() in {"INSERT", "UPDATE", "DELETE", "REPLACE"}]


def _make_db(
    folder: Path,
    *,
    tag_row: str | None = "''",
    parts=(("/data/tv/S01E01.mkv", None),),
    metadata_item_id=7,
    journal_mode: str = "wal",
):
    db = Path(plex_db_path(str(folder)))
    db.parent.mkdir(parents=True)
    conn = sqlite3.connect(db)
    conn.execute(f"PRAGMA journal_mode={journal_mode}")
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
    )
    settings = ServerMarkersSettings(enabled, None, confirmed, redetect)
    publisher = PlexMarkerPublisher(
        server,
        cfg,
        settings,
        sibling_markers=None if sibling_markers is None else (lambda path: _as_spans(sibling_markers(path))),
        settings_provider=settings_provider,
        mountinfo_path=mountinfo_path or _mountinfo(tmp_path, fs, mountinfo_lines),
    )
    return recording(publisher)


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
        out.append((mtype, *codec._served_times(mtype, int(start), int(end), codec._row_is_final(extra))))
    return out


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
