"""Files, servers and database rows the loudness job tests set up."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from unittest.mock import patch

from media_preview_generator.loudness import analyze, job, measured, plex_db, undecodable
from media_preview_generator.loudness.plex_db import decode_extra_data
from media_preview_generator.processing.types import ProcessableItem
from media_preview_generator.servers.base import Library, ServerConfig, ServerType
from tests.loudness.plex_fixture import FIELDS, FILE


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


def _loudness_failures(store):
    from media_preview_generator.library_health.models import Feature

    return {path for feature, path in store.failures() if feature == Feature.LOUDNESS}


FF = "/usr/bin/ffmpeg ffmpeg version 7.1"


def _three_streams(db):
    """Streams 1 (av3a), 2 (eac3) and 3 (aac), as in a web release that muxes Audio Vivid first."""
    with sqlite3.connect(db._path()) as conn:
        conn.execute("UPDATE media_streams SET codec = 'av3a' WHERE id = 11")
        conn.execute("UPDATE media_streams SET codec = 'eac3' WHERE id = 12")
    _add_audio_stream(db, 13, 3)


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


def _only_stream_1_has_no_decoder(_ffmpeg, _path, index, **_kwargs):
    if index == 1:
        raise analyze.LoudnessNoDecoder("ffmpeg exited 234: no decoder found for: none")
    return FIELDS


MEASURED = {**FIELDS, "ln:loudness": "-21.75"}


def _needed(ctx, media):
    cfg = job.owners(media, ctx.registry)[0]
    return [s.index for s in job._lookup(ctx, cfg, media)[2]]


def _plex_analysed_item(db):
    plex_db.write_stream(db, 11, FIELDS, deadline=1e12)
    plex_db.write_stream(db, 12, FIELDS, deadline=1e12)


def _fingerprint_of_row(db, stream_id):
    return measured.fingerprint(decode_extra_data(_streams(db)[stream_id])[0])


def _extra(path, stream_id):
    conn = sqlite3.connect(path)
    try:
        return conn.execute("SELECT extra_data FROM media_streams WHERE id = ?", (stream_id,)).fetchone()[0]
    finally:
        conn.close()
