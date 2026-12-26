"""Reading each server's own markers, and the row a server gets in a file's result."""

from __future__ import annotations

from dataclasses import replace
from typing import cast

from ..servers.base import ServerType
from ..utils import log_swallowed
from .decide_model import unusable_server_marker
from .job_log import RunNotes
from .models import SERVER_SOURCES, MarkerType, Source
from .pipeline_context import PipelineContext
from .pipeline_facts import (
    SETTINGS_ANSWERS,
    STALENESS_UNKNOWN_DETAIL,
    UNUSABLE_SERVER_MARKERS_DETAIL,
    Owning,
    capability_within,
    counted_as,
    drop_older_reader_answer,
    file_limits,
    live_markers_settings,
    server_markers_due,
    server_rows,
)
from .pipeline_item import ItemServers
from .publishers.base import cancellable_waits
from .publishers.factory import publisher_for, supported_types_for
from .publishers.plex_db import STALE_READ_WAIT_S
from .sources.server_markers import READER_VERSION
from .store_rows import FileRecord

# Plex and Emby can't tell our markers from their own, and Plex shows one marker set per item across its versions, so
# their markers are never read back from an item we published to. Jellyfin's reader leaves ours out itself.
_ITEM_WIDE_MARKERS = frozenset({ServerType.PLEX, ServerType.EMBY})
# The same for a Plex item this file left nothing of ours on that may show ours all the same: another version's, or a
# type kept as Plex's own that can hold a marker of ours (``MarkerStore.published_to_item``). The reader skips it too.
OURS_ON_ITEM_DETAIL = "This server's item may show our markers now; what an older version read from it isn't used"


def refresh_server_markers(
    ctx: PipelineContext,
    rec: FileRecord,
    servers: ItemServers,
    refresh: bool,
    *,
    first_read_only: bool,
    notes: RunNotes | None = None,
) -> tuple[set[str], set[str]]:
    """Store each owning server's current markers for the file as evidence, when they are due.

    Args:
        ctx: The job's context.
        rec: The file.
        servers: The file's owning servers and their item ids.
        refresh: A forced run: read every server we never published to, and Jellyfin (a redo of older answers reads
            Jellyfin too).
        first_read_only: Every wanted type is already decided, so only a server never asked for this file (or asked by
            an older reader), and not showing our markers, is read -- its own markers can still shorten decided credits.
            An empty or unusable answer isn't asked again on such a run, unless the job checks
            servers (``ctx.recheck_empty_server_markers``): then it is on its backoff
            (``MarkerStore.server_recheck_due``). A Plex answer stored while Plex couldn't tell whether its markers
            were made for this file is read again once it can (``staleness_known_now``). A server showing our markers
            is never read (Jellyfin only by a forced run or a redo), nor a Plex or Emby item that may show ours
            (another version's, or a type kept as the server's own); an answer from such a Plex server or item stored
            before ``PLEX_CHECKED_SINCE`` stops counting (``drop_older_reader_answer``) -- the server itself is never
            contacted for that.
        notes: The file's run notes, so a server never read at all for this file says why (``server_not_read``); None
            when nothing logs this run (``publish_now``'s own use of this function).

    Returns:
        ``(asked, dropped)``: the ids of the servers actually contacted this run, and of the servers whose stored
        answer was cleared without contacting them (``drop_older_reader_answer``).
    """
    asked: set[str] = set()
    dropped: set[str] = set()
    for owner in servers.owning:
        cfg = owner.config
        published = ctx.store.get_publish_state(rec.id, cfg.id)
        # Jellyfin's reader leaves ours out, so a redo asks it again too: an intro it had once and no longer has would
        # contradict the other sources for good.
        jellyfin_again = cfg.type is ServerType.JELLYFIN and (refresh or ctx.redo_older)
        if published and published.markers and not jellyfin_again:
            # What's there now is (partly) ours: never a second opinion.
            if notes is not None:
                notes.server_not_read[cfg.id] = "this server shows this app's markers"
            if cfg.type is ServerType.PLEX and drop_older_reader_answer(ctx, rec, cfg.id):
                dropped.add(cfg.id)
            continue
        if (
            not (refresh or jellyfin_again)
            and not server_markers_due(ctx, rec, cfg.id, first_read_only=first_read_only)
            and not staleness_known_now(ctx, rec, servers, owner)
        ):
            if notes is not None:
                notes.server_not_read[cfg.id] = "not due yet"
            continue
        item_id = servers.item_id(owner)
        if not item_id:
            if notes is not None:
                notes.server_not_read[cfg.id] = "not in this server's library yet"
            continue
        item_wide = cfg.type in _ITEM_WIDE_MARKERS
        if item_wide and ctx.store.published_to_item(cfg.id, item_id):
            if notes is not None:
                notes.server_not_read[cfg.id] = "another version of this item shows this app's markers"
            if cfg.type is ServerType.PLEX and drop_older_reader_answer(ctx, rec, cfg.id, OURS_ON_ITEM_DETAIL):
                dropped.add(cfg.id)
            continue
        found = servers.markers(owner, item_id, rec.duration_ms)
        if found is None:
            rows = server_rows(ctx, rec, cfg.id)
            if not rows or ctx.store.evidence_version(rec.id, rows[0].source, cfg.id) != READER_VERSION:
                # Remembered, so a run with everything decided doesn't ask again; a run still missing evidence does.
                # An older reader's answer goes too: it would be due again on every run, and this reader can't vouch
                # for it (a Plex library that hides a type used to read as "none there").
                ctx.store.replace_evidence(
                    rec.id,
                    Source.SERVER_MARKERS,
                    [],
                    origin=cfg.id,
                    detail=UNUSABLE_SERVER_MARKERS_DETAIL,
                    version=READER_VERSION,
                    also_replaces=SERVER_SOURCES - {Source.SERVER_MARKERS},
                )
                asked.add(cfg.id)  # servers.markers() above did contact it -- it just had nothing usable to give
            else:
                if notes is not None:
                    notes.kept_saved_answer(cfg.id)
                if ctx.recheck_empty_server_markers:
                    # The stored answer stays, but the re-read counts: a read that always fails (another cut on a Plex
                    # item, a server that can't serve markers) stops being asked after the last backoff step too.
                    ctx.store.count_failed_server_reread(rec.id, cfg.id)
            continue
        if item_wide and ctx.store.published_to_item(cfg.id, item_id):
            # Another version of this item was published while the read was out: it may show ours.
            if notes is not None:
                notes.server_not_read[cfg.id] = "another version of this item shows this app's markers"
            if cfg.type is ServerType.PLEX and drop_older_reader_answer(ctx, rec, cfg.id, OURS_ON_ITEM_DETAIL):
                dropped.add(cfg.id)
            continue
        source, found, detail = counted_as(ctx, owner, found)
        if found and cfg.type is ServerType.PLEX:
            stale = plex_types_not_made_for_file(ctx, servers, owner, item_id)
            if stale is None:
                # Counted as before, and kept due so the next run asks Plex again (``server_markers_due``).
                detail = STALENESS_UNKNOWN_DETAIL
            else:
                # Stored flagged, so decide counts them for nothing (``Candidate.stale``) and the Inspector says why.
                found = [replace(c, stale=True) if c.type in stale else c for c in found]
        ctx.store.replace_evidence(
            rec.id,
            source,
            list(found),
            origin=cfg.id,
            detail=detail,
            version=READER_VERSION,
            also_replaces=SERVER_SOURCES - {source},
        )
        asked.add(cfg.id)
    return asked, dropped


def staleness_known_now(ctx: PipelineContext, rec: FileRecord, servers: ItemServers, owner: Owning) -> bool:
    """Whether Plex, which couldn't tell last time whether its stored markers were made for this file, can tell now.

    Then the answer is read again and stored flagged even on a run that needs no more evidence, so decide stops
    counting markers Plex now says were made for an earlier file.
    """
    if not any(r.detail == STALENESS_UNKNOWN_DETAIL for r in server_rows(ctx, rec, owner.config.id)):
        return False
    item_id = servers.item_id(owner)
    return bool(item_id) and plex_types_not_made_for_file(ctx, servers, owner, cast(str, item_id)) is not None


def plex_types_not_made_for_file(
    ctx: PipelineContext, servers: ItemServers, owner: Owning, item_id: str
) -> frozenset[MarkerType] | None:
    """The types whose markers Plex shows for this file were made for an earlier file at its path.

    Plex keeps an item's markers when its file is replaced, and only its database can tell (the HTTP API has no
    timestamps), so the publisher reads it (``types_not_made_for_file``), locally or through the Plex database node,
    briefly and stopping when the job is cancelled. Asked once per run for the file.

    Returns:
        Those types. Empty when this job may not use the server's database at all (Intro & Credits off, or the
        database write not confirmed): nothing will ever tell, so every marker counts as before. None when Plex
        couldn't tell this time (a busy or unreachable database): counted as before, and asked again on the next run.
    """
    cfg = owner.config

    def read() -> frozenset[MarkerType] | None:
        try:
            # Built to wait briefly: its capability check waits for the database locks too, and a busy database means
            # "can't tell" (asked again next run), never a writer's wait for every file.
            publisher = publisher_for(
                owner.server,
                cfg,
                settings_provider=lambda: live_markers_settings(ctx, cfg),
                ui_details=False,
                db_timeout_s=STALE_READ_WAIT_S,
            )
            with cancellable_waits(servers.cancel_check):
                report = capability_within(ctx, cfg, publisher, wait_s=STALE_READ_WAIT_S)
                if report is None:
                    return None
                if report.state in SETTINGS_ANSWERS:
                    return frozenset()
                if not report.ready:
                    return None
                return publisher.types_not_made_for_file(item_id)
        except Exception as exc:
            log_swallowed("DEBUG", "Couldn't ask {} which markers are stale: {!r}", cfg.name, exc, exc=exc)
            return None

    return servers.stale_types(owner, read)


def _own_types_now(
    ctx: PipelineContext, rec: FileRecord, servers: ItemServers, owner: Owning, *, stale_counts: bool = False
) -> frozenset[MarkerType]:
    """The types a server shows markers of its own detection of for this file, read from the server on this run.

    Not from stored evidence: a stored answer with markers is never read again, and a server that lost its marker must
    be seen on the next run. The evidence read shares this answer (``ItemServers.markers``), so a server the run
    reads anyway is asked once. "Own" comes from the same code the evidence comes from: the reader
    answers None for another cut (a Plex item with a version more than 2 s apart, another version's Emby item), an
    importer plugin's copy counts as its database (``counted_as``), and Jellyfin's and Emby's readers leave ours out.
    Plex can't tell ours from its own, so a type this app has on the item or left there from this file is never the
    server's own, and after a failed write, when what is ours there may be unknown, no type is.

    Nor, for Plex, a type whose every marker can't be right for the file, or (unless ``stale_counts``) one whose
    markers were made for an earlier file at its path: the file is read for it. ``stale_counts`` is for a type left
    undecided once the file was read: then Plex's stale marker is still the closest there is, and "Keep Plex's" keeps
    it.
    """
    cfg = owner.config
    item_id = servers.item_id(owner)
    if not item_id:
        return frozenset()
    item_row = ctx.store.get_item_publish_state(cfg.id, item_id)
    if item_row is not None and item_row.status == "failed":
        return frozenset()
    last = ctx.store.get_publish_state(rec.id, cfg.id)
    ours = {m.type for m in (item_row.markers if item_row else ())} | {m.type for m in (last.markers if last else ())}
    found = servers.markers(owner, item_id, rec.duration_ms)
    if found is None:
        return frozenset()
    source, found, _detail = counted_as(ctx, owner, found)
    if source is not Source.SERVER_MARKERS:
        return frozenset()
    own = frozenset(c.type for c in found) - ours
    if cfg.type is ServerType.PLEX:
        # A type whose every marker can't be right for this file means Plex hasn't really processed it for that type:
        # the file is read for it, and Plex's publisher doesn't keep those markers either (``_kept_types``). Emby's
        # plugin keeps its own rows whatever they say, so reading the file for Emby would find an answer never shown.
        limits = file_limits(rec)
        usable = {c.type for c in found if not unusable_server_marker(c, limits)}
        own &= usable
        if own and not stale_counts:
            own -= plex_types_not_made_for_file(ctx, servers, owner, item_id) or frozenset()
    if own and cfg.type is ServerType.PLEX and servers.part_count(owner, item_id) != 1:
        # Plex shows one marker set per item and writes a type only once every version decided it alike, so a version
        # left undecided keeps the others waiting. An item with several versions (or parts we can't count) is read as
        # before this feature.
        return frozenset()
    return own


def kept_by_every_destination(
    ctx: PipelineContext,
    rec: FileRecord,
    servers: ItemServers,
    owners: list[Owning],
    types: frozenset[MarkerType],
    *,
    stale_counts: bool = False,
) -> frozenset[MarkerType]:
    """The types no answer of ours would be shown for: no local detector reads the file for them, and one left
    undecided has no answer of ours (``stale_counts``: see ``_own_types_now``).

    A type qualifies when every server the file's markers go to keeps its own markers ("Keep Plex's", "Keep Emby's")
    and shows its own of that type now; a locked type never does (a lock wins). Worked out on every
    run from the saved settings and what the servers show, and never stored, so switching a server to "Use ours", a
    server losing its marker or a new destination without one reads the file again. Every server's setting is checked
    before any server is asked.

    A file the user set to use this app's markers keeps none: it is read and sent like a locked one.

    Returns:
        Those types; empty when any server's settings or markers can't be read.
    """
    if ctx.store.is_use_ours(rec.id):
        return frozenset()
    candidates = types - frozenset(ctx.store.get_locked(rec.id))
    for owner in owners:
        # Only a type a server can show can be its own: a recap under Plex asks no server.
        candidates &= supported_types_for(owner.config.type)
    if not candidates or not owners:
        return frozenset()
    try:
        if not all(live_markers_settings(ctx, owner.config).keeps_server_markers for owner in owners):
            return frozenset()
    except Exception as exc:
        log_swallowed(
            "WARNING", "Couldn't read the saved server settings for {}: {!r}", rec.canonical_path, exc, exc=exc
        )
        return frozenset()
    for owner in owners:
        candidates &= _own_types_now(ctx, rec, servers, owner, stale_counts=stale_counts)
        if not candidates:
            break
    return candidates
