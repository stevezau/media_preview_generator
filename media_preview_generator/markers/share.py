"""Sharing this app's own markers with TheIntroDB, under the user's own key and only when TheIntroDB shows no times for that section.

Rules (which spans are worth sending), the queue (``theintrodb_shares``), the send step a job ends with, and the
Inspector's per-type status. Only ids, the season and episode numbers and order, the episode's TheTVDB id, the times and
the file's length are sent: never a path, a file name or a server name.
"""

from __future__ import annotations

import re
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from datetime import datetime, timedelta
from typing import Any

from loguru import logger

from ..web.settings_manager import get_settings_manager
from . import job_log
from .external_ids import (
    ORDER_UNKNOWN,
    ServerIdentity,
    ids_from_path,
    is_multi_episode_file,
    merge_ids,
    server_identity,
)
from .models import ONLINE_SOURCES, SERVER_SOURCES, Candidate, Marker, MarkerType, MediaIds, Source, utcnow
from .settings import GlobalMarkersSettings
from .sources.online import LookupResult, PacedFailure, http_session, is_budget_exhausted, paced_post_json
from .sources.ratelimit import (
    MAP_LIMITER,
    PRIORITY_LOW,
    SHARE_LIMITER_NAMES,
    SUBMIT_LIMITER,
    Acquire,
    SourceLimiter,
    after_reset,
    get_limiter,
)
from .sources.theintrodb import (
    API_ROOT,
    TheIntroDbClient,
    id_param,
    is_different_item,
    is_forbidden,
    is_key_refusal,
    is_rate_limited,
    sendable_api_key,
)
from .store import (
    SHARE_ALREADY_THERE,
    SHARE_EPISODE_MISMATCH,
    SHARE_REFUSED,
    SHARE_SENT,
    SHARE_WAITING,
    FileRecord,
    MarkerStore,
    ShareRow,
    get_marker_store,
)

CAP_PER_JOB = 200
WAIT = timedelta(hours=24)
RECHECK_AFTER = timedelta(days=180)
COPY_TOLERANCE_MS = 1000
TO_END_TOLERANCE_MS = 1000
KEY_REFUSED_WARNING = "Couldn't share with TheIntroDB: it refused your key."
ACCOUNT_LOCKED_WARNING = "Couldn't share with TheIntroDB: your TheIntroDB account is locked."
BUDGET_WAIT_NOTE = (
    "Sharing with TheIntroDB waits for the next job: today's TheIntroDB lookups are used up by finding markers."
)
# A span that fails for a reason that isn't its own is tried again after this, so it doesn't block the ones behind it;
# two failures in a row mean the service is likely down and end the step.
TRANSIENT_DELAY = timedelta(hours=6)
MAX_TRANSIENT_IN_A_ROW = 2
SLOW_DOWN_NOTE = "TheIntroDB asked this app to slow down. The rest are sent with the next job."
DIFFERENT_TITLE_DETAIL = "different_title"
DIFFERENT_EPISODE_DETAIL = "different_episode"
OWN_OVERLAP_DETAIL = "own_overlap"
EPISODE_NOT_FOUND_DETAIL = "episode_not_found"
MEDIA_NOT_FOUND_DETAIL = "media_not_found"
NO_SEGMENT_DETAIL = "no_segment"

MIN_SPAN_MS = 5_000
_MAX_SPAN_MS = {
    MarkerType.INTRO: 300_000,
    MarkerType.RECAP: 1_200_000,
    MarkerType.CREDITS: 1_800_000,
    MarkerType.PREVIEW: 1_800_000,
}
# Credits and preview may run to the end of the file, which TheIntroDB takes as a missing ``end_ms``.
_TO_END_TYPES = frozenset({MarkerType.CREDITS, MarkerType.PREVIEW})
_DURATION_RANGE_MS = (300_000, 21_600_000)
# Answers that came from elsewhere (a crowd database or a server), and the ones that rest on this app's own reading.
_BORROWED_SOURCES = ONLINE_SOURCES | SERVER_SOURCES
_OWN_SOURCES = frozenset(
    {Source.CHAPTERS, Source.SEASON_AUDIO, Source.SEASON_AUDIO_PREVIOUS, Source.CREDITS_TEXT, Source.USER}
)
_COPY_SOURCES = ONLINE_SOURCES | {Source.SERVER_MARKERS_IMPORTED}
_DETAIL_MAX = 120

_send_lock = threading.Lock()

# The episode orders a server names, as TheIntroDB takes them: the id space to ask in and the ``mapping``. Keys are
# normalised (trimmed, spaces, dashes and underscores dropped, lowercase), as the Jellyfin plugin does.
_AIRED = ("tvdb", None)
_EPISODE_ORDERS: dict[str, tuple[str, str | None]] = {
    **dict.fromkeys(
        ("", "official", "officialorder", "aired", "airedorder", "airdate", "airdateorder", "default", "defaultorder"),
        _AIRED,
    ),
    **dict.fromkeys(("dvd", "altdvd", "dvdorder"), ("tvdb", "dvd")),
    **dict.fromkeys(("absolute", "absoluteorder", "abso"), ("tvdb", "absolute")),
    **dict.fromkeys(("alternate", "alternateorder", "alttwo"), ("tvdb", "alternate")),
    **dict.fromkeys(("regional", "regionalorder"), ("tvdb", "regional")),
    "tmdbairing": ("tmdb", None),
}


@dataclass(frozen=True)
class ShareRef:
    """What a span is sent for: the title's ids, and for an episode TheTVDB's id for it and the order its numbers follow."""

    ids: MediaIds
    episode_tvdb: str | None
    mapping: str | None


def sharing_key(settings: GlobalMarkersSettings) -> tuple[str, str] | None:
    """The key and mode to share with, or None when sharing is off or has no usable key.

    Args:
        settings: The global Intro & Credits settings.

    Returns:
        ``(api_key, share_mode)``.
    """
    source = settings.source("theintrodb")
    if source is None or not source.enabled or not source.share:
        return None
    key = source.api_key.strip()
    if not key or not sendable_api_key(key):
        return None
    return key, source.share_mode


def _sources_of(marker: Marker) -> set[Source]:
    """The marker's ``decided_by`` as sources; a name this version doesn't know is left out."""
    known = set()
    for value in marker.decided_by:
        try:
            known.add(Source(value))
        except ValueError:
            continue
    return known


def own_evidence(marker: Marker) -> bool:
    """Whether the marker rests on this app's own reading: no online or server source, and at least one of its own."""
    by = _sources_of(marker)
    return not by & _BORROWED_SOURCES and bool(by & _OWN_SOURCES)


def is_sure(marker: Marker, mode: str) -> bool:
    """Whether a span is sure enough to send. The one place to widen later.

    A chapter in the file marks it, or the user set it. Season audio and credit text alone are never sent.
    """
    return marker.locked or (mode == "sure" and "chapters" in marker.decided_by)


def copied_from(marker: Marker, evidence: Sequence[Candidate], duration_ms: int | None) -> Source | None:
    """The online or imported source a locked marker's times were copied from, or None.

    Args:
        marker: The marker.
        evidence: The file's evidence candidates.
        duration_ms: The file's length (an evidence row with no end runs to it).

    Returns:
        The source of a row of the same type whose start and end are each within a second of the marker's.
    """
    if not marker.locked:
        return None
    for row in evidence:
        if row.source not in _COPY_SOURCES or row.type is not marker.type:
            continue
        end = duration_ms if row.end_ms is None else row.end_ms
        if end is None:
            continue
        if abs(row.start_ms - marker.start_ms) <= COPY_TOLERANCE_MS and abs(end - marker.end_ms) <= COPY_TOLERANCE_MS:
            return row.source
    return None


def _source_name(marker: Marker) -> str:
    for value in marker.decided_by:
        try:
            source = Source(value)
        except ValueError:
            continue
        if source in _BORROWED_SOURCES:
            return job_log.SOURCE_LABELS[source]
    return "another source"


def _to_end(mtype: MarkerType, marker: Marker, duration_ms: int | None) -> bool:
    return mtype in _TO_END_TYPES and duration_ms is not None and marker.end_ms >= duration_ms - TO_END_TOLERANCE_MS


def verdict(
    spans: Sequence[Marker], evidence: Sequence[Candidate], duration_ms: int | None, mode: str
) -> tuple[str, str] | None:
    """Why a type's answer isn't shared, or None when it is.

    Args:
        spans: The type's markers.
        evidence: The file's evidence candidates.
        duration_ms: The file's length.
        mode: ``sure`` or ``mine``.

    Returns:
        ``(reason, detail)``; the reasons are ``several_spans``, ``from_source``, ``copied``, ``mine_only``,
        ``not_sure`` and ``out_of_range`` (detail ``start`` for a credits or preview starting at 0, which TheIntroDB
        reads as none).
    """
    if len(spans) != 1:
        return "several_spans", ""
    marker = spans[0]
    if not own_evidence(marker):
        return "from_source", _source_name(marker)
    copy_source = copied_from(marker, evidence, duration_ms)
    if copy_source is not None:
        return "copied", job_log.SOURCE_LABELS[copy_source]
    if mode == "mine" and not marker.locked:
        return "mine_only", ""
    if not is_sure(marker, mode):
        return "not_sure", ""
    if marker.type in _TO_END_TYPES and marker.start_ms == 0:
        return "out_of_range", "start"
    start, end = _marker_span(marker, duration_ms)
    length = end - start
    if length < MIN_SPAN_MS or length > _MAX_SPAN_MS[marker.type]:
        return "out_of_range", marker.type.value
    return None


def episode_address(order: str | None) -> tuple[str, str | None] | None:
    """The id space and ``mapping`` an episode order is sent in, or None when TheIntroDB has no name for it.

    Args:
        order: What the server calls the show's episode order (None or empty is its default, TheTVDB's aired order).

    Returns:
        ``("tvdb" | "tmdb", mapping)``.
    """
    key = re.sub(r"[\s_-]+", "", (order or "").strip()).lower()
    return _EPISODE_ORDERS.get(key)


def share_ref(canonical_path: str, server: ServerIdentity | None) -> ShareRef | None:
    """The ids to send a file's spans with, or None when TheIntroDB can't be asked about it.

    An episode is sent only when the file's name has season and episode numbers, holds one episode, and its server
    gives season and episode numbers (they follow the server's order), TheTVDB's id for the episode, a supported
    order and the show's id in the id space that order needs. Specials are left out. The numbers and ids are the
    server's, never the path's. A film needs the server to call it a film and a tmdb or imdb id.

    Args:
        canonical_path: The file's path.
        server: What its server said (ids, episode id and order).
    """
    path_ids = ids_from_path(canonical_path)
    server = server or ServerIdentity(MediaIds())
    ids = server.ids
    if path_ids.is_episode:
        if is_multi_episode_file(canonical_path) or server.multi_episode:
            return None
        if ids.kind != "episode" or ids.season is None or ids.episode is None or ids.season < 1 or ids.episode < 1:
            return None
        if not server.episode_tvdb or not server.episode_tvdb.isdigit() or server.episode_tvdb == ids.tvdb:
            return None
        if server.episode_order == ORDER_UNKNOWN:
            return None
        address = episode_address(server.episode_order)
        if address is None:
            return None
        space, mapping = address
        if space == "tvdb" and ids.tvdb:
            media = MediaIds("episode", tvdb=ids.tvdb, season=ids.season, episode=ids.episode)
        elif space == "tmdb" and ids.tmdb:
            media = MediaIds("episode", tmdb=ids.tmdb, season=ids.season, episode=ids.episode)
        else:
            return None
        return ShareRef(media, server.episode_tvdb, mapping)
    if ids.kind != "movie":
        return None
    if any(a and b and a != b for a, b in ((path_ids.tmdb, ids.tmdb), (path_ids.imdb, ids.imdb))):
        return None
    film = ids if id_param(ids) is not None else merge_ids(path_ids, ids)
    if not (film.tmdb or film.imdb) or id_param(film) is None:
        return None
    return ShareRef(film, None, None)


def identity_is_definite(server: ServerIdentity | None) -> bool:
    """Whether a ``share_ref`` of None for this identity is a definite no (not an order this app couldn't read)."""
    return server is not None and server.episode_order != ORDER_UNKNOWN


def _stored_end(marker: Marker, duration_ms: int | None) -> int | None:
    return None if _to_end(marker.type, marker, duration_ms) else marker.end_ms


def _marker_span(marker: Marker, duration_ms: int | None) -> tuple[int, int]:
    end = duration_ms if _to_end(marker.type, marker, duration_ms) and duration_ms else marker.end_ms
    return marker.start_ms, end


def _row_span(row: ShareRow) -> tuple[int, int]:
    return row.start_ms, row.end_ms if row.end_ms is not None else (row.duration_ms or row.start_ms)


def _overlap(a: tuple[int, int], b: tuple[int, int]) -> bool:
    return a[0] < b[1] and b[0] < a[1]


def overlapping_type(
    mtype: MarkerType,
    markers: Mapping[MarkerType, Sequence[Marker]],
    evidence: Sequence[Candidate],
    duration_ms: int | None,
    mode: str,
    rows: Mapping[MarkerType, ShareRow],
) -> MarkerType | None:
    """The other type a span overlaps, which makes TheIntroDB turn it down (it takes no overlapping sections of a file).

    A span overlaps a section already sent for the file, or one of a shareable type earlier in ``MarkerType`` order
    (that one is sent first). Spans that only touch don't overlap.

    Args:
        mtype: The type to check.
        markers: The file's markers by type.
        evidence: The file's evidence candidates.
        duration_ms: The file's length.
        mode: ``sure`` or ``mine``.
        rows: The file's share rows by type.

    Returns:
        The other type, or None.
    """
    spans = markers.get(mtype, ())
    if len(spans) != 1:
        return None
    mine = _marker_span(spans[0], duration_ms)
    for other, row in rows.items():
        if other is not mtype and row.status == SHARE_SENT and _overlap(mine, _row_span(row)):
            return other
    for other in MarkerType:
        if other is mtype:
            break
        theirs = markers.get(other, ())
        if (
            verdict(theirs, evidence, duration_ms, mode) is None
            and overlapping_type(other, markers, evidence, duration_ms, mode, rows) is None
            and _overlap(mine, _marker_span(theirs[0], duration_ms))
        ):
            return other
    return None


def queue_file(
    store: MarkerStore,
    rec: FileRecord,
    markers: Mapping[MarkerType, Sequence[Marker]],
    *,
    mode: str,
    ref: Callable[[], ShareRef | None],
    log_title: str,
    now: Any = None,
    ref_is_free: bool = False,
) -> None:
    """Queue each type of a file that is worth sharing.

    A locked span is ready now; any other waits 24 hours so the user can fix it first. ``ref`` (which may ask a server)
    is called only when a row is new, its times changed or it was queued without an episode id. A queued span that
    stopped qualifying, or whose ids can no longer be had, is dropped. With ``ref_is_free`` (the server already answered,
    and definitely) ``ref`` is also checked for every unsent row, so ids that changed on the server replace the queued
    ones.

    Args:
        store: The marker store.
        rec: The file.
        markers: The file's markers by type.
        mode: ``sure`` or ``mine``.
        ref: Gives the ids, episode id and order to send with, or None when it can't be shared.
        ref_is_free: Whether calling ``ref`` needs no request and its None is a definite no.
        log_title: How the job log names the file.
        now: The time to count from (default: now).
    """
    if not rec.duration_ms:
        return
    now = now or utcnow()
    existing = store.share_rows(rec.id)
    evidence = store.get_evidence(rec.id) if any(m.locked for spans in markers.values() for m in spans) else []
    resolved: list[ShareRef | None] = []

    def reference() -> ShareRef | None:
        if not resolved:
            resolved.append(ref())
        return resolved[0]

    for mtype, spans in markers.items():
        row = existing.get(mtype)
        skipped = verdict(spans, evidence, rec.duration_ms, mode) is not None or (
            overlapping_type(mtype, markers, evidence, rec.duration_ms, mode, existing) is not None
        )
        if skipped:
            if row is not None and row.status != SHARE_SENT:
                store.drop_share(rec.id, mtype)
            continue
        marker = spans[0]
        end_ms = _stored_end(marker, rec.duration_ms)
        ready_at = (now if marker.locked else now + WAIT).isoformat()
        keep_row = (
            row is not None
            and (row.start_ms, row.end_ms) == (marker.start_ms, end_ms)
            and row.identity_complete
            and not (ref_is_free and row.status != SHARE_SENT)
        )
        if row is not None and keep_row:
            target = ShareRef(row.ids, row.episode_tvdb, row.mapping)
        else:
            found = reference()
            if found is None:
                if row is not None and row.status != SHARE_SENT:
                    store.drop_share(rec.id, mtype)
                continue
            target = found
        store.queue_share(
            rec.id,
            mtype,
            ids=target.ids,
            episode_tvdb=target.episode_tvdb,
            mapping=target.mapping,
            log_title=log_title,
            start_ms=marker.start_ms,
            end_ms=end_ms,
            duration_ms=rec.duration_ms,
            locked=marker.locked,
            ready_at=ready_at,
        )


def _limiter(name: str) -> SourceLimiter:
    return get_limiter(name)


def daily_limit_line(when: datetime | None) -> str:
    """The job log line for TheIntroDB's daily sharing limit; ``when`` is the reset time when TheIntroDB gave one."""
    return f"TheIntroDB's daily sharing limit was reached. The rest are sent {after_reset(when)}."


def _sharing_limit() -> tuple[bool, datetime | None]:
    """Whether TheIntroDB says either sharing budget is used up, and when sharing can go on (None when not said)."""
    used_up = [limiter for limiter in map(_limiter, SHARE_LIMITER_NAMES) if limiter.exhausted()]
    times = [limiter.resets_at() for limiter in used_up]
    known = [t for t in times if t is not None]
    return bool(used_up), max(known) if known and len(known) == len(times) else None


def _map_body(row: ShareRow) -> dict[str, Any]:
    """The request body of a ``/map`` call: type, id, season, episode and order. Times play no part in it."""
    pair = id_param(row.ids)
    assert pair is not None  # queued only with an id TheIntroDB takes
    name, value = pair
    body: dict[str, Any] = {
        "type": "tv",
        name: value if name == "imdb_id" else int(value),
        "season": row.season,
        "episode": row.episode,
    }
    if row.mapping:
        body["mapping"] = row.mapping
    return body


def _body(row: ShareRow) -> dict[str, Any]:
    """The request body of a span: ids, episode numbers, order, TheTVDB's episode id, times and the file's length."""
    pair = id_param(row.ids)
    assert pair is not None  # queued only with an id TheIntroDB takes
    name, value = pair
    body: dict[str, Any] = {
        "type": "tv" if row.kind == "episode" else "movie",
        "segment": row.type.value,
        name: value if name == "imdb_id" else int(value),
    }
    if row.kind == "episode":
        body["season"] = row.season
        body["episode"] = row.episode
        if row.mapping:
            body["mapping"] = row.mapping
        if row.episode_tvdb:
            body["tvdb_episode_id"] = int(row.episode_tvdb)
    body["start_ms"] = row.start_ms
    if row.end_ms is not None:
        body["end_ms"] = row.end_ms
    low, high = _DURATION_RANGE_MS
    if row.duration_ms is not None and low <= row.duration_ms <= high:
        body["video_duration_ms"] = row.duration_ms
    return body


def _reason(body: Any, status: int) -> str:
    if isinstance(body, dict):
        for key in ("message", "error"):
            value = body.get(key)
            if isinstance(value, str) and value.strip():
                return " ".join(value.split())[:_DETAIL_MAX]
    return f"HTTP {status}"


# What one POST came to.
_OK, _OVERLAP, _REFUSED, _KEY, _LOCKED, _DAILY, _PAUSE, _TRANSIENT, _CANCELLED = (
    "ok",
    "own_overlap",
    "refused",
    "key",
    "locked",
    "daily",
    "pause",
    "transient",
    "cancelled",
)


def _post(
    path: str, body: dict[str, Any], key: str, limiter_name: str, cancel_check: Callable[[], bool] | None
) -> tuple[str, str, dict[str, Any]]:
    """POST one JSON body through its limiter; returns ``(outcome, detail, response body)``."""
    sent = paced_post_json(
        "theintrodb",
        f"{API_ROOT}{path}",
        limiter=_limiter(limiter_name),
        session=http_session(),
        body=body,
        priority=PRIORITY_LOW,
        cancel_check=cancel_check,
        headers={"Authorization": f"Bearer {key}"},
    )
    if isinstance(sent, PacedFailure):
        if sent.acquired is Acquire.BUDGET_EXHAUSTED:
            return _DAILY, "", {}
        return (_CANCELLED if sent.acquired is Acquire.CANCELLED else _TRANSIENT), "", {}
    status, parsed = sent.status, sent.body
    if 200 <= status < 300:
        return _OK, "", parsed
    if status == 401:
        return _KEY, "", parsed
    if status == 403:
        return _LOCKED, "", parsed
    if status == 409 and path == "/submit":
        return _OVERLAP, "", parsed
    if status == 429:
        if parsed.get("code") != "usage_limit_exceeded":
            return _PAUSE, "", parsed
        _limiter(limiter_name).mark_exhausted()
        return _DAILY, "", parsed
    if status >= 500:
        return _TRANSIENT, "", parsed
    return _REFUSED, _reason(parsed, status), parsed


class _Stop(Exception):
    """Ends the send step. ``warning`` goes to the job; ``daily`` names the limiter whose daily limit ended it;
    ``note`` is an info line for the job log."""

    def __init__(self, warning: str | None = None, *, daily: str | None = None, note: str | None = None) -> None:
        super().__init__(warning or note or daily or "")
        self.warning = warning
        self.daily = daily
        self.note = note


class _Transient(Exception):
    """A failure that isn't the span's own (the service is down or answered oddly): try it again later."""


@dataclass
class _Answers:
    """What one send step already asked, so a file's four types make one lookup and one map call."""

    lookups: dict[tuple[int, MediaIds, str | None, int | None], Any] = field(default_factory=dict)
    maps: dict[tuple[MediaIds, str | None], tuple[str, Any]] = field(default_factory=dict)


def _still_wanted(store: MarkerStore, row: ShareRow, mode: str) -> bool:
    """Whether the stored markers still say what the row would send; otherwise the row is dropped."""
    markers = store.get_markers(row.file_id)
    spans = markers.get(row.type, ())
    rec_duration = row.duration_ms
    evidence = store.get_evidence(row.file_id)
    if verdict(spans, evidence, rec_duration, mode) is not None:
        return False
    if overlapping_type(row.type, markers, evidence, rec_duration, mode, store.share_rows(row.file_id)) is not None:
        return False
    return (spans[0].start_ms, _stored_end(spans[0], rec_duration)) == (row.start_ms, row.end_ms)


def _lookup(
    row: ShareRow, client: TheIntroDbClient, cancel_check: Callable[[], bool] | None, answers: _Answers
) -> LookupResult:
    key = (row.file_id, row.ids, row.mapping, row.duration_ms)
    if key in answers.lookups:
        return answers.lookups[key]
    looked = client.lookup(
        row.ids,
        duration_ms=row.duration_ms,
        priority=PRIORITY_LOW,
        cancel_check=cancel_check,
        details=True,
        mapping=row.mapping,
        reject_bad_requests=True,
        tvdb_episode_id=row.episode_tvdb if row.kind == "episode" else None,
    )
    if looked.status != "unavailable":
        answers.lookups[key] = looked
    return looked


def _map_episode(
    store: MarkerStore, row: ShareRow, key: str, cancel_check: Callable[[], bool] | None, answers: _Answers
) -> str | None:
    """Ask TheIntroDB which episode these numbers are; returns the status to stop at, None when they are this one."""
    word = row.type.value
    cache_key = (row.ids, row.mapping)
    if cache_key not in answers.maps:
        outcome, detail, mapped = _post("/map", _map_body(row), key, MAP_LIMITER, cancel_check)
        _stop_on(outcome, MAP_LIMITER)
        if outcome == _OK:
            answers.maps[cache_key] = (_OK, mapped)
        else:
            answers.maps[cache_key] = (_REFUSED, detail or "no reason given")
    kind, payload = answers.maps[cache_key]
    if kind == _REFUSED:
        return _record(store, row, SHARE_REFUSED, f"{word} not sent, TheIntroDB turned it down ({payload})", payload)
    series_matches = id_param(row.ids) != ("tvdb_id", row.ids.tvdb) or str(payload.get("tvdb_id")) == row.ids.tvdb
    if str(payload.get("tvdb_episode_id")) != row.episode_tvdb or not series_matches:
        return _mismatch(store, row)
    return None


def _share_one(
    store: MarkerStore,
    row: ShareRow,
    client: TheIntroDbClient,
    key: str,
    cancel_check: Callable[[], bool] | None,
    answers: _Answers,
) -> str:
    """Send one span; returns the status it ended in (``SHARE_*``) or ``waiting`` when it stays queued."""
    title = row.log_title
    word = row.type.value
    looked = _lookup(row, client, cancel_check, answers)
    if looked.status == "unavailable":
        if is_forbidden(looked.detail):
            raise _Stop(ACCOUNT_LOCKED_WARNING)
        if is_key_refusal(looked.detail):
            raise _Stop(KEY_REFUSED_WARNING)
        if is_budget_exhausted(looked.detail):
            raise _Stop(note=BUDGET_WAIT_NOTE)
        if is_different_item(looked.detail):
            return _different_title(store, row)
        if is_rate_limited(looked.detail):
            if looked.code == "usage_limit_exceeded":
                _limiter("theintrodb").mark_exhausted()
                raise _Stop(daily="theintrodb")
            raise _Stop(note=SLOW_DOWN_NOTE)
        raise _Transient
    if looked.status == "not_applicable":
        store.record_share_result(row.file_id, row.type, SHARE_REFUSED, looked.detail[:_DETAIL_MAX], row=row)
        job_log.write_line(
            job_log.titled(title, f"{word} not sent, TheIntroDB can't take this title ({looked.detail[:_DETAIL_MAX]})"),
            "WARNING",
        )
        return SHARE_REFUSED
    if looked.code == EPISODE_NOT_FOUND_DETAIL:
        return _record(
            store, row, SHARE_REFUSED, f"{word} not sent, TheIntroDB can't find this episode", EPISODE_NOT_FOUND_DETAIL
        )
    pair = id_param(row.ids)
    if looked.code == MEDIA_NOT_FOUND_DETAIL and pair is not None and pair[0] != "tvdb_id":
        return _record(
            store, row, SHARE_REFUSED, f"{word} not sent, TheIntroDB can't find this title", MEDIA_NOT_FOUND_DETAIL
        )
    if row.type in looked.present:
        if row.type in looked.marked_none:
            kind = "episode" if row.kind == "episode" else "film"
            line = f"{word} not sent, TheIntroDB has this {kind} marked as having none"
            return _record(store, row, SHARE_ALREADY_THERE, line, NO_SEGMENT_DETAIL)
        return _record(store, row, SHARE_ALREADY_THERE, f"{word} not sent, TheIntroDB already has one")
    if row.kind == "episode":
        stopped = _map_episode(store, row, key, cancel_check, answers)
        if stopped is not None:
            return stopped
    outcome, detail, parsed = _post("/submit", _body(row), key, SUBMIT_LIMITER, cancel_check)
    _stop_on(outcome, SUBMIT_LIMITER)
    if outcome == _OVERLAP:
        return _record(
            store,
            row,
            SHARE_REFUSED,
            f"{word} not sent, it overlaps times you sent to TheIntroDB before",
            OWN_OVERLAP_DETAIL,
        )
    if outcome == _REFUSED:
        return _record(store, row, SHARE_REFUSED, f"{word} not sent, TheIntroDB turned it down ({detail})", detail)
    submissions = parsed.get("submissions")
    if parsed.get("ok") is not True or not isinstance(submissions, list) or not submissions:
        raise _Transient
    first = submissions[0] if isinstance(submissions[0], dict) else {}
    tvdb = first.get("tvdbId")
    theirs = (
        None if tvdb is None else str(tvdb),
        first.get("season") if isinstance(first.get("season"), int) else None,
        first.get("episode") if isinstance(first.get("episode"), int) else None,
    )
    submission_id = "" if first.get("id") is None else str(first["id"])[:_DETAIL_MAX]
    span_end = "end" if row.end_ms is None else job_log.clock(row.end_ms)
    store.record_share_result(row.file_id, row.type, SHARE_SENT, submission_id, row=row, tidb=theirs)
    job_log.write_line(job_log.titled(title, f"sent {word} {job_log.clock(row.start_ms)} → {span_end} to TheIntroDB"))
    return SHARE_SENT


def _record(store: MarkerStore, row: ShareRow, status: str, line: str, detail: str = "") -> str:
    store.record_share_result(row.file_id, row.type, status, detail, row=row)
    job_log.write_line(job_log.titled(row.log_title, line), "WARNING" if status == SHARE_REFUSED else "INFO")
    return status


def _mismatch(store: MarkerStore, row: ShareRow) -> str:
    store.record_share_result(row.file_id, row.type, SHARE_EPISODE_MISMATCH, DIFFERENT_EPISODE_DETAIL, row=row)
    text = f"{row.type.value} not sent, TheIntroDB matches these numbers to a different episode"
    job_log.write_line(job_log.titled(row.log_title, text), "WARNING")
    return SHARE_EPISODE_MISMATCH


def _different_title(store: MarkerStore, row: ShareRow) -> str:
    store.record_share_result(row.file_id, row.type, SHARE_EPISODE_MISMATCH, DIFFERENT_TITLE_DETAIL, row=row)
    text = f"{row.type.value} not sent, TheIntroDB answered for a different title"
    job_log.write_line(job_log.titled(row.log_title, text), "WARNING")
    return SHARE_EPISODE_MISMATCH


def _stop_on(outcome: str, limiter_name: str) -> None:
    """Act on a POST outcome that isn't the span's own answer.

    Ok, an own overlap and a refusal return so the caller records them. A refused key, a locked account, the daily
    limit, another rate limit or a cancel ends the step; a failure of the service raises ``_Transient`` for the caller
    to postpone the span.
    """
    if outcome == _KEY:
        raise _Stop(KEY_REFUSED_WARNING)
    if outcome == _LOCKED:
        raise _Stop(ACCOUNT_LOCKED_WARNING)
    if outcome == _DAILY:
        raise _Stop(daily=limiter_name)
    if outcome == _PAUSE:
        raise _Stop(note=SLOW_DOWN_NOTE)
    if outcome == _CANCELLED:
        raise _Stop
    if outcome == _TRANSIENT:
        raise _Transient


def send_ready(
    *,
    store: MarkerStore,
    settings: GlobalMarkersSettings,
    cancel_check: Callable[[], bool] | None,
    pause_check: Callable[[], bool] | None,
    file_id: int | None = None,
    cap: int = CAP_PER_JOB,
    now: Any = None,
) -> list[str]:
    """Send the spans that are due: look each up, check the episode against TheIntroDB's, submit.

    One sender at a time. A span TheIntroDB already has, an episode TheIntroDB numbers differently, and a refusal are
    recorded and not tried again until the next check; a failure to reach TheIntroDB leaves the span queued. Nothing
    is sent while TheIntroDB says the day's sharing limit is used up.

    Args:
        store: The marker store.
        settings: The global Intro & Credits settings.
        cancel_check: True once the job is cancelled.
        pause_check: True while the job is paused.
        file_id: Only this file's spans.
        cap: Most spans handled per call.
        now: The time to count from (default: now).

    Returns:
        Warnings for the job.
    """
    shared = sharing_key(settings)
    if shared is None:
        return []
    key, mode = shared
    now = now or utcnow()
    warnings: list[str] = []
    counts = {SHARE_SENT: 0, SHARE_ALREADY_THERE: 0, "skipped": 0}
    with _send_lock:
        rows = store.ready_shares(now=now, recheck_before=now - RECHECK_AFTER, limit=cap, file_id=file_id)
        if not rows:
            return []
        used_up, resumes = _sharing_limit()
        if used_up:
            job_log.write_line(daily_limit_line(resumes), "WARNING")
            return []
        client = TheIntroDbClient(key, limiter=_limiter("theintrodb"), session=http_session())
        answers = _Answers()
        failures_in_a_row = 0
        try:
            for row in rows:
                if (cancel_check is not None and cancel_check()) or (pause_check is not None and pause_check()):
                    break
                if not row.identity_complete:
                    store.drop_share(row.file_id, row.type)
                    counts["skipped"] += 1
                    continue
                if not _still_wanted(store, row, mode):
                    store.drop_share(row.file_id, row.type)
                    continue
                try:
                    status = _share_one(store, row, client, key, cancel_check, answers)
                except _Transient:
                    if cancel_check is not None and cancel_check():
                        break
                    store.postpone_share(row, (now + TRANSIENT_DELAY).isoformat())
                    counts["skipped"] += 1
                    failures_in_a_row += 1
                    if failures_in_a_row >= MAX_TRANSIENT_IN_A_ROW:
                        break
                    continue
                failures_in_a_row = 0
                if status in counts:
                    counts[status] += 1
                else:
                    counts["skipped"] += 1
        except _Stop as stop:
            if stop.daily:
                job_log.write_line(daily_limit_line(_limiter(stop.daily).resets_at()), "WARNING")
            elif stop.note:
                job_log.write_line(stop.note)
            elif stop.warning:
                warnings.append(stop.warning)
    if any(counts.values()):
        job_log.write_line(
            f"Shared with TheIntroDB: {counts[SHARE_SENT]} sent, {counts[SHARE_ALREADY_THERE]} already there, "
            f"{counts['skipped']} skipped"
        )
    return warnings


def send_soon(canonical_path: str, file_id: int, registry: Any) -> None:
    """After the user saves a file's markers: queue the locked ones as ready now and send them, in the background.

    Returns at once when sharing is off. Never raises.

    Args:
        canonical_path: The file's library path.
        file_id: The file's row id.
        registry: The server registry, asked for the ids when the file has none stored yet.
    """
    from .settings import get_global_settings

    settings = get_global_settings()
    if sharing_key(settings) is None:
        return
    threading.Thread(
        target=_send_soon,
        args=(canonical_path, file_id, registry, settings),
        name="theintrodb-share",
        daemon=True,
    ).start()


def _identity_from_servers(store: MarkerStore, file_id: int, registry: Any) -> ServerIdentity | None:
    for state in store.publish_states(file_id):
        if not state.item_id:
            continue
        try:
            raw = registry.get(state.server_id).get_external_ids(state.item_id)
        except Exception as exc:
            logger.debug("External ids for sharing failed: {}", type(exc).__name__)
            continue
        if isinstance(raw, dict):
            return server_identity(raw)
    return None


def _send_soon(canonical_path: str, file_id: int, registry: Any, settings: GlobalMarkersSettings) -> None:
    try:
        shared = sharing_key(settings)
        if shared is None:
            return
        store = get_marker_store()
        rec = store.get_file(canonical_path)
        if rec is None or rec.id != file_id:
            return
        locked = store.get_locked(file_id)

        identity = _identity_from_servers(store, file_id, registry)

        def ref() -> ShareRef | None:
            if identity is not None:
                return share_ref(canonical_path, identity)
            stored = store.share_identity(file_id)
            return ShareRef(*stored) if stored is not None else None

        queue_file(
            store,
            rec,
            locked,
            mode=shared[1],
            ref=ref,
            log_title=job_log.file_title(canonical_path),
            ref_is_free=identity is not None and identity_is_definite(identity),
        )
        send_ready(
            store=store,
            settings=settings,
            cancel_check=None,
            pause_check=lambda: get_settings_manager().processing_paused,
            file_id=file_id,
        )
    except Exception as exc:
        logger.warning("Sharing a saved file with TheIntroDB failed: {}", type(exc).__name__)


def inspector_sharing(
    store: MarkerStore,
    rec: FileRecord,
    markers: Mapping[MarkerType, Sequence[Marker]],
    evidence: Sequence[Candidate],
    settings: GlobalMarkersSettings,
) -> dict[str, dict[str, Any]] | None:
    """Per type, what sharing did or will do with the file's markers; None when sharing is off.

    Args:
        store: The marker store.
        rec: The file.
        markers: The file's markers by type.
        evidence: The file's evidence candidates.
        settings: The global Intro & Credits settings.

    Returns:
        ``{type: {"status", "at", "detail", "resets_at"}}``. Statuses are the stored ones (``waiting``, ``sent``,
        ``already_there``, ``episode_mismatch``, ``refused``) or a rule's reason (``from_source``, ``copied``,
        ``not_sure``, ``mine_only``, ``out_of_range``, ``several_spans``, ``overlaps``). ``at`` is the send time of a
        waiting span and the time of any other stored answer. ``detail`` is ``daily_limit`` on a waiting span once
        TheIntroDB's limit is used up, and ``changed`` on a sent span whose times are no longer the file's. ``resets_at``
        is when that limit resets (ISO 8601 UTC) when TheIntroDB said, else None.
    """
    shared = sharing_key(settings)
    if shared is None:
        return None
    mode = shared[1]
    rows = store.share_rows(rec.id)
    exhausted, reset = _sharing_limit()
    resets_at = reset.isoformat() if reset is not None else None
    out: dict[str, dict[str, Any]] = {}
    for mtype, spans in markers.items():
        row = rows.get(mtype)
        if row is not None and row.status != SHARE_WAITING:
            detail = row.detail
            if row.status == SHARE_SENT:
                current = {(s.start_ms, _stored_end(s, rec.duration_ms)) for s in spans}
                detail = "" if (row.start_ms, row.end_ms) in current else "changed"
            out[mtype.value] = {
                "status": row.status,
                "at": row.checked_at or row.updated_at,
                "detail": detail,
                "resets_at": resets_at,
            }
            continue
        reason = verdict(spans, evidence, rec.duration_ms, mode)
        if reason is None:
            other = overlapping_type(mtype, markers, evidence, rec.duration_ms, mode, rows)
            if other is not None:
                reason = ("overlaps", other.value)
        if reason is not None:
            out[mtype.value] = {"status": reason[0], "at": None, "detail": reason[1], "resets_at": resets_at}
        elif row is not None:
            out[mtype.value] = {
                "status": SHARE_WAITING,
                "at": row.ready_at,
                "detail": "daily_limit" if exhausted else "",
                "resets_at": resets_at,
            }
    return out
