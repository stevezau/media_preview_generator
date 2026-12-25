"""Read one file's voice activity for the Inspector: Plex's API facts, and the database facts where they can be read.

The API gives each part's ``hasVoiceActivity`` and each external subtitle's ``canAutoSync``. The databases (read only,
through the same guarded reads the voice job uses) give the mark, whether the blob is there, the audio track the job
would analyse and why, and whether this app wrote the blob. Plex only; other servers have no row.
"""

from __future__ import annotations

import time
from typing import Any

from ..markers.publishers.base import PublishError
from ..servers.base import ServerConfig, ServerType
from ..servers.ownership import OwnershipMatch
from ..voice import written
from ..voice.guard import create_voice_db, read_blob_part_ids, read_voice_parts
from ..voice.plex_db import VoicePart, mark_done
from ..voice.settings import voice_matches
from ..voice.tracks import choose_track
from .lookups import LOOKUP_TIMEOUT_S, NoAnswer, Owner, PlexFileError, ask_each, part_file_name, plex_file

_DB_WAIT_S = 5.0
_NO_ANSWER_NOTES = {
    NoAnswer.RESTING: "Couldn't reach Plex to read voice activity.",
    NoAnswer.TIMED_OUT: "Plex took too long to return voice activity.",
    NoAnswer.FAILED: "Couldn't read voice activity from Plex.",
}


def _row(cfg: ServerConfig, state: str, note: str | None = None) -> dict:
    return {
        "server_id": cfg.id,
        "server_name": cfg.name,
        "server_type": cfg.type.value,
        "enabled": False,
        "state": state,
        "note": note,
        "database_note": None,
        "parts": [],
    }


def _flag(raw: str | None) -> bool | None:
    return {"1": True, "0": False}.get(raw or "")


def _database_facts(
    server_id: str, part: VoicePart, blobs: frozenset[int], records: dict[written.Key, tuple[int, str]] | None
) -> dict:
    try:
        done = mark_done(part.mark)
    except PublishError:
        done = False
    chosen = choose_track(
        part.tracks, selected_stream_id=part.selected_stream_id, default_language=part.default_language
    )
    recorded = written.lookup(records, server_id, part.part_hash) if records and part.part_hash else None
    if recorded and not recorded[1]:
        recorded = None  # a refusal's sentinel: Plex's blob isn't one the app wrote
    return {
        "mark": part.mark,
        "mark_done": done,
        "blob_present": part.part_id in blobs,
        "track": {"index": chosen[0].index, "language": chosen[0].language, "why": chosen[1]} if chosen else None,
        "written_by_app": {"version": recorded[0]} if recorded else None,
    }


def _server_voice(
    cfg: ServerConfig, server: Any, path: str, matches: list[OwnershipMatch], item_id: str | None
) -> dict:
    try:
        found = plex_file(cfg, server, path, matches, item_id)
    except PlexFileError as exc:
        return _row(cfg, "unavailable", str(exc))
    row = _row(cfg, "ok")
    database: dict[str, dict] = {}
    try:
        db = create_voice_db(cfg, server)
        deadline = time.monotonic() + _DB_WAIT_S
        voice_parts, _ = read_voice_parts(
            db, [part.get("file") or "" for _media, part in found.parts], deadline=deadline
        )
        blobs = read_blob_part_ids(db, deadline=deadline)
        records = written.read_records()
        database = {str(part.part_id): _database_facts(cfg.id, part, blobs, records) for part in voice_parts}
    except PublishError as exc:
        row["database_note"] = str(exc)
    for media, part in found.parts:
        part_id = part.get("id")
        row["parts"].append(
            {
                "item_id": found.item_id,
                "part_id": part_id,
                "part_file": part_file_name(part),
                "has_voice_activity": _flag(media.get("hasVoiceActivity")),
                "subtitles": [
                    {
                        "stream_id": stream.get("id"),
                        "language": stream.get("language") or stream.get("languageCode"),
                        "can_auto_sync": _flag(stream.get("canAutoSync")),
                    }
                    for stream in part.findall("Stream")
                    if stream.get("streamType") == "3" and stream.get("key")
                ],
                "database": database.get(str(part_id)),
            }
        )
    return row


def file_voice(
    canonical_path: str,
    owners: list[Owner],
    preview_rows: list[dict] | None = None,
    *,
    timeout_s: float = LOOKUP_TIMEOUT_S,
) -> list[dict]:
    """Read each owning Plex server's voice activity of one file.

    Args:
        canonical_path: Validated local file path.
        owners: Live clients and matching libraries already resolved by the Inspector.
        preview_rows: Existing preview lookups, reused for their item ids.
        timeout_s: Total wait budget for all servers together.

    Returns:
        Plex servers' rows only (Emby and Jellyfin have no voice activity), each with its parts.
    """
    item_ids = {row["server_id"]: row.get("item_id") for row in preview_rows or []}
    plex_owners = [owner for owner in owners if owner[0].type is ServerType.PLEX]
    rows = ask_each(
        plex_owners,
        lambda cfg, server, matches: _server_voice(cfg, server, canonical_path, matches, item_ids.get(cfg.id)),
        no_answer=lambda cfg, why: _row(cfg, "unavailable", _NO_ANSWER_NOTES[why]),
        what="voice activity",
        timeout_s=timeout_s,
    )
    for row, (cfg, _server, _matches) in zip(rows, plex_owners, strict=True):
        row["enabled"] = bool(voice_matches(canonical_path, [cfg]))
    return rows
