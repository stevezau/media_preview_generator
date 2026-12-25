"""Builds a minimal Plex library database (only the tables and columns the health counter reads)."""

from __future__ import annotations

import sqlite3
import urllib.parse
from contextlib import contextmanager
from pathlib import Path
from typing import Any

from media_preview_generator.loudness.analyze import ANALYSIS_VERSION, ln_fields
from media_preview_generator.loudness.plex_db import VERSION_FIELD
from media_preview_generator.markers.publishers.plex_db import encode_extra_data
from media_preview_generator.output.plex_bundle import PlexBundleAdapter
from media_preview_generator.servers.base import Library, ServerConfig, ServerType

_SCHEMA = """
CREATE TABLE library_sections (id INTEGER PRIMARY KEY, section_type INTEGER);
INSERT INTO library_sections VALUES (1, 1), (2, 2), (9, 13);
CREATE TABLE metadata_items (id INTEGER PRIMARY KEY, library_section_id INTEGER, metadata_type INTEGER,
    parent_id INTEGER, title TEXT, "index" INTEGER, deleted_at INTEGER);
CREATE TABLE media_items (id INTEGER PRIMARY KEY, metadata_item_id INTEGER, deleted_at INTEGER, proxy_type INTEGER,
    duration INTEGER);
CREATE TABLE media_parts (id INTEGER PRIMARY KEY, media_item_id INTEGER, file TEXT, hash TEXT, extra_data TEXT,
    deleted_at INTEGER);
CREATE TABLE media_streams (id INTEGER PRIMARY KEY, media_part_id INTEGER, stream_type_id INTEGER, extra_data TEXT,
    "index" INTEGER);
CREATE TABLE tags (id INTEGER PRIMARY KEY, tag TEXT, tag_type INTEGER);
CREATE TABLE taggings (id INTEGER PRIMARY KEY, metadata_item_id INTEGER, tag_id INTEGER, text TEXT, "index" INTEGER,
    time_offset INTEGER, thumb_url TEXT);
"""

SD_FLAG = '{"ma:container":"mkv","mi:indexes":"sd"}'


def build_plex_db(path: str | Path, items: list[dict[str, Any]]) -> None:
    """Write a Plex database holding ``items``.

    Args:
        path: Where to create the database file.
        items: One dict per movie/episode with ``section`` (int), ``type`` (1 movie, 4 episode), ``title`` and
            ``parts`` (list of dicts: ``file``, ``hash``, ``extra_data`` and ``audio``, a list of stream
            ``extra_data`` values; ``unindexed_audio`` likewise for streams without a stream index). Optional: ``show``,
            ``season_index``, ``index`` (episodes), ``tags`` (``"intro"`` / ``"credits"``), ``more_versions`` (further
            versions of the title: one parts list each), ``duration`` (ms) and ``chapters`` (``(start_ms, thumb_url)``
            pairs).
    """
    conn = sqlite3.connect(str(path))
    conn.executescript(_SCHEMA)
    conn.execute("INSERT INTO tags (id, tag, tag_type) VALUES (1, '', 12)")
    conn.execute("INSERT INTO tags (id, tag, tag_type) VALUES (2, '', 9)")
    next_id = {"item": 1, "media": 1, "part": 1, "stream": 1, "tagging": 1}

    def take(kind: str) -> int:
        value = next_id[kind]
        next_id[kind] += 1
        return value

    shows: dict[tuple[int, str, int], int] = {}
    for item in items:
        parent_id = None
        if item["type"] == 4:
            season_key = (item["section"], item.get("show", ""), item.get("season_index", 1))
            if season_key not in shows:
                show_id, season_id = take("item"), take("item")
                conn.execute(
                    "INSERT INTO metadata_items VALUES (?, ?, 2, NULL, ?, 1, NULL)",
                    (show_id, item["section"], season_key[1]),
                )
                conn.execute(
                    "INSERT INTO metadata_items VALUES (?, ?, 3, ?, ?, ?, NULL)",
                    (season_id, item["section"], show_id, f"Season {season_key[2]}", season_key[2]),
                )
                shows[season_key] = season_id
            parent_id = shows[season_key]
        item_id = take("item")
        conn.execute(
            "INSERT INTO metadata_items VALUES (?, ?, ?, ?, ?, ?, NULL)",
            (item_id, item["section"], item["type"], parent_id, item["title"], item.get("index", 1)),
        )
        for version_parts in [item["parts"], *item.get("more_versions", [])]:
            media_id = take("media")
            conn.execute("INSERT INTO media_items VALUES (?, ?, NULL, 0, ?)", (media_id, item_id, item.get("duration")))
            for part in version_parts:
                part_id = take("part")
                conn.execute(
                    "INSERT INTO media_parts VALUES (?, ?, ?, ?, ?, NULL)",
                    (part_id, media_id, part["file"], part.get("hash"), part.get("extra_data")),
                )
                for stream_extra in part.get("audio", []):
                    conn.execute(
                        "INSERT INTO media_streams VALUES (?, ?, 2, ?, 1)", (take("stream"), part_id, stream_extra)
                    )
                for stream_extra in part.get("unindexed_audio", []):
                    conn.execute(
                        "INSERT INTO media_streams VALUES (?, ?, 2, ?, NULL)", (take("stream"), part_id, stream_extra)
                    )
        for tag in item.get("tags", []):
            conn.execute(
                "INSERT INTO taggings (id, metadata_item_id, tag_id, text) VALUES (?, ?, 1, ?)",
                (take("tagging"), item_id, tag),
            )
        for index, (start, thumb) in enumerate(item.get("chapters", []), start=1):
            conn.execute(
                'INSERT INTO taggings (id, metadata_item_id, tag_id, "index", time_offset, thumb_url) '
                "VALUES (?, ?, 2, ?, ?, ?)",
                (take("tagging"), item_id, index, start, thumb),
            )
    conn.commit()
    conn.close()


def write_bif(plex_folder: str | Path, bundle_hash: str, size: int = 10) -> None:
    """Create the BIF file Plex would have for ``bundle_hash``."""
    bif = PlexBundleAdapter.bundle_bif_path(str(plex_folder), bundle_hash)
    bif.parent.mkdir(parents=True, exist_ok=True)
    bif.write_bytes(b"x" * size)


class FakeLocalDb:
    """Stands in for ``LocalPlexDb``: opens the fixture file without the schema and lock checks."""

    def __init__(self, path: str | Path, *, statements: list[str] | None = None) -> None:
        self._path = str(path)
        # Pass a list to collect every SQL statement run; None traces nothing.
        self.statements = statements

    @contextmanager
    def _database(self, *, read_only: bool, deadline: float):
        assert read_only is True, "the health check must open Plex's database read-only"
        conn = sqlite3.connect(f"file:{urllib.parse.quote(self._path)}?mode=ro", uri=True)
        if self.statements is not None:
            conn.set_trace_callback(self.statements.append)
        try:
            yield conn
        finally:
            conn.close()


_REPORT = {
    "input_i": "-23.00",
    "input_tp": "-5.00",
    "input_lra": "7.00",
    "input_thresh": "-33.00",
    "target_offset": "0.00",
}


_FULL_LOUDNESS = encode_extra_data({**ln_fields(_REPORT), VERSION_FIELD: ANALYSIS_VERSION})


_MARKERS_ON = {"enabled": True, "library_ids": None, "plex": {"db_write_confirmed_at": "2026-01-01"}}


def _cfg(tmp_path, libraries, **kwargs) -> ServerConfig:
    return ServerConfig(
        id="s1",
        type=ServerType.PLEX,
        name="Plex",
        enabled=True,
        url="http://x",
        auth={},
        libraries=libraries,
        output={"plex_config_folder": str(tmp_path / "plex")},
        markers=_MARKERS_ON,
        loudness={"enabled": True, "library_ids": None},
        **kwargs,
    )


def _lib(lib_id="1", name="Movies", kind="movie") -> Library:
    return Library(id=lib_id, name=name, remote_paths=(), enabled=True, kind=kind)


def _movie(title, file, bundle_hash=None, extra=None, audio=(), tags=(), section=1, parts=None):
    part = {"file": file, "hash": bundle_hash, "extra_data": extra, "audio": list(audio)}
    return {"section": section, "type": 1, "title": title, "parts": parts or [part], "tags": list(tags)}


def _episode(title, file, section=2, tags=(), bundle_hash=None):
    return {
        "section": section,
        "type": 4,
        "title": title,
        "show": "Show",
        "season_index": 1,
        "index": 3,
        "parts": [{"file": file, "hash": bundle_hash, "extra_data": None, "audio": []}],
        "tags": list(tags),
    }


def _cell(result, library_id, feature):
    return next(lib for lib in result.libraries if lib.library_id == library_id).cells[feature]


_THUMB = "/library/media/1/chapterImages/1?mpgChapter=abc"


def _with_chapters(item, chapters, duration=600_000):
    return {**item, "chapters": chapters, "duration": duration}


def _photo_item(item_type, title, file, section=9):
    part = {"file": file, "hash": None, "extra_data": None, "audio": [None]}
    return {"section": section, "type": item_type, "title": title, "parts": [part]}
