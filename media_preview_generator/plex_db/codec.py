"""How Plex stores markers in ``extra_data`` and ``taggings`` rows, and the times it serves from them."""

from __future__ import annotations

import json
import re
import urllib.parse
from collections.abc import Iterable
from dataclasses import replace
from typing import NamedTuple, cast

from ..markers.models import Marker, MarkerType
from ..markers.publishers.base import (
    Capability,
    ItemNotFoundError,
    PublishError,
)
from ..rating_key import bare_rating_key

# Plex serves credits starting 2 s later than stored and non-final credits ending 2 s earlier (``shown_by_plex``).
CREDITS_SERVE_SHIFT_MS = 2_000
FINAL_TOLERANCE_MS = 2_000
INTRO_JSON_VERSION = 5
CREDITS_JSON_VERSION = 4
TYPE_TEXT = {MarkerType.INTRO: "intro", MarkerType.CREDITS: "credits"}
PART_KEY = {MarkerType.INTRO: "pv:intros", MarkerType.CREDITS: "pv:credits"}


def plex_quote(value: str) -> str:
    # Matches Plex's own encoder: everything but alphanumerics and -_~ is %-escaped, including "." (verified
    # byte-for-byte against every extra_data row of media_parts, media_items, metadata_items, media_streams and
    # taggings in a Plex 1.43.4 DB, and of media_parts, media_items and marker taggings in a production DB: 517,476
    # rows).
    return urllib.parse.quote(value, safe="").replace(".", "%2E")


def _url_form(d: dict[str, str]) -> str:
    # With no fields left this is "", which is what Plex's own rollback of an emptied JSON part
    # (extra_data ->> 'url' of {"url":""}) writes, and reads back as no fields in either form. Plex itself leaves an
    # empty part NULL (production: 55 of them, no "" anywhere), but nothing reads the form of an empty part: the next
    # write that puts a key back writes JSON, exactly as it does over NULL.
    return "&".join(f"{plex_quote(k)}={plex_quote(d[k])}" for k in sorted(d) if k != "url")


def encode_extra_data(d: dict[str, str], *, url_form: bool = False) -> str:
    """Serialise an extra_data dict the way Plex does, in either of the two forms Plex stores.

    The JSON form, Plex's usual one since its 2023-09 schema migration, is compact JSON with sorted keys and a trailing
    ``url`` field holding the URL-encoded form of the other fields. The URL-encoded form alone (``k=v&k=v``, sorted
    keys, no ``url`` field) is the format before that migration, and what its rollback (``extra_data ->> 'url'``)
    turns a row back into. PMS 1.43.4 still writes it: its one-time credits ``final`` migration, run at a new
    database's first weekly optimize, rewrote the 24 parts it changed in this form.

    Args:
        d: The fields; a ``url`` field is ignored and rebuilt.
        url_form: Write the URL-encoded form instead of JSON.

    Returns:
        The extra_data text.
    """
    if url_form:
        return _url_form(d)
    ordered = {k: d[k] for k in sorted(d) if k != "url"}
    ordered["url"] = _url_form(ordered)
    return json.dumps(ordered, separators=(",", ":"), ensure_ascii=False)


def _unique_extra_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    fields = {}
    for key, value in pairs:
        if key in fields:
            raise ValueError("Duplicate Plex extra_data key")
        fields[key] = value
    return fields


_JSON_STRING = re.compile(r'"(?:[^"\\]|\\[\s\S])*"')
_JSON_KEY_END = re.compile(r"[ \t\r\n]*:")


def _escape_native_title_controls(extra: str) -> str:
    """Escape only Plex's observed raw title characters; leave JSON validation strict."""
    current_key = None
    repaired = False

    def escape(match: re.Match[str]) -> str:
        nonlocal current_key, repaired
        token = match.group()
        if _JSON_KEY_END.match(extra, match.end()):
            current_key = json.loads(token)
            return token
        if not any(ord(char) < 32 for char in token):
            return token
        if current_key != "ma:title":
            raise ValueError("Raw control outside Plex title")
        result = []
        index = 0
        while index < len(token):
            char = token[index]
            if char == "\\":
                if index + 1 == len(token) or ord(token[index + 1]) < 32:
                    raise ValueError("Invalid JSON escape in Plex title")
                result.append(token[index : index + 2])
                index += 2
                continue
            result.append(f"\\u{ord(char):04x}" if ord(char) < 32 else char)
            index += 1
        repaired = True
        return "".join(result)

    escaped = _JSON_STRING.sub(escape, extra)
    if not repaired:
        raise ValueError("No compatible raw Plex title character")
    return escaped


def decode_extra_data(extra: str | None) -> tuple[dict[str, str], bool]:
    """Read extra_data in either form Plex stores (see ``encode_extra_data``).

    Markers, loudness and voice activity all read it here, so no refusal names a feature.

    Plex sometimes leaves literal control characters in ``ma:title``. That one
    compatibility case requires an agreeing URL mirror before preserving the
    characters as canonical JSON escapes; other malformed JSON remains refused.

    Args:
        extra: The stored text; None or "" is no fields.

    Returns:
        The fields (the JSON form's ``url`` field included) and whether ``extra`` is the URL-encoded form.

    Raises:
        PublishError: UNSUPPORTED_SCHEMA when ``extra`` is JSON but not an object of text values, or is not text
            ``encode_extra_data`` writes back byte for byte in the URL-encoded form (so a part is only ever rewritten
            in a form Plex itself wrote).
    """
    if not extra:
        return {}, False
    if extra.startswith("{"):
        repaired = False
        try:
            try:
                parsed = json.loads(extra, object_pairs_hook=_unique_extra_fields)
            except json.JSONDecodeError:
                parsed = json.loads(_escape_native_title_controls(extra), object_pairs_hook=_unique_extra_fields)
                repaired = True
        except ValueError as exc:
            raise PublishError("Plex extra_data is not valid JSON", state=Capability.UNSUPPORTED_SCHEMA) from exc
        if not isinstance(parsed, dict):
            raise PublishError("Plex extra_data is not a JSON object", state=Capability.UNSUPPORTED_SCHEMA)
        if any(not isinstance(v, str) for v in parsed.values()):
            raise PublishError("Plex extra_data holds a non-text value", state=Capability.UNSUPPORTED_SCHEMA)
        if repaired:
            try:
                if any(not key or any(ord(char) < 32 for char in key) for key in parsed):
                    raise ValueError("Invalid Plex extra_data key")
                # A second independently encoded copy must prove the compatibility
                # read preserved every value, including the literal title character.
                if parsed.get("url") != _url_form(parsed) or json.loads(encode_extra_data(parsed)) != parsed:
                    raise ValueError("Plex extra_data URL mirror disagrees")
            except ValueError as exc:
                raise PublishError(
                    "Plex extra_data title cannot be read losslessly",
                    state=Capability.UNSUPPORTED_SCHEMA,
                ) from exc
        return parsed, False
    fields: dict[str, str] | None
    try:
        parsed_fields: dict[str, str] = {}
        for pair in extra.split("&"):
            key, equals, value = pair.partition("=")
            if not equals:
                raise ValueError(pair)
            parsed_fields[urllib.parse.unquote(key, errors="strict")] = urllib.parse.unquote(value, errors="strict")
        fields = parsed_fields
    except ValueError:  # UnicodeDecodeError included
        fields = None
    # Unsorted or repeated keys, another escaping, a url field: not what Plex writes, so not what we'd write back.
    if fields is None or _url_form(fields) != extra:
        raise PublishError(
            "Plex extra_data is in a form this app doesn't know",
            state=Capability.UNSUPPORTED_SCHEMA,
        )
    return fields, True


def shown_by_plex(markers: Iterable[Marker]) -> list[Marker]:
    """The markers as Plex can show them: no credits in the first ``CREDITS_SERVE_SHIFT_MS``.

    Plex plays credits that much later than their stored start, and stores none before 0. Compared with the times
    decided, credits typed at 1 s would read back at 2 s, and be rewritten on every job as somebody else's.

    Args:
        markers: Decided markers of any type.

    Returns:
        The markers in the same order: credits starting sooner start there, and credits over by then are left out.
    """
    shown = []
    for marker in markers:
        if marker.type is MarkerType.CREDITS and marker.start_ms < CREDITS_SERVE_SHIFT_MS:
            if marker.end_ms <= CREDITS_SERVE_SHIFT_MS:
                continue
            marker = replace(marker, start_ms=CREDITS_SERVE_SHIFT_MS)
        shown.append(marker)
    return shown


def _is_final(marker: Marker, duration_ms: int) -> bool:
    return marker.end_ms >= duration_ms - FINAL_TOLERANCE_MS


def _stored_times(marker: Marker, duration_ms: int | None) -> tuple[int, int, bool]:
    if marker.type is not MarkerType.CREDITS:
        return marker.start_ms, marker.end_ms, False
    if duration_ms is None or duration_ms <= 0:
        # Without a duration every credits marker would look "final", and Plex would skip straight past the end.
        raise PublishError("The file's duration is unknown, so credits markers can't be written to Plex")
    final = _is_final(marker, duration_ms)
    start = max(0, marker.start_ms - CREDITS_SERVE_SHIFT_MS)
    end = marker.end_ms if final else marker.end_ms + CREDITS_SERVE_SHIFT_MS
    return start, end, final


def _tagging_extra(marker: Marker, final: bool) -> str:
    if marker.type is MarkerType.INTRO:
        return encode_extra_data({"pv:version": str(INTRO_JSON_VERSION)})
    fields = {"pv:version": str(CREDITS_JSON_VERSION)}
    if final:
        fields["pv:final"] = "1"
    return encode_extra_data(fields)


def _served_times(mtype: MarkerType, start: int, end: int, final: bool) -> tuple[int, int]:
    """What Plex serves for a stored marker: the inverse of ``_stored_times``, needing no file duration."""
    if mtype is not MarkerType.CREDITS:
        return start, end
    return start + CREDITS_SERVE_SHIFT_MS, end if final else end - CREDITS_SERVE_SHIFT_MS


def _row_is_final(extra_data: str | None) -> bool:
    try:
        fields = decode_extra_data(extra_data)[0]
    except PublishError:
        return False  # never seen in a Plex database so far: read as not final
    return fields.get("pv:final") == "1"


def _is_final_entry(entry: dict) -> bool:
    # Plex's JSON writer stores true; its credits final migration stores 1.
    final = entry.get("final")
    return final is True or (type(final) is int and final == 1)


def row_served(row: TaggingRow, mtype: MarkerType) -> tuple[int, int, bool]:
    """``(start, end, final)`` of one taggings row of a type, in served times."""
    final = _row_is_final(row.extra_data)
    return *_served_times(mtype, row.time_offset, row.end_time_offset, final), final


def rows_served_with_final(rows: list[TaggingRow], mtype: MarkerType) -> list[tuple[int, int, bool]]:
    """``(start, end, final)`` per taggings row of a type, in served times."""
    return sorted(row_served(r, mtype) for r in rows if r.text == TYPE_TEXT[mtype])


def rows_served(rows: list[TaggingRow], mtype: MarkerType) -> list[tuple[int, int]]:
    """``(start, end)`` per taggings row of a type, in served times."""
    return [(start, end) for start, end, _final in rows_served_with_final(rows, mtype)]


def served_of(markers: list[Marker] | tuple[Marker, ...], mtype: MarkerType) -> list[tuple[int, int]]:
    return sorted((m.start_ms, m.end_ms) for m in markers if m.type is mtype)


def served_with_final(
    markers: list[Marker] | tuple[Marker, ...], mtype: MarkerType, duration_ms: int | None
) -> list[tuple[int, int, bool]]:
    """``(start, end, final)`` per marker of a type, in served times, with the ``final`` flag this duration gives."""
    return sorted((m.start_ms, m.end_ms, _stored_times(m, duration_ms)[2]) for m in markers if m.type is mtype)


def _part_entries(mtype: MarkerType, value: str | None) -> list[tuple[int, int, bool]] | None:
    """``(start, end, final)`` per entry of a stored ``pv:intros``/``pv:credits`` value, in served times; None if
    unreadable."""
    try:
        entries = json.loads(cast(str, value))["MediaPartMarkersArray"]["MediaPartMarker"]
        out = []
        for e in entries:
            final = _is_final_entry(e)
            out.append((*_served_times(mtype, int(e["startTimeOffset"]), int(e["endTimeOffset"]), final), final))
        return sorted(out)
    except (ValueError, KeyError, TypeError, AttributeError):
        return None


def part_served(mtype: MarkerType, value: str | None) -> list[tuple[int, int]] | None:
    """Served times in a stored ``pv:intros``/``pv:credits`` value, each with its own ``final``; None if unreadable."""
    entries = _part_entries(mtype, value)
    return None if entries is None else [(start, end) for start, end, _final in entries]


def stored_row(marker: Marker, duration_ms: int | None) -> tuple[int, int, str]:
    """``(time_offset, end_time_offset, extra_data)`` of the taggings row we write for a marker."""
    start, end, final = _stored_times(marker, duration_ms)
    return start, end, _tagging_extra(marker, final)


def _part_payload(mtype: MarkerType, markers: list[Marker], duration_ms: int | None) -> str:
    """The ``pv:intros``/``pv:credits`` value we write for a type."""
    entries = []
    for m in markers:
        start, end, final = _stored_times(m, duration_ms)
        entry: dict[str, object] = {"startTimeOffset": start, "endTimeOffset": end}
        if final:
            entry["final"] = True
        entries.append(entry)
    payload = {
        "MediaPartMarkersArray": {
            "attributeName": "intros" if mtype is MarkerType.INTRO else "credits",
            "version": INTRO_JSON_VERSION if mtype is MarkerType.INTRO else CREDITS_JSON_VERSION,
            "MediaPartMarker": entries,
        }
    }
    return json.dumps(payload, separators=(",", ":"))


def check_marker_array(key: str, value: object) -> None:
    """Raise unless a stored ``pv:intros``/``pv:credits`` value is the tested shape and version (empty = cleared)."""
    if value == "":
        return
    attribute, version = ("intros", INTRO_JSON_VERSION) if key == "pv:intros" else ("credits", CREDITS_JSON_VERSION)
    try:
        arr = json.loads(cast(str, value))["MediaPartMarkersArray"]
        found_attribute, found_version = arr.get("attributeName"), arr.get("version")
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise PublishError(
            f"Plex {key} data has an unknown shape; not writing markers.", state=Capability.UNSUPPORTED_SCHEMA
        ) from exc
    if found_attribute != attribute or found_version != version:
        raise PublishError(
            f"Plex stores {attribute} markers as {found_attribute} version {found_version} (tested: {version}); "
            "not writing markers.",
            state=Capability.UNSUPPORTED_SCHEMA,
        )


def merge_part_extra_data(
    existing: str | None,
    wanted: list[Marker],
    managed: set[MarkerType],
    duration_ms: int | None,
    *,
    previous: list[Marker] | tuple[Marker, ...] = (),
    refresh_final: frozenset[MarkerType] = frozenset(),
) -> str:
    """Rewrite ``pv:intros``/``pv:credits`` for managed types, keep every other key and the part's form.

    Args:
        existing: The part's current ``extra_data`` in either of Plex's forms (see ``encode_extra_data``), written back
            in the same form (JSON, with a rebuilt ``url``, when None or empty).
        wanted: Markers to show, in served times.
        managed: Types we set or remove on this item.
        duration_ms: File duration, for credits' "runs to the end" flag.
        previous: Markers we published before. A managed type without wanted markers loses its key only while the
            key still serves exactly these times (compared in served time, so a changed duration doesn't matter); a
            value Plex re-detected since stays.
        refresh_final: Types whose value is also rewritten when it serves the wanted times with another ``final``
            flag than ``duration_ms`` gives (see ``refresh_final_types``). Other values serving the wanted times
            stay byte for byte.

    Returns:
        The new ``extra_data`` string.

    Raises:
        PublishError: existing extra_data is in neither of Plex's forms (see ``decode_extra_data``), or holds marker
            data of an untested shape/version.
    """
    d, url_form = decode_extra_data(existing)
    for key in PART_KEY.values():
        if key in d:
            check_marker_array(key, d[key])
    for mtype in (MarkerType.INTRO, MarkerType.CREDITS):
        if mtype not in managed:
            continue
        key = PART_KEY[mtype]
        of_type = [m for m in wanted if m.type is mtype]
        if of_type:
            stale_final = mtype in refresh_final and _part_entries(mtype, d.get(key)) != served_with_final(
                of_type, mtype, duration_ms
            )
            if part_served(mtype, d.get(key)) != served_of(of_type, mtype) or stale_final:
                d[key] = _part_payload(mtype, of_type, duration_ms)
            continue
        ours_before = [m for m in previous if m.type is mtype]
        # Removing the key (not writing "") lets Plex's own non-forced detection analyse the part again.
        if ours_before and part_served(mtype, d.get(key)) == served_of(ours_before, mtype):
            del d[key]
    return encode_extra_data(d, url_form=url_form)


def numeric_rating_key(item_id: str) -> int:
    bare = bare_rating_key(item_id)
    if bare is None:
        raise ItemNotFoundError(f"{item_id!r} is not a Plex item id")
    return int(bare)


class TaggingRow(NamedTuple):
    id: int
    index: int  # type: ignore[assignment]  # shadows tuple.index; the column name is the Plex schema's
    text: str
    time_offset: int
    end_time_offset: int
    thumb_url: str | None
    extra_data: str | None
    created_at: int | None = None  # when the row was tagged, in seconds since the epoch
