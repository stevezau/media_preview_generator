"""Sharing this app's own markers with TheIntroDB, under the user's own key and only where TheIntroDB has none.

Rules (which spans are worth sending), the queue (``theintrodb_shares``), the send step a job ends with, and the
Inspector's per-type status. Only ids, the episode number and the times are sent: never a path or a server name.
"""

from __future__ import annotations

import re
import threading
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import timedelta
from typing import Any

from loguru import logger

from ..web.settings_manager import get_settings_manager
from . import job_log
from .external_ids import ids_and_title_from_server_dict, ids_from_path, merge_ids
from .models import ONLINE_SOURCES, SERVER_SOURCES, Candidate, Marker, MarkerType, MediaIds, Source, utcnow
from .settings import GlobalMarkersSettings
from .sources.online import PacedFailure, http_session, is_budget_exhausted, paced_post_json
from .sources.ratelimit import PRIORITY_LOW, Acquire, SourceLimiter, get_limiter
from .sources.theintrodb import (
    API_ROOT,
    TheIntroDbClient,
    id_param,
    is_different_item,
    is_key_refusal,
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
BUDGET_WAIT_NOTE = (
    "Sharing with TheIntroDB waits for the next job: today's TheIntroDB lookups are used up by finding markers."
)
# A span that fails for a reason that isn't its own is tried again after this, so it doesn't block the ones behind it;
# two failures in a row mean the service is likely down and end the step.
TRANSIENT_DELAY = timedelta(hours=6)
MAX_TRANSIENT_IN_A_ROW = 2
DAILY_LIMIT_WARNING = "TheIntroDB's daily sharing limit was reached. The rest are sent after 00:00 UTC."
SLOW_DOWN_NOTE = "TheIntroDB asked this app to slow down. The rest are sent with the next job."
DIFFERENT_TITLE_DETAIL = "different_title"
MISMATCH_TEXT = "TheIntroDB's episode title doesn't match your server's"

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
_stopped_day: str | None = None
_stopped_lock = threading.Lock()


@dataclass(frozen=True)
class ShareRef:
    """What a span is sent for: the title's ids and, for an episode, the server's title for it."""

    ids: MediaIds
    episode_title: str | None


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

    A chapter in the file marks it, or the user set it. Season audio alone matched 88% and credit text less, both
    below the 95% bar.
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
        ``not_sure`` and ``out_of_range``.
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
    end = duration_ms if _to_end(marker.type, marker, duration_ms) and duration_ms else marker.end_ms
    length = end - marker.start_ms
    if length < MIN_SPAN_MS or length > _MAX_SPAN_MS[marker.type]:
        return "out_of_range", marker.type.value
    return None


def share_ref(canonical_path: str, server_ids: MediaIds | None, episode_title: str | None) -> ShareRef | None:
    """The ids to send a file's spans with, or None when TheIntroDB can't be asked about it.

    An episode needs season and episode numbers in its path (those win over the server's); a film needs the server to
    call it a film and a tmdb or imdb id.

    Args:
        canonical_path: The file's path.
        server_ids: The ids its server gave.
        episode_title: The server's title for the episode.
    """
    path_ids = ids_from_path(canonical_path)
    server = server_ids or MediaIds()
    merged = merge_ids(path_ids, server)
    if path_ids.is_episode:
        if merged.season is None or merged.episode is None or merged.season < 1 or merged.episode < 1:
            return None
        if id_param(merged) is None:
            return None
        return ShareRef(merged, episode_title or None)
    if server.kind != "movie" or not (merged.tmdb or merged.imdb) or id_param(merged) is None:
        return None
    return ShareRef(merged, None)


def _stored_end(marker: Marker, duration_ms: int | None) -> int | None:
    return None if _to_end(marker.type, marker, duration_ms) else marker.end_ms


def queue_file(
    store: MarkerStore,
    rec: FileRecord,
    markers: Mapping[MarkerType, Sequence[Marker]],
    *,
    mode: str,
    ref: Callable[[], ShareRef | None],
    log_title: str,
    now: Any = None,
) -> None:
    """Queue each type of a file that is worth sharing.

    A locked span is ready now; any other waits 24 hours so the user can fix it first. ``ref`` (which may ask a server)
    is called only when a row is new or its times changed. A queued span that stopped qualifying is dropped.

    Args:
        store: The marker store.
        rec: The file.
        markers: The file's markers by type.
        mode: ``sure`` or ``mine``.
        ref: Gives the ids and episode title to send with, or None when it can't be shared.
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
        if verdict(spans, evidence, rec.duration_ms, mode) is not None:
            if row is not None and row.status != SHARE_SENT:
                store.drop_share(rec.id, mtype)
            continue
        marker = spans[0]
        end_ms = _stored_end(marker, rec.duration_ms)
        ready_at = (now if marker.locked else now + WAIT).isoformat()
        if row is not None and (row.start_ms, row.end_ms) == (marker.start_ms, end_ms):
            ids, title = row.ids, row.episode_title
        else:
            target = reference()
            if target is None:
                continue
            ids, title = target.ids, target.episode_title
        store.queue_share(
            rec.id,
            mtype,
            ids=ids,
            episode_title=title,
            log_title=log_title,
            start_ms=marker.start_ms,
            end_ms=end_ms,
            duration_ms=rec.duration_ms,
            locked=marker.locked,
            ready_at=ready_at,
        )


def stopped_today() -> bool:
    """Whether TheIntroDB's daily limit stopped sharing for the current UTC day."""
    with _stopped_lock:
        return _stopped_day == _utc_day()


def _stop_today() -> None:
    global _stopped_day
    with _stopped_lock:
        _stopped_day = _utc_day()


def _utc_day() -> str:
    return utcnow().strftime("%Y-%m-%d")


def reset_for_tests() -> None:
    """Forget the day's stop."""
    global _stopped_day
    with _stopped_lock:
        _stopped_day = None


def _limiter(name: str) -> SourceLimiter:
    return get_limiter(name)


def _normal_title(title: str | None) -> str:
    return re.sub(r"[\W_]+", "", (title or "").casefold())


def _body(row: ShareRow) -> dict[str, Any]:
    """The request body of a span: ids, episode number and times only."""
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
_OK, _ALREADY, _REFUSED, _KEY, _DAILY, _PAUSE, _TRANSIENT, _CANCELLED = (
    "ok",
    "already_there",
    "refused",
    "key",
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
    if status in (401, 403):
        return _KEY, "", parsed
    if status == 409:
        return _ALREADY, "", parsed
    if status == 429:
        return (_DAILY if parsed.get("code") == "usage_limit_exceeded" else _PAUSE), "", parsed
    if status >= 500:
        return _TRANSIENT, "", parsed
    return _REFUSED, _reason(parsed, status), parsed


class _Stop(Exception):
    """Ends the send step. ``warning`` goes to the job; ``today`` also stops sharing for the UTC day; ``note`` is an
    info line for the job log."""

    def __init__(self, warning: str | None = None, *, today: bool = False, note: str | None = None) -> None:
        super().__init__(warning or note or "")
        self.warning = warning
        self.today = today
        self.note = note


class _Transient(Exception):
    """A failure that isn't the span's own (the service is down or answered oddly): try it again later."""


def _still_wanted(store: MarkerStore, row: ShareRow, mode: str) -> bool:
    """Whether the stored markers still say what the row would send; otherwise the row is dropped."""
    spans = store.get_markers(row.file_id).get(row.type, ())
    rec_duration = row.duration_ms
    evidence = store.get_evidence(row.file_id)
    if verdict(spans, evidence, rec_duration, mode) is not None:
        return False
    return (spans[0].start_ms, _stored_end(spans[0], rec_duration)) == (row.start_ms, row.end_ms)


def _share_one(
    store: MarkerStore,
    row: ShareRow,
    client: TheIntroDbClient,
    key: str,
    cancel_check: Callable[[], bool] | None,
) -> str:
    """Send one span; returns the status it ended in (``SHARE_*``) or ``waiting`` when it stays queued."""
    title = row.log_title
    word = row.type.value
    looked = client.lookup(
        row.ids, duration_ms=row.duration_ms, priority=PRIORITY_LOW, cancel_check=cancel_check, details=True
    )
    if looked.status == "unavailable":
        if is_key_refusal(looked.detail):
            raise _Stop(KEY_REFUSED_WARNING)
        if is_budget_exhausted(looked.detail):
            raise _Stop(note=BUDGET_WAIT_NOTE)
        if is_different_item(looked.detail):
            return _different_title(store, row)
        raise _Transient
    if looked.status == "not_applicable":
        store.record_share_result(row.file_id, row.type, SHARE_REFUSED, looked.detail[:_DETAIL_MAX], row=row)
        job_log.write_line(job_log.titled(title, f"{word} not sent, TheIntroDB can't take this title"), "WARNING")
        return SHARE_REFUSED
    if any(c.type is row.type for c in looked.candidates):
        return _record(store, row, SHARE_ALREADY_THERE, f"{word} not sent, TheIntroDB already has one")
    body = _body(row)
    if row.kind == "episode":
        outcome, detail, mapped = _post("/map", body, key, "theintrodb_map", cancel_check)
        _stop_on(outcome)
        if outcome == _ALREADY:
            return _record(store, row, SHARE_ALREADY_THERE, f"{word} not sent, TheIntroDB already has one")
        if outcome == _REFUSED:
            return _record(store, row, SHARE_REFUSED, f"{word} not sent, TheIntroDB turned it down ({detail})", detail)
        theirs, ours = _normal_title(mapped.get("episode_title")), _normal_title(row.episode_title)
        if not theirs or not ours or theirs != ours:
            return _mismatch(store, row)
    outcome, detail, _ = _post("/submit", body, key, "theintrodb_submit", cancel_check)
    _stop_on(outcome)
    if outcome == _ALREADY:
        return _record(store, row, SHARE_ALREADY_THERE, f"{word} not sent, TheIntroDB already has one")
    if outcome == _REFUSED:
        return _record(store, row, SHARE_REFUSED, f"{word} not sent, TheIntroDB turned it down ({detail})", detail)
    span_end = "end" if row.end_ms is None else job_log.clock(row.end_ms)
    store.record_share_result(row.file_id, row.type, SHARE_SENT, row=row)
    job_log.write_line(job_log.titled(title, f"sent {word} {job_log.clock(row.start_ms)} → {span_end} to TheIntroDB"))
    return SHARE_SENT


def _record(store: MarkerStore, row: ShareRow, status: str, line: str, detail: str = "") -> str:
    store.record_share_result(row.file_id, row.type, status, detail, row=row)
    job_log.write_line(job_log.titled(row.log_title, line), "WARNING" if status == SHARE_REFUSED else "INFO")
    return status


def _mismatch(store: MarkerStore, row: ShareRow) -> str:
    store.record_share_result(row.file_id, row.type, SHARE_EPISODE_MISMATCH, row=row)
    job_log.write_line(job_log.titled(row.log_title, f"not sent, {MISMATCH_TEXT}"), "WARNING")
    return SHARE_EPISODE_MISMATCH


def _different_title(store: MarkerStore, row: ShareRow) -> str:
    store.record_share_result(row.file_id, row.type, SHARE_EPISODE_MISMATCH, DIFFERENT_TITLE_DETAIL, row=row)
    text = f"{row.type.value} not sent, TheIntroDB answered for a different title"
    job_log.write_line(job_log.titled(row.log_title, text), "WARNING")
    return SHARE_EPISODE_MISMATCH


def _stop_on(outcome: str) -> None:
    """Act on a POST outcome that isn't the span's own answer.

    Ok, already there and refused return so the caller records them. A refused key, the daily limit, another rate
    limit or a cancel ends the step; a failure of the service raises ``_Transient`` for the caller to postpone the span.
    """
    if outcome == _KEY:
        raise _Stop(KEY_REFUSED_WARNING)
    if outcome == _DAILY:
        raise _Stop(DAILY_LIMIT_WARNING, today=True)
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
    """Send the spans that are due: look each up, check the episode title, submit.

    One sender at a time. A span TheIntroDB already has, an episode whose title differs, and a refusal are recorded
    and not tried again until the next check; a failure to reach TheIntroDB leaves the span queued.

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
    if shared is None or stopped_today():
        return []
    key, mode = shared
    now = now or utcnow()
    warnings: list[str] = []
    counts = {SHARE_SENT: 0, SHARE_ALREADY_THERE: 0, "skipped": 0}
    with _send_lock:
        rows = store.ready_shares(now=now, recheck_before=now - RECHECK_AFTER, limit=cap, file_id=file_id)
        if not rows:
            return []
        client = TheIntroDbClient(key, limiter=_limiter("theintrodb"), session=http_session())
        failures_in_a_row = 0
        try:
            for row in rows:
                if (cancel_check is not None and cancel_check()) or (pause_check is not None and pause_check()):
                    break
                if not _still_wanted(store, row, mode):
                    store.drop_share(row.file_id, row.type)
                    continue
                try:
                    status = _share_one(store, row, client, key, cancel_check)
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
            if stop.today:
                _stop_today()
                job_log.write_line(DAILY_LIMIT_WARNING, "WARNING")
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


def _identity_from_servers(store: MarkerStore, file_id: int, registry: Any) -> tuple[MediaIds, str | None] | None:
    for state in store.publish_states(file_id):
        if not state.item_id:
            continue
        try:
            raw = registry.get(state.server_id).get_external_ids(state.item_id)
        except Exception as exc:
            logger.debug("External ids for sharing failed: {}", type(exc).__name__)
            continue
        if isinstance(raw, dict):
            return ids_and_title_from_server_dict(raw)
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

        def ref() -> ShareRef | None:
            stored = store.share_identity(file_id)
            found = stored if stored is not None else _identity_from_servers(store, file_id, registry)
            if found is None:
                return None
            return share_ref(canonical_path, found[0], found[1])

        queue_file(
            store,
            rec,
            locked,
            mode=shared[1],
            ref=ref,
            log_title=job_log.file_title(canonical_path),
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
        ``{type: {"status", "at", "detail"}}``. Statuses are the stored ones (``waiting``, ``sent``,
        ``already_there``, ``episode_mismatch``, ``refused``) or a rule's reason (``from_source``, ``copied``,
        ``not_sure``, ``mine_only``, ``out_of_range``, ``several_spans``). ``at`` is the send time of a waiting span
        and the time of any other stored answer; ``stopped_today`` is true on a waiting span once the daily limit hit.
    """
    shared = sharing_key(settings)
    if shared is None:
        return None
    mode = shared[1]
    rows = store.share_rows(rec.id)
    out: dict[str, dict[str, Any]] = {}
    for mtype, spans in markers.items():
        row = rows.get(mtype)
        if row is not None and row.status != SHARE_WAITING:
            out[mtype.value] = {"status": row.status, "at": row.checked_at or row.updated_at, "detail": row.detail}
            continue
        reason = verdict(spans, evidence, rec.duration_ms, mode)
        if reason is not None:
            out[mtype.value] = {"status": reason[0], "at": None, "detail": reason[1]}
        elif row is not None:
            out[mtype.value] = {
                "status": SHARE_WAITING,
                "at": row.ready_at,
                "detail": "stopped_today" if stopped_today() else "",
            }
    return out
