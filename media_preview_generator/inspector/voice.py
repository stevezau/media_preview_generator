"""Read one file's voice activity for the Inspector: Plex's API facts, and the database facts where they can be read.

The API gives each part's ``hasVoiceActivity`` and each external subtitle's ``canAutoSync``. The databases (read only,
through the same guarded reads the voice job uses) give the mark, whether the blob is there, the audio track the job
would analyse and why, and whether this app wrote the blob. Plex only; other servers have no row.
"""

from __future__ import annotations

import os
import time
import unicodedata
from concurrent.futures import TimeoutError as FutureTimeoutError
from typing import Any

from loguru import logger

from ..markers.publishers.base import PublishError
from ..servers.base import ServerConfig, ServerType
from ..servers.ownership import OwnershipMatch, apply_path_mappings
from ..voice import written
from ..voice.guard import create_voice_db, read_blob_part_ids, read_voice_parts
from ..voice.plex_db import VoicePart, mark_done
from ..voice.settings import voice_matches
from ..voice.tracks import choose_track
from . import previews

_DB_WAIT_S = 5.0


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


def _path(path: str) -> str:
    return unicodedata.normalize("NFC", os.path.normpath(path.replace("\\", "/")))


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
    if not item_id:
        item_id = server.resolve_remote_path_to_item_id(path, library_ids=[m.library_id for m in matches])
    item_id = str(item_id or "").rstrip("/").rsplit("/", 1)[-1]
    if not item_id.isascii() or not item_id.isdigit():
        return _row(cfg, "unavailable", "Plex doesn't list this file yet.")
    metadata = server._connect().query(f"/library/metadata/{item_id}")
    items = [item for item in metadata.findall("Video") if item.get("ratingKey") == item_id]
    if len(items) != 1:
        return _row(cfg, "unavailable", "Plex returned no single item for this file.")
    found = []
    for media in items[0].findall("Media"):
        for part in media.findall("Part"):
            file = part.get("file")
            if file and any(
                _path(local) == _path(path) for local in apply_path_mappings(file, cfg.path_mappings or [])
            ):
                found.append((media, part))
    if not found:
        return _row(cfg, "unavailable", "Plex did not return an exact matching file part.")
    row = _row(cfg, "ok")
    database: dict[str, dict] = {}
    try:
        db = create_voice_db(cfg, server)
        deadline = time.monotonic() + _DB_WAIT_S
        voice_parts, _ = read_voice_parts(db, [part.get("file") or "" for _media, part in found], deadline=deadline)
        blobs = read_blob_part_ids(db, deadline=deadline)
        records = written.read_records()
        database = {str(part.part_id): _database_facts(cfg.id, part, blobs, records) for part in voice_parts}
    except PublishError as exc:
        row["database_note"] = str(exc)
    for media, part in found:
        part_id = part.get("id")
        row["parts"].append(
            {
                "item_id": item_id,
                "part_id": part_id,
                "part_file": (part.get("file") or "").replace("\\", "/").rsplit("/", 1)[-1],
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
    owners: list[tuple[ServerConfig, Any, list[OwnershipMatch]]],
    preview_rows: list[dict] | None = None,
    *,
    timeout_s: float = previews.LOOKUP_TIMEOUT_S,
) -> list[dict]:
    """One row per owning Plex server, read with one shared deadline on the Inspector's bounded lookup pool.

    Args:
        canonical_path: Validated local file path.
        owners: Live clients and matching libraries already resolved by the Inspector.
        preview_rows: Existing preview lookups, reused for their item ids.
        timeout_s: Total wait budget for all servers together.

    Returns:
        Plex servers' rows only (Emby and Jellyfin have no voice activity), each with its parts.
    """
    by_server = {row["server_id"]: row for row in preview_rows or []}
    pending: list[tuple[ServerConfig, Any, dict | None]] = []
    for cfg, server, matches in owners:
        if cfg.type is not ServerType.PLEX:
            continue
        if previews.is_resting(cfg.id):
            pending.append((cfg, None, _row(cfg, "unavailable", "Could not reach Plex to read voice activity.")))
            continue
        future = previews.submit_lookup(
            _server_voice, cfg, server, canonical_path, matches, by_server.get(cfg.id, {}).get("item_id")
        )
        pending.append((cfg, future, None))
    deadline = time.monotonic() + timeout_s
    rows: list[dict] = []
    for cfg, future, ready in pending:
        if future is None:
            row = ready or _row(cfg, "unavailable")
        else:
            try:
                row = future.result(timeout=max(0.0, deadline - time.monotonic()))
            except FutureTimeoutError:
                future.cancel()
                previews.mark_resting(cfg.id)
                row = _row(cfg, "unavailable", "Plex took too long to return voice activity.")
            except Exception as exc:
                logger.debug("Inspector voice activity lookup on {} failed: {}", cfg.name, type(exc).__name__)
                row = _row(cfg, "unavailable", "Could not read voice activity from Plex.")
        row["enabled"] = bool(voice_matches(canonical_path, [cfg]))
        rows.append(row)
    return rows
