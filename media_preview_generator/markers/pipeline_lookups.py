"""The online sources: a file's ids, when a source is asked again, and daily limits."""

from __future__ import annotations

from collections.abc import Callable
from datetime import datetime, timedelta
from typing import Any

from loguru import logger

from ..utils import log_swallowed
from .external_ids import ServerIdentity, merge_ids, show_folder
from .job_log import show_name
from .models import ONLINE_SOURCES, SOURCE_LABELS, MarkerType, MediaIds, Source
from .pipeline_context import PipelineContext
from .pipeline_item import ItemServers
from .settings import GlobalMarkersSettings
from .sources import introdb, skipdb, theintrodb
from .sources.online import LookupResult, Refusal
from .sources.ratelimit import after_reset, capped_waits, get_limiter
from .sources.theintrodb import episode_address
from .store import FileRecord

NO_DATA_RETRY = timedelta(days=14)
# A library's first run stores most "no entry" answers within a day or two. Each file waits 0-14 more days on top, set
# by its id, so a later run doesn't find them all due at once and spend hours on 2-lookups-a-second rate limits.
NO_DATA_RETRY_SPREAD_DAYS = 14
# TheIntroDB's daily budget is small (1,000 lookups with a key) and whole shows are missing from it (talk shows, some
# anime): once this many episodes of a series got "no entry" and none an answer (nor any file of the show a stored
# one), the series isn't asked about for SERIES_NO_ENTRY_PAUSE from then; the next pause needs as many new "no entry"
# answers after it ends. A forced re-detect always asks (``MarkerStore.record_series_lookup``).
SERIES_NO_ENTRY_MISSES = 3
SERIES_NO_ENTRY_PAUSE = timedelta(days=7)
_SERIES_PAUSED_SOURCES = frozenset({Source.THEINTRODB})
ONLINE_LABELS = {source: SOURCE_LABELS[source] for source in ONLINE_SOURCES}
PARSER_VERSIONS = {
    Source.THEINTRODB: theintrodb.PARSER_VERSION,
    Source.INTRODB: introdb.PARSER_VERSION,
    Source.SKIPDB: skipdb.PARSER_VERSION,
}
STORED_LOOKUPS = ("ok", "no_data")


def resolve_kind(path_ids: MediaIds, servers: ItemServers, known_kind: str | None) -> tuple[MediaIds, bool, str | None]:
    """Ids to detect with, whether online sources may be asked with them, and a newly confirmed kind to remember.

    A path "movie" can be a show folder with only a tmdb/imdb id holding a file without SxxEyy, so the owning server's
    kind wins. The kind a server gave for this version of the file is reused without asking again (ids still come
    from the server when a lookup needs them). When no server can answer the path kind stays, but online sources are
    not asked: TMDB movie and TV ids share numbers, and an answer stored for the wrong title would be kept for good.
    A later run asks again.
    """
    if path_ids.is_episode:
        return path_ids, True, None
    if known_kind is not None:
        ids = _ids_of_known_kind(path_ids, known_kind)
        return ids, ids.kind in ("movie", "episode"), None
    answer = servers.server_ids()
    if answer is None:
        return path_ids, False, None
    ids = merge_ids(path_ids, answer) if path_ids.kind == "movie" and answer.kind == "movie" else answer
    return ids, ids.kind in ("movie", "episode"), answer.kind


def _ids_of_known_kind(path_ids: MediaIds, known_kind: str) -> MediaIds:
    if known_kind == "movie" and path_ids.kind == "movie":
        return path_ids
    return MediaIds(known_kind) if known_kind in ("movie", "episode") else MediaIds()


def ids_for_lookup(ids: MediaIds, servers: ItemServers) -> MediaIds:
    """Complete ids from the server when they lack the imdb id most sources need (same kind only)."""
    if ids.kind in ("movie", "episode") and not ids.imdb:
        answer = servers.server_ids()
        if answer is not None and answer.kind == ids.kind:
            return merge_ids(ids, answer)
    return ids


def enabled_types(settings: GlobalMarkersSettings, ids: MediaIds) -> frozenset[MarkerType]:
    """The types detection decides for a file. A preview is never one: it comes only from the user's own edit."""
    types = set()
    if settings.detect_credits:
        types.add(MarkerType.CREDITS)
    # Intros and recaps exist for TV episodes only: an "Opening" chapter in a movie is a scene.
    if ids.is_episode:
        if settings.detect_intro:
            types.add(MarkerType.INTRO)
        if settings.detect_recap:
            types.add(MarkerType.RECAP)
    return frozenset(types)


def needs_lookup(ctx: PipelineContext, rec: FileRecord, source: Source, refresh: bool) -> bool:
    fetched = ctx.store.evidence_fetched_at(rec.id, source)
    if fetched is None or refresh or ctx.store.evidence_version(rec.id, source) != PARSER_VERSIONS[source]:
        return True
    rows = [r for r in ctx.store.evidence_rows(rec.id) if r.source is source and r.origin == ""]
    return all(r.type is None for r in rows) and ctx.now() - fetched > no_data_retry(rec.id)


def no_data_retry(file_id: int) -> timedelta:
    """How old a file's stored "no entry" gets before its source is asked again: 14 to 28 days, fixed per file.

    Args:
        file_id: The file's ``files`` row id.

    Returns:
        The file's re-ask age.
    """
    return NO_DATA_RETRY + timedelta(days=file_id % (NO_DATA_RETRY_SPREAD_DAYS + 1))


def _warn_budget_exhausted(ctx: PipelineContext, source: Source) -> None:
    """Log that ``source``'s daily budget ran out, once per job per source.

    Not once per file: a run-dry source can affect hundreds of files, and a line per file would flood the log for no
    extra information. Never logs the key.
    """
    with ctx._budget_lock:
        first = source not in ctx._budget_warned
        ctx._budget_warned.add(source)
    if first:
        logger.warning(
            "{}'s daily lookup budget ran out; checking remaining files without it until it resets",
            ONLINE_LABELS[source],
        )


# Refusals that hold for the whole job: a used-up daily budget, or an API key the source won't take.
_JOB_WIDE_REFUSALS = frozenset({Refusal.BUDGET, Refusal.KEY_REFUSED, Refusal.ACCOUNT_LOCKED})


def job_wide_refusal(result: LookupResult | None) -> LookupResult | None:
    """``result`` when the source refused the lookup for a reason that holds for the whole job, otherwise None."""
    return result if result is not None and result.reason in _JOB_WIDE_REFUSALS else None


def count_skipped(ctx: PipelineContext, skipped: dict[Source, LookupResult]) -> None:
    """Count one file whose finished run was checked without these sources, each with the answer that stopped it (a
    used-up daily budget or a refused API key)."""
    with ctx._budget_lock:
        for source, answer in skipped.items():
            if answer.reason is Refusal.BUDGET:
                ctx._budget_exhausted[source] = ctx._budget_exhausted.get(source, 0) + 1
            else:
                first_detail, count = ctx._key_refused.get(source, (answer.detail, 0))
                ctx._key_refused[source] = (first_detail, count + 1)


def _files_were(count: int) -> str:
    return f"{count} file was" if count == 1 else f"{count} files were"


def budget_exhausted_warnings(ctx: PipelineContext) -> list[str]:
    """Job-completion warnings for online sources this job checked files without: a daily budget that ran out, or an
    API key the source refused (one line per source, whatever the number of files).

    Args:
        ctx: The job's context, read after every file has run.

    Returns:
        User-facing warnings (empty when every source answered), e.g. "TheIntroDB's daily lookup limit was reached: 39
        files were checked without it. Run an Intro & Credits job again after it resets at 2026-12-11 14:32 UTC, or let
        its schedule do it (or add a TheIntroDB API key for a higher limit)." (the key only where none is saved) or
        "TheIntroDB rejected the API key (HTTP 401): 39 files were checked without it. Check the TheIntroDB API key in
        Settings → Intro & Credits."
    """
    with ctx._budget_lock:
        exhausted = dict(ctx._budget_exhausted)
        refused = dict(ctx._key_refused)
    theintrodb_setting = ctx.settings.source(Source.THEINTRODB.value)
    key_saved = theintrodb_setting is not None and bool(theintrodb_setting.api_key)
    warnings = []
    for source in sorted(exhausted, key=lambda s: ONLINE_LABELS[s]):
        label = ONLINE_LABELS[source]
        when = after_reset(get_limiter(source.value).resets_at())
        can_add_key = source is Source.THEINTRODB and not key_saved
        key_hint = " (or add a TheIntroDB API key for a higher limit)" if can_add_key else ""
        warnings.append(
            f"{label}'s daily lookup limit was reached: {_files_were(exhausted[source])} checked without it. "
            f"Run an Intro & Credits job again {when}, or let its schedule do it{key_hint}."
        )
    for source in sorted(refused, key=lambda s: ONLINE_LABELS[s]):
        detail, count = refused[source]
        label = ONLINE_LABELS[source]
        warnings.append(
            f"{detail}: {_files_were(count)} checked without it. Check the {label} API key in Settings → Intro & "
            "Credits."
        )
    return warnings


def lookup(
    client: Any,
    source: Source,
    ids: MediaIds,
    rec: FileRecord,
    ctx: PipelineContext,
    cancel_check: Callable[[], bool] | None,
    *,
    max_wait_s: float | None = None,
    identity: ServerIdentity | None = None,
) -> LookupResult | None:
    """Ask one online source and store what it found.

    Args:
        client: The source's client.
        source: The source.
        ids: The ids to look up.
        rec: The file.
        ctx: The job's context.
        cancel_check: True once the job is cancelled.
        identity: What the file's server said about the episode. TheIntroDB is then asked by the episode's TheTVDB id
            when there is one, and not asked at all for a non-default episode order without one (its numbers are
            TheTVDB's aired order).
        max_wait_s: The longest the source's limiter may wait for a request slot (``ratelimit.capped_waits``); None
            leaves the limiter's own wait.

    Returns:
        The source's answer (stored when ``ok`` or ``no_data``), or None when the client raised or answered with
        something that isn't a ``LookupResult``.
    """
    extra: dict[str, str] = {}
    if source is Source.THEINTRODB and ids.is_episode and identity is not None:
        episode_tvdb = identity.usable_episode_tvdb()
        if episode_tvdb:
            extra["tvdb_episode_id"] = episode_tvdb
        elif episode_address(identity.episode_order) != ("tvdb", None):  # also an unreadable order
            detail = f"{ONLINE_LABELS[source]} is skipped for this episode order"
            # An answer saved under the file numbers of another order no longer holds.
            ctx.store.replace_evidence(rec.id, source, [], detail=detail, version=PARSER_VERSIONS[source])
            return LookupResult("not_applicable", detail=detail)
    try:
        with capped_waits(max_wait_s):
            result = client.lookup(
                ids, duration_ms=rec.duration_ms, priority=ctx.priority(), cancel_check=cancel_check, **extra
            )
    except Exception as exc:
        log_swallowed(
            "WARNING", "{} lookup failed for {}: {!r}", ONLINE_LABELS[source], rec.canonical_path, exc, exc=exc
        )
        return None
    if not isinstance(result, LookupResult):
        logger.debug("{} lookup for {}: {}", ONLINE_LABELS[source], rec.canonical_path, result)
        return None
    if result.status in STORED_LOOKUPS:
        ctx.store.replace_evidence(
            rec.id, source, list(result.candidates), detail=result.detail, version=PARSER_VERSIONS[source]
        )
        return result
    # unavailable / not_applicable: nothing is stored, so the next run asks again. A refused TheIntroDB key is logged
    # by its client, once per client (a job builds its own clients).
    if result.reason is Refusal.BUDGET:
        _warn_budget_exhausted(ctx, source)
    else:
        logger.debug("{} lookup for {}: {}", ONLINE_LABELS[source], rec.canonical_path, result)
    return result


def series_lookups_paused_until(ctx: PipelineContext, source: Source, ids: MediaIds, path: str) -> datetime | None:
    """Until when ``source`` isn't asked about this episode: enough of its series' episodes had no entry there.

    A forced run (a re-detect) always asks.

    Returns:
        The end of the pause, or None when the episode may be asked now. The file's job log line names the skip.
    """
    key = theintrodb.series_key(ids) if source in _SERIES_PAUSED_SOURCES else None
    if key is None or ctx.force:
        return None
    return ctx.store.series_lookups_paused_until(
        source, key, pause=SERIES_NO_ENTRY_PAUSE, show_folder=show_folder(path)
    )


def note_series_answer(
    ctx: PipelineContext, source: Source, ids: MediaIds, path: str, result: LookupResult | None
) -> None:
    """Remember a stored answer for the episode's series, and say so when it starts a pause."""
    if source not in _SERIES_PAUSED_SOURCES or result is None or result.status not in STORED_LOOKUPS:
        return
    key = theintrodb.series_key(ids)
    if key is None or ids.season is None or ids.episode is None:
        return
    until = ctx.store.record_series_lookup(
        source,
        key,
        f"S{ids.season:02d}E{ids.episode:02d}",
        found=result.status == "ok",
        misses=SERIES_NO_ENTRY_MISSES,
        pause=SERIES_NO_ENTRY_PAUSE,
        show_folder=show_folder(path),
    )
    if until is not None:
        logger.info(
            "{} has no entry for {} or more episodes of {} ({}); its episodes aren't looked up there until {}",
            ONLINE_LABELS[source],
            SERIES_NO_ENTRY_MISSES,
            show_name(path),
            key,
            until.strftime("%Y-%m-%d %H:%M UTC"),
        )


# A limiter refusal's ``detail`` carries the limiter's own term; the job log says it in words.
_LIMITER_REFUSAL_WORDS = {
    Refusal.BLOCKED: "no request allowed yet",
    Refusal.CANCELLED: "the job was cancelled",
}


def unstored_lookup(source: Source, result: LookupResult | None) -> str:
    """What the job log says about an online lookup whose answer wasn't stored (the next run asks again)."""
    if result is None:
        return "lookup failed"
    words = _LIMITER_REFUSAL_WORDS.get(result.reason) if result.reason else None
    detail = words or result.detail.removeprefix(f"{ONLINE_LABELS[source]} ")
    if result.status == "not_applicable":
        return f"not asked ({detail})" if detail else "not asked"
    return f"unavailable ({detail})" if detail else "unavailable"
