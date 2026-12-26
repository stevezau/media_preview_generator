"""Questions the pipeline asks about a file: its servers, what is stored for it and whether that still counts."""

from __future__ import annotations

import threading
import time
from collections.abc import Iterable
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, cast

from loguru import logger

from ..filesystem import disk_identity
from ..job_kinds import ItemOutcome
from ..plex_db.database import PART_LENGTH_AGENT_VERSION
from ..plex_db.locks import WAIT_SLICE_S
from ..plex_db.plan import ItemRecord
from ..processing.types import ProcessableItem
from ..servers.base import PHOTO_LIBRARY_KIND, ServerConfig, ServerType
from ..servers.ownership import OwnershipMatch
from ..utils import log_swallowed
from .audio.season import frame_rate_of
from .credits.detector import readable_end_from_reason
from .decide import DecisionStatus, FileLimits, TypeDecision, file_clock_may_matter
from .importers import imported_detail, importer_plugin
from .models import SERVER_SOURCES, STALE_SERVER_MARKERS_DETAIL, Candidate, Marker, MarkerType, Source
from .outcomes import FileOutcome
from .ownership import marker_matches, owning_servers
from .pipeline_context import LocalDetectorSpec, PipelineContext
from .publishers.base import Capability, CapabilityReport, MarkerPublisher, cancellable_waits, wait_cancelled
from .publishers.factory import publisher_for
from .publishers.plex_db import STALE_READ_WAIT_S
from .publishers.plex_remote import agent_older_than
from .settings import GlobalMarkersSettings, ServerMarkersSettings, load_server
from .sources.server_markers import PLEX_CHECKED_SINCE, READER_VERSION
from .store import EvidenceRow, FileRecord, MarkerStore

if TYPE_CHECKING:
    from .pipeline_item import ItemServers

# Servers detect their own markers on a schedule (Plex overnight), so "none there" is asked again a day later.
EMPTY_SERVER_MARKERS_RETRY = timedelta(days=1)
# Check servers asks a server again for a decided file it had no markers for once the answer is this old, a step further
# after each re-read that stays empty, and never after the last step (a server without detection of its own is asked 5
# times in a month).
RECHECK_AFTER = tuple(timedelta(days=days) for days in (1, 2, 4, 8, 16))
# Servers where a plugin can import a crowd skip database into the server's own markers; Plex detects its own.
_IMPORTER_PLUGIN_SERVERS = frozenset({ServerType.JELLYFIN, ServerType.EMBY})
PLUGINS_UNKNOWN_DETAIL = "Couldn't read this server's plugins, so its markers aren't used"
# A Plex answer stored while Plex couldn't tell which of its markers were made for an earlier file (a busy database):
# counted as before, and asked again like an unusable answer until Plex can tell.
STALENESS_UNKNOWN_DETAIL = "Plex couldn't tell yet whether these markers were made for this file; asked again"
UNUSABLE_SERVER_MARKERS_DETAIL = (
    "Couldn't read this server's markers, they may describe another cut, or its library hides a type in Plex"
)
# What a reader older than ``PLEX_CHECKED_SINCE`` stored from a Plex server that shows our markers now: it can't be read
# again (Plex can't tell ours from its own), so it is never checked for markers made for an earlier file, and counts for
# nothing.
OURS_SHOWN_DETAIL = "This server shows our markers now; what an older version read from it isn't used"
# A ready Plex whose Plex Pass didn't answer (usually restarting): files within this long share the answer instead of
# each running the whole check (lock probe, Plex's HTTP connect with its retries, schema and library scans).
PLEX_PASS_UNKNOWN_TTL_S = 5.0
# Answers read from the saved settings alone: cheap, and wrong the moment the user saves, so never reused.
_SETTINGS_ANSWERS = frozenset({Capability.DISABLED, Capability.NEEDS_CONFIRMATION})


def no_phase(_text: str) -> None:
    return None


@dataclass(frozen=True)
class Owning:
    """An enabled server with at least one library holding the file (Intro & Credits may be off there)."""

    server: Any
    config: ServerConfig
    matches: tuple[OwnershipMatch, ...]

    def item_library_ids(self) -> list[str]:
        """The libraries whose item gets the markers: all that hold the file except photo libraries."""
        photo = {lib.id for lib in self.config.libraries if lib.kind == PHOTO_LIBRARY_KIND}
        return [m.library_id for m in self.matches if m.library_id not in photo]


def markers_for_path(store: MarkerStore, canonical_path: str) -> dict[MarkerType, tuple[Marker, ...]] | None:
    """Decided markers for another local file (Plex multi-version agreement).

    Args:
        store: The markers store.
        canonical_path: Local path of the other file.

    Returns:
        Its markers by type (``{}`` = decided, nothing to show), or None when it was never decided or the file on disk
        is no longer the one that was decided (replaced or gone).
    """
    rec = store.get_file(canonical_path)
    if rec is None or not store.get_decisions(rec.id) or identity_changed(rec):
        return None
    return store.get_markers(rec.id)


def item_record_for(store: MarkerStore, server_id: str, item_id: str) -> ItemRecord | None:
    """markers.db's record of what this app last wrote to a server item (Plex: an item sharing another's file).

    Args:
        store: The markers store.
        server_id: The server.
        item_id: The server's item id.

    Returns:
        Its markers, kept types and version files; None when this app has no written record of it.
    """
    row = store.get_item_publish_state(server_id, item_id)
    if row is None or row.status != "written":
        return None
    return ItemRecord(list(row.markers), row.kept_types, row.item_files)


def owners_of_item(item: ProcessableItem, ctx: PipelineContext) -> list[Owning]:
    return [
        Owning(server, cfg, tuple(matches))
        for cfg, server, matches in owning_servers(item.canonical_path, ctx.registry)
    ]


def matching_owners(owning: list[Owning], canonical_path: str, pin: str | None = None) -> list[Owning]:
    keep = marker_matches(canonical_path, [owner.config for owner in owning])
    return [owner for owner in owning if owner.config.id in keep and pin in (None, owner.config.id)]


def _job_pin(ctx: PipelineContext) -> str | None:
    """The one server the job publishes to (``config.server_id_filter``, set from its pin by the job runner), as a
    preview job's ``resolve_per_item_pin`` reads it; None for every server with Intro & Credits on."""
    pin = getattr(ctx.config, "server_id_filter", None)
    return pin if isinstance(pin, str) and pin else None


def publishing_owners(
    item: ProcessableItem, ctx: PipelineContext, owning: list[Owning] | None = None
) -> list[Owning] | ItemOutcome:
    """The servers the job publishes this file's markers to (its pin's only, for a pinned job), or the file's
    ``NO_OWNERS`` outcome when there are none.

    Args:
        item: The file.
        ctx: The job's context.
        owning: The file's owning servers when the caller has them (``owners_of_item``).

    Returns:
        The owners, or the outcome that says why there are none.
    """
    pin = _job_pin(ctx)
    if owning is None:
        owning = owners_of_item(item, ctx)
    owners = matching_owners(owning, item.canonical_path, pin)
    if owners:
        return owners
    if pin:
        pinned = ctx.registry.get_config(pin)
        name = pinned.name if pinned is not None and pinned.name else pin
        return ItemOutcome(
            FileOutcome.NO_OWNERS.value,
            f"This job publishes to {name} only, and {name} doesn't have Intro & Credits turned on for this file",
        )
    return ItemOutcome(FileOutcome.NO_OWNERS.value, "No server with Intro & Credits turned on has this file")


# Sources without a switch of their own, each ranked right after the source whose switch they ride on.
_RIDERS = {
    Source.SERVER_MARKERS.value: Source.SERVER_MARKERS_IMPORTED.value,
    Source.SEASON_AUDIO.value: Source.SEASON_AUDIO_PREVIOUS.value,
}


def frame_rate_for_decision(
    ctx: PipelineContext, rec: FileRecord, evidence: Iterable[Candidate], order: tuple[str, ...]
) -> float | None:
    """The frame rate decisions read online times on the file's clock by (``decide`` rule 12): the stored one, read
    first for a file stored before frame rates were (``season.frame_rate_of``) only when, among the evidence of the
    sources in ``order`` (the ones turned on), an answer that may be timed on another release has a candidate of its
    type from another source to agree with (``decide.file_clock_may_matter``). A server marker made for an earlier file
    (``Candidate.stale``) isn't one: decide drops it before reading any clock. Season audio reads the rate it needs
    itself."""
    if file_clock_may_matter((c for c in evidence if c.source.value in order and not c.stale), rec.duration_ms or 0):
        return frame_rate_of(ctx, rec)
    return ctx.store.get_frame_rate(rec.id)[1]


def decision_order(settings: GlobalMarkersSettings) -> tuple[str, ...]:
    """Enabled sources in the user's order; importer-plugin copies ride on the server-markers switch and the
    previous-season hint on the season-audio switch, each ranked right after its switch."""
    order: list[str] = []
    for source_id in settings.ordered_enabled_sources():
        order.append(source_id)
        if source_id in _RIDERS:
            order.append(_RIDERS[source_id])
    return tuple(order)


def file_limits(rec: FileRecord) -> FileLimits:
    """The limits a server's own marker must fit for this file (``decide.unusable_server_marker``)."""
    return FileLimits(rec.duration_ms or 0, rec.size)


def stored_readable_end_ms(rec: FileRecord, ctx: PipelineContext) -> int | None:
    """Where the file's video can be read to when an earlier read found it cut short (an interrupted download keeps the
    length its header states), so a credits or preview marker timed on the whole file isn't published past its end.
    From the reason the credit text detector kept for the file as it is; nothing is read from the file. Emby and
    Jellyfin markers rely on that stored record alone: they have no publisher clamp (Plex's publisher also clamps to the
    length Plex measured).

    Returns:
        The end in ms; None when no such reason is kept for the file's length now.
    """
    failure = ctx.store.get_detector_failure(rec.id, Source.CREDITS_TEXT)
    return readable_end_from_reason(failure, rec.duration_ms or 0)


def answered_at_this_version(ctx: PipelineContext, rec: FileRecord, source: Source) -> bool:
    """Whether a local detector stored an answer under ``source`` for this file at its version now. A detector not
    registered here can't say what its version is, so its stored answer counts as it is. Its ``due`` isn't asked: season
    audio's reads the whole season, and credit text's is true for an answer read against another credits chapter than
    the rules choose now, which a rule waiting for credit text still counts as an answer: its start is the file's own
    reading either way."""
    if ctx.store.evidence_fetched_at(rec.id, source) is None:
        return False
    return all(
        answer_counts_as_current(ctx, rec, spec, source)
        for spec in ctx.local_detectors
        if source in spec.stored_sources
    )


def answer_counts_as_current(ctx: PipelineContext, rec: FileRecord, spec: LocalDetectorSpec, source: Source) -> bool:
    """Whether the answer stored under ``source`` counts as the detector's answer now.

    A stored version equal to the detector's does. One with another window part (``spec.version_step``: the user changed
    a setting) never does, so that re-read stays automatic. One from older code is held, so an upgrade never redoes a
    finished file, unless the run is forced, or is ``redo_older`` and some type the detector answers isn't locked. One
    from newer code (a rolled-back app) is held too. An answer with no version or no fetch time is as it was: only an
    equal version counts.

    Args:
        ctx: The job's context.
        rec: The file.
        spec: The detector.
        source: One of the sources the detector stores its answers under.

    Returns:
        True when the stored answer needs no new read for its version.
    """
    stored = ctx.store.evidence_version(rec.id, source)
    current = spec.answer_version(rec, ctx)
    if stored == current:
        return True
    if stored is None or ctx.store.evidence_fetched_at(rec.id, source) is None:
        return False
    step = spec.version_step
    if step and stored // step != current // step:
        return False
    stored_code, current_code = (stored % step, current % step) if step else (stored, current)
    if stored_code > current_code:
        return True
    if ctx.force:
        return False
    if not ctx.redo_older:
        return True
    return spec.types <= ctx.store.get_locked(rec.id).keys()


def rests_only_on(decision: TypeDecision, sources: frozenset[str]) -> bool:
    """Whether a decided type's marker was decided by these sources alone."""
    if decision.status is not DecisionStatus.DECIDED or not decision.markers:
        return False
    return {source for marker in decision.markers for source in marker.decided_by} <= sources


def answer_from_another_version(ctx: PipelineContext, rec: FileRecord, spec: LocalDetectorSpec) -> bool:
    """Whether the detector stored an answer (under any of its sources) with a version other than its own."""
    return any(
        ctx.store.evidence_fetched_at(rec.id, source) is not None
        and not answer_counts_as_current(ctx, rec, spec, source)
        for source in spec.stored_sources
    )


def _importer_plugin(ctx: PipelineContext, owner: Owning) -> tuple[bool, str | None]:
    """Whether the server's plugin list could be read, and its importer plugins of a crowd database (IntroDB/TheIntroDB,
    SkipDB, AniSkip), joined; the copy counts as that database's group. Asked once per server per job."""
    sid = owner.config.id
    with ctx._importer_guard:
        lock = ctx._importer_locks.setdefault(sid, threading.Lock())
    with lock:
        if sid not in ctx._importers:
            try:
                names = owner.server.get_plugin_names()
            except Exception as exc:
                log_swallowed("DEBUG", "Plugin list on {} failed: {!r}", owner.config.name, exc, exc=exc)
                names = None
            ctx._importers[sid] = None if names is None else (importer_plugin(names) or "")
        found = ctx._importers[sid]
    return found is not None, found or None


def counted_as(ctx: PipelineContext, owner: Owning, found: list[Candidate]) -> tuple[Source, list[Candidate], str]:
    """The source a server's markers count as, the markers, and the detail stored with them.

    Markers on a server with an importer plugin are that database's copy; on one whose plugin list couldn't be read
    they may be, so they count as "none there" and are read again like an empty answer.
    """
    if found and owner.config.type in _IMPORTER_PLUGIN_SERVERS:
        readable, importer = _importer_plugin(ctx, owner)
        if not readable:
            return Source.SERVER_MARKERS, [], PLUGINS_UNKNOWN_DETAIL
        if importer:
            return Source.SERVER_MARKERS_IMPORTED, found, imported_detail(importer)
    return Source.SERVER_MARKERS, found, ""


def drop_older_reader_answer(
    ctx: PipelineContext, rec: FileRecord, server_id: str, detail: str = OURS_SHOWN_DETAIL
) -> bool:
    """Stop counting a Plex answer stored before answers were checked for markers made for an earlier file
    (``PLEX_CHECKED_SINCE``), once the server shows (or its item may show) our markers.

    Such an answer can't be read again to be checked, so, as when the reader can't read the server
    (``refresh_server_markers``), it goes: kept, a stale Plex marker would still confirm online times timed on another
    release. A checked answer stays as it was stored, whatever ``READER_VERSION`` is now: counted, flagged as made for
    an earlier file (``Candidate.stale``), or counted while Plex couldn't tell (``STALENESS_UNKNOWN_DETAIL``). It is
    recorded as today's reader's, so it isn't due, and its item looked up, on every run after a version bump.

    Args:
        ctx: The job's context.
        rec: The file.
        server_id: The Plex server.
        detail: Why, as stored with the empty answer.

    Returns:
        Whether the stored answer was replaced.
    """
    rows = server_rows(ctx, rec, server_id)
    if not rows:
        return False
    version = ctx.store.evidence_version(rec.id, rows[0].source, server_id)
    if version is not None and version >= PLEX_CHECKED_SINCE:
        if version != READER_VERSION:
            ctx.store.restamp_evidence_version(rec.id, rows[0].source, server_id, READER_VERSION)
        return False
    ctx.store.replace_evidence(
        rec.id,
        Source.SERVER_MARKERS,
        [],
        origin=server_id,
        detail=detail,
        version=READER_VERSION,
        also_replaces=SERVER_SOURCES - {Source.SERVER_MARKERS},
    )
    return True


def staleness_known_now(ctx: PipelineContext, rec: FileRecord, servers: ItemServers, owner: Owning) -> bool:
    """Whether Plex, which couldn't tell last time whether its stored markers were made for this file, can tell now.

    Then the answer is read again and stored flagged even on a run that needs no more evidence, so decide stops
    counting markers Plex now says were made for an earlier file.
    """
    if not any(r.detail == STALENESS_UNKNOWN_DETAIL for r in server_rows(ctx, rec, owner.config.id)):
        return False
    item_id = servers.item_id(owner)
    return bool(item_id) and plex_types_not_made_for_file(ctx, servers, owner, cast(str, item_id)) is not None


def server_rows(ctx: PipelineContext, rec: FileRecord, server_id: str) -> list[EvidenceRow]:
    return [r for r in ctx.store.evidence_rows(rec.id) if r.source in SERVER_SOURCES and r.origin == server_id]


_ASKED_AGAIN_DETAILS = frozenset(
    {UNUSABLE_SERVER_MARKERS_DETAIL, STALE_SERVER_MARKERS_DETAIL, STALENESS_UNKNOWN_DETAIL}
)


def server_markers_due(ctx: PipelineContext, rec: FileRecord, server_id: str, *, first_read_only: bool) -> bool:
    rows = server_rows(ctx, rec, server_id)
    if not rows or ctx.store.evidence_version(rec.id, rows[0].source, server_id) != READER_VERSION:
        return True
    if first_read_only:
        if not ctx.recheck_empty_server_markers:
            return False
        # Check servers: an empty answer is asked again on its backoff (RECHECK_AFTER), then no more.
        return ctx.store.server_recheck_due(rec.id, server_id, now=ctx.now(), after=RECHECK_AFTER)
    if any(r.detail in _ASKED_AGAIN_DETAILS for r in rows):
        # Unreadable, another cut, a Plex library hiding a type, markers made for an earlier file, or Plex couldn't tell
        # whether they were, last time: asked again on every run that still needs evidence.
        return True
    fetched = max(datetime.fromisoformat(r.fetched_at) for r in rows)
    if not all(r.type is None for r in rows) or ctx.now() - fetched <= EMPTY_SERVER_MARKERS_RETRY:
        return False
    if ctx.recheck_empty_server_markers:
        # Check servers keeps to its backoff for an empty answer it already read again.
        return ctx.store.server_recheck_due(rec.id, server_id, now=ctx.now(), after=RECHECK_AFTER)
    return True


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
                if report.state in _SETTINGS_ANSWERS:
                    return frozenset()
                if not report.ready:
                    return None
                return publisher.types_not_made_for_file(item_id)
        except Exception as exc:
            log_swallowed("DEBUG", "Couldn't ask {} which markers are stale: {!r}", cfg.name, exc, exc=exc)
            return None

    return servers.stale_types(owner, read)


def kept_own_applies(ctx: PipelineContext, cfg: ServerConfig, rec: FileRecord, store: MarkerStore) -> bool:
    """Whether a stored kept status still names this server: it keeps its own now and the last run published there."""
    if store.is_use_ours(rec.id):
        return False
    try:
        keeps = live_markers_settings(ctx, cfg).keeps_server_markers
    except Exception as exc:
        log_swallowed("WARNING", "Couldn't read the saved settings of {}: {!r}", cfg.name, exc, exc=exc)
        return False
    return keeps and store.get_publish_state(rec.id, cfg.id) is not None


def plex_pass_unknown(report: CapabilityReport) -> bool:
    return "plex_pass" in report.details and report.details["plex_pass"] is None


def _still_fresh(ctx: PipelineContext, cached: tuple[float, CapabilityReport] | None) -> bool:
    if cached is None:
        return False
    ttl = ctx.capability_ttl_s
    if plex_pass_unknown(cached[1]):
        ttl = min(ttl, PLEX_PASS_UNKNOWN_TTL_S)
    return time.monotonic() - cached[0] < ttl


def cached_capability(ctx: PipelineContext, cfg: ServerConfig, publisher: MarkerPublisher) -> CapabilityReport:
    """Per-server capability, cached for ``capability_ttl_s``; one fetch per server even when every check thread misses.

    An off or unconfirmed answer isn't cached: Plex reads it from the saved settings, and switching Intro & Credits
    back on must reach the job's next file, not one 5 minutes later. Nor is one that gave up on a busy database
    (``details["db_busy"]``), nor one that waits for a Plex database node that didn't answer or is still to be checked
    (``details["node_waits"]``), nor one this app refused to send to the node (``details["node_refused"]``: turned off,
    or its new id held until its key is typed again), which the Nodes page or the registry's next check lifts. A ready
    Plex whose Plex Pass didn't answer is reused for ``PLEX_PASS_UNKNOWN_TTL_S`` only.
    """
    report = capability_within(ctx, cfg, publisher, wait_s=None)
    assert report is not None  # waiting without a bound always gets the check
    return report


def capability_within(
    ctx: PipelineContext, cfg: ServerConfig, publisher: MarkerPublisher, *, wait_s: float | None
) -> CapabilityReport | None:
    """:func:`cached_capability`, waiting at most ``wait_s`` for another thread's check of the server to finish.

    That check may wait minutes for a busy Plex database, so a caller that must answer briefly (the read of which Plex
    markers were made for an earlier file) waits in slices that stop once the job is cancelled
    (``base.cancellable_waits``), and gets None when the wait runs out. ``wait_s`` None waits for it.
    """
    cached = ctx._capabilities.get(cfg.id)
    if _still_fresh(ctx, cached):
        return cast(tuple[float, CapabilityReport], cached)[1]
    with ctx._capability_guard:
        lock = ctx._capability_locks.setdefault(cfg.id, threading.Lock())
    if wait_s is None:
        lock.acquire()
    elif not _acquire_briefly(lock, wait_s):
        return None
    try:
        cached = ctx._capabilities.get(cfg.id)
        if _still_fresh(ctx, cached):
            return cast(tuple[float, CapabilityReport], cached)[1]
        report = publisher.capability()
        _note_node_without_part_length(ctx, cfg, report)
        if report.details.get("db_busy") or report.details.get("node_waits") or report.details.get("node_refused"):
            # A database busy just now, or a Plex database node a check or the Nodes page may clear seconds from now,
            # says nothing about the job's next file, which asks again.
            ctx._capabilities.pop(cfg.id, None)
        elif report.state not in _SETTINGS_ANSWERS:
            ctx._capabilities[cfg.id] = (time.monotonic(), report)
        return report
    finally:
        lock.release()


def _note_node_without_part_length(ctx: PipelineContext, cfg: ServerConfig, report: CapabilityReport) -> None:
    """Say once per job per server that its Plex database node is too old to send Plex's part length.

    The publish still succeeds; only the clamp to a cut-short file's playable part is missing. Not an error.
    """
    agent = report.details.get("agent")
    version = agent.get("version") if isinstance(agent, dict) else ""
    if not (report.ready and version and agent_older_than(version, PART_LENGTH_AGENT_VERSION)):
        return
    with ctx._budget_lock:
        first = cfg.id not in ctx._old_node_warned
        ctx._old_node_warned.add(cfg.id)
    if first:
        logger.info(
            "Update the Plex database node to {} so markers stay inside the part of a cut-short file that plays.",
            PART_LENGTH_AGENT_VERSION,
        )


def _acquire_briefly(lock: threading.Lock, wait_s: float) -> bool:
    """Take ``lock`` within ``wait_s``, giving up early once this thread's job is cancelled (``wait_cancelled``)."""
    deadline = time.monotonic() + wait_s
    while not wait_cancelled():
        left = deadline - time.monotonic()
        if left <= 0:
            return False
        if lock.acquire(timeout=min(WAIT_SLICE_S, left)):
            return True
    return False


def identity_changed(rec: FileRecord) -> bool:
    """Whether the file on disk is no longer the one this record describes (path + size + mtime).

    Args:
        rec: The stored file record.

    Returns:
        True when the file was replaced or is gone, so nothing stored about it can be trusted.
    """
    return disk_identity(rec.canonical_path) != (rec.size, rec.mtime_ns)


def live_markers_settings(ctx: PipelineContext, cfg: ServerConfig) -> ServerMarkersSettings:
    live = ctx.live_config(cfg.id)
    if live is None or not live.enabled:
        return load_server(None, cfg.type.value)
    return load_server(live.markers, live.type.value)
