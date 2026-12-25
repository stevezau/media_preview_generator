"""The stored values, the Plex database rows and the calls the loudness and Plex database node tests share. The
``db``, ``media`` and ``ctx`` fixtures that go with them are in ``conftest.py``."""

from __future__ import annotations

import json
import sqlite3
from pathlib import Path
from unittest.mock import patch

from media_preview_generator.loudness import job, measured, plex_db, undecodable
from media_preview_generator.markers.publishers.plex_db import decode_extra_data, encode_extra_data
from media_preview_generator.processing.types import ProcessableItem
from media_preview_generator.servers.base import Library, ServerConfig, ServerType

FIX = Path(__file__).resolve().parents[1] / "fixtures" / "markers"
FILE = "/data/kids/Puffin Rock S01E34.mp4"
# A stream Plex analysed itself (Plex 1.43.4).
PLEX_ANALYSED = (
    '{"ln:gainOffset":"0.21","ln:loudness":"-23.23","ln:loudnessAnalysisVersion":"0.02","ln:lra":"7.30",'
    '"ln:peak":"-8.57","ln:threshold":"-33.93","ma:audioChannelLayout":"stereo","ma:profile":"he-aac",'
    '"ma:samplingRate":"48000","ma:streamIdentifier":"2","url":"ln%3AgainOffset=0%2E21&ln%3Aloudness=-23%2E23&'
    "ln%3AloudnessAnalysisVersion=0%2E02&ln%3Alra=7%2E30&ln%3Apeak=-8%2E57&ln%3Athreshold=-33%2E93&"
    'ma%3AaudioChannelLayout=stereo&ma%3Aprofile=he-aac&ma%3AsamplingRate=48000&ma%3AstreamIdentifier=2"}'
)
FIELDS = {k: v for k, v in json.loads(PLEX_ANALYSED).items() if k.startswith("ln:")}
BEFORE = encode_extra_data({k: v for k, v in json.loads(PLEX_ANALYSED).items() if k.startswith("ma:")})
SILENT = {**FIELDS, "ln:loudness": "-inf", "ln:gainOffset": "inf"}
# metadata_items' title-update search triggers, from production 1.43.4 (2026-09-30). Their FTS table needs Plex's own
# tokenizer and is left out, so a write that fired one would fail with "no such table".
PLEX_ITEM_TRIGGERS = """
CREATE TRIGGER fts4_metadata_titles_before_update_icu BEFORE UPDATE OF title, title_sort, original_title ON
metadata_items BEGIN DELETE FROM fts4_metadata_titles_icu WHERE docid=old.rowid; END;
CREATE TRIGGER fts4_metadata_titles_after_update_icu AFTER UPDATE OF title, title_sort, original_title ON
metadata_items BEGIN INSERT INTO fts4_metadata_titles_icu(docid, title, title_sort, original_title)
VALUES(new.rowid, new.title, new.title_sort, new.original_title); END;
"""
MEASURED = {**FIELDS, "ln:loudness": "-21.75"}


def _cfg(local_path: str) -> ServerConfig:
    return ServerConfig(
        id="plex1",
        type=ServerType.PLEX,
        name="Plex",
        enabled=True,
        url="http://plex",
        auth={},
        libraries=[Library(id="4", name="Barn TV", remote_paths=("/data/kids",), enabled=True, kind="show")],
        path_mappings=[{"remote_prefix": "/data/kids", "local_prefix": str(Path(local_path).parent)}],
        loudness={"enabled": True, "library_ids": None},
        markers={"plex": {"db_write_confirmed_at": "2026-09-29T00:00:00Z"}},
    )


def _item(path):
    return ProcessableItem(canonical_path=path, server_id="", title="ep")


def _streams(db):
    conn = sqlite3.connect(db._path())
    try:
        return dict(conn.execute("SELECT id, extra_data FROM media_streams WHERE stream_type_id = 2").fetchall())
    finally:
        conn.close()


def _add_audio_stream(database, stream_id: int, index: int, codec: str = "aac") -> None:
    with sqlite3.connect(database._path()) as conn:
        conn.execute(
            'INSERT INTO media_streams (id, stream_type_id, "index", codec, extra_data, media_part_id, media_item_id) '
            "VALUES (?, 2, ?, ?, NULL, 1, 1)",
            (stream_id, index, codec),
        )


def _extra(path, stream_id):
    conn = sqlite3.connect(path)
    try:
        return conn.execute("SELECT extra_data FROM media_streams WHERE id = ?", (stream_id,)).fetchone()[0]
    finally:
        conn.close()


def _part_hash(db):
    return job.read_streams(db, [FILE], deadline=1e12)[0][0].part_hash


def _run_with(db, ctx, media, *, run_many, run, record=None):
    patches = [
        patch.object(job, "GuardedLoudnessDb", plex_db.LocalPlexDb),
        patch.object(job.analyze, "run_many", side_effect=run_many),
        patch.object(job.analyze, "run", side_effect=run),
        patch.object(job, "mark_item", wraps=job.mark_item),
    ]
    if record is not None:
        patches.append(patch.object(undecodable, "record", record))
    with patches[0], patches[1], patches[2], patches[3] as mark_item:
        if record is not None:
            with patches[4]:
                return job.process_item(_item(media), ctx=ctx), mark_item
        return job.process_item(_item(media), ctx=ctx), mark_item


def _needed(ctx, media):
    cfg = job.owners(media, ctx.registry)[0]
    return [s.index for s in job._lookup(ctx, cfg, media)[2]]


def _fingerprint_of_row(db, stream_id):
    return measured.fingerprint(decode_extra_data(_streams(db)[stream_id])[0])


def _plex_analysed_item(db):
    plex_db.write_stream(db, 11, FIELDS, deadline=1e12)
    plex_db.write_stream(db, 12, FIELDS, deadline=1e12)


def _settings_cfg(loudness, markers=None, type_=ServerType.PLEX):
    return ServerConfig(
        id="p1",
        type=type_,
        name="Plex",
        enabled=True,
        url="http://plex",
        auth={},
        libraries=[
            Library(id="1", name="Filmer", remote_paths=(), enabled=True, kind="movie"),
            Library(id="2", name="TV", remote_paths=(), enabled=True, kind="episode"),
            Library(id="3", name="Musik", remote_paths=(), enabled=True, kind="track"),
        ],
        loudness=loudness,
        markers=markers or {},
    )
