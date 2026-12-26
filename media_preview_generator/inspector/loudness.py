"""Read native Plex loudness metadata for the Inspector's exact file, without a database or analysis job."""

from __future__ import annotations

import math
from typing import Any

from ..loudness.analyze import ANALYSIS_VERSION, valid_measurements
from ..loudness.settings import loudness_matches
from ..output.plex_hash import get_source_fingerprint, same_source
from ..servers.base import ServerConfig, ServerType
from ..servers.ownership import OwnershipMatch
from .lookups import LOOKUP_TIMEOUT_S, NoAnswer, Owner, PlexFileError, ask_each, part_file_name, plex_file

_NO_ANSWER_NOTES = {
    NoAnswer.RESTING: "Couldn't reach Plex to read loudness measurements.",
    NoAnswer.TIMED_OUT: "Plex took too long to return loudness measurements.",
    NoAnswer.FAILED: "Couldn't read loudness measurements from Plex.",
}
_FIELDS = {
    "loudness": "integrated_lufs",
    "peak": "true_peak_dbtp",
    "lra": "lra_lu",
    "threshold": "threshold_lufs",
    "gainOffset": "gain_offset_db",
}


def _row(cfg: ServerConfig, state: str, note: str | None = None) -> dict:
    return {
        "server_id": cfg.id,
        "server_name": cfg.name,
        "server_type": cfg.type.value,
        "enabled": False,
        "source": "plex_api" if cfg.type is ServerType.PLEX else None,
        "source_note": "Reported by Plex" if cfg.type is ServerType.PLEX else None,
        "state": state,
        "note": note,
        "streams": [],
    }


def _number(raw: Any, *, allow_infinity: bool) -> float | str | None:
    try:
        number = float(raw)
    except (ValueError, TypeError):
        return None
    if math.isfinite(number):
        return number
    if allow_infinity and math.isinf(number):
        return "-inf" if number < 0 else "inf"
    return None


def _integer(raw: Any) -> int | None:
    try:
        value = int(raw)
        return value if value >= 0 else None
    except (ValueError, TypeError):
        return None


def _stream(audio: Any, part: Any, item_id: str) -> dict:
    fields = {f"ln:{key}": audio.get(key) for key in _FIELDS}
    valid = valid_measurements(fields)
    version = audio.get("loudnessAnalysisVersion")
    flag = audio.get("canNormalizeLoudness")
    normalization = {"1": True, "0": False}.get(flag)
    present = any(value is not None for value in fields.values()) or version is not None or flag not in (None, "0")
    state: str
    note: str | None
    state, note = "not_analysed", "Plex has no loudness measurements for this audio stream."
    if version and version != ANALYSIS_VERSION:
        state, note = "unsupported", "Plex reports an unsupported loudness analysis version."
    elif present:
        state, note = (
            "partial",
            "Plex has incomplete or invalid loudness metadata, or Plex cannot normalize this stream.",
        )
        # Plex can't level a silent track (-inf loudness), so it reports canNormalizeLoudness="0" for one.
        silent = fields.get("ln:loudness") == "-inf"
        if valid and version == ANALYSIS_VERSION and (normalization is True or (silent and normalization is False)):
            state, note = "available", None
            if any(not math.isfinite(float(value)) for value in fields.values()):
                note = "Silent or very short audio: Plex reports infinite loudness or gain values."
    row = {
        "item_id": item_id,
        "part_id": part.get("id"),
        "part_file": part_file_name(part),
        "stream_id": audio.get("id"),
        "index": _integer(audio.get("index")),
        "codec": audio.get("codec"),
        "language": audio.get("language") or audio.get("languageCode"),
        "channels": _integer(audio.get("channels")),
        "title": audio.get("displayTitle") or audio.get("title"),
        "default": {"1": True, "0": False}.get(audio.get("default")),
        "state": state,
        "note": note,
        "analysis_version": version,
        "normalization_available": normalization,
    }
    row.update({name: _number(audio.get(key), allow_infinity=valid) for key, name in _FIELDS.items()})
    return row


def _server_loudness(
    cfg: ServerConfig, server: Any, path: str, matches: list[OwnershipMatch], item_id: str | None
) -> dict:
    try:
        before = get_source_fingerprint(path)
    except OSError:
        return _row(cfg, "unavailable", "This file can't be read from disk.")
    try:
        found = plex_file(cfg, server, path, matches, item_id)
    except PlexFileError as exc:
        return _row(cfg, "unavailable", str(exc))
    parts = [part for _media, part in found.parts]
    if any(part.get("size") is not None and _integer(part.get("size")) != before[2] for part in parts):
        return _row(cfg, "unavailable", "Plex's indexed file size differs from this file. Rescan it in Plex.")
    streams = []
    stream_ids = set()
    part_indexes = set()
    for part in parts:
        for audio in part.findall("Stream"):
            if audio.get("streamType") != "2":
                continue
            identity = (part.get("id"), audio.get("id"), _integer(audio.get("index")))
            if (
                not all(value is not None and value != "" for value in identity)
                or identity[1] in stream_ids
                or (identity[0], identity[2]) in part_indexes
            ):
                return _row(cfg, "unavailable", "Plex returned missing or ambiguous audio stream identities.")
            stream_ids.add(identity[1])
            part_indexes.add((identity[0], identity[2]))
            streams.append(_stream(audio, part, found.item_id))
    if not streams:
        return _row(cfg, "unavailable", "Plex has not exposed audio streams for this file.")
    try:
        after = get_source_fingerprint(path)
    except OSError:
        after = None
    if not same_source(after, before):
        return _row(cfg, "unavailable", "This file changed while its loudness metadata was being read.")
    states = {stream["state"] for stream in streams}
    state = next(iter(states)) if len(states) == 1 else "partial"
    row = _row(cfg, state)
    row["streams"] = streams
    return row


def file_loudness(
    canonical_path: str,
    owners: list[Owner],
    preview_rows: list[dict],
    *,
    timeout_s: float = LOOKUP_TIMEOUT_S,
) -> list[dict]:
    """Read each owning server's loudness measurements of one file.

    Args:
        canonical_path: Validated local file path.
        owners: Live clients and matching libraries already resolved by the Inspector.
        preview_rows: Existing preview lookups, reused for their item IDs.
        timeout_s: Total wait budget for all servers together.

    Returns:
        Server rows with exact audio stream identities, native values and explicit verification states.
        Infinity uses JSON strings only for Plex's recognized silent/short audio representation.
    """
    item_ids = {row["server_id"]: row.get("item_id") for row in preview_rows}

    def loudness(cfg: ServerConfig, server: Any, matches: list[OwnershipMatch]) -> dict:
        if cfg.type is not ServerType.PLEX:
            return _row(cfg, "unsupported", "Loudness measurements are available for Plex only.")
        return _server_loudness(cfg, server, canonical_path, matches, item_ids.get(cfg.id))

    rows = ask_each(
        owners,
        loudness,
        no_answer=lambda cfg, why: _row(cfg, "unavailable", _NO_ANSWER_NOTES[why]),
        what="loudness",
        needs_server=lambda cfg: cfg.type is ServerType.PLEX,
        timeout_s=timeout_s,
    )
    for row, (cfg, _server, _matches) in zip(rows, owners, strict=True):
        row["enabled"] = bool(loudness_matches(canonical_path, [cfg]))
    return rows
