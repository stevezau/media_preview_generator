"""Writing a file's markers to each server that owns it."""

from __future__ import annotations

import time
from collections.abc import Callable
from contextlib import ExitStack
from dataclasses import replace
from typing import Any

from loguru import logger

from ..config.paths import is_path_excluded
from ..job_kinds import PRIORITY_LOW
from ..marker_types import Marker, MarkerType
from ..plex_db.errors import (
    LEGACY_NEXT_RUN,
    NEXT_RUN,
    RETRY_AT_END,
    RETRY_SOON,
    AgentUnreachableError,
    Capability,
    DatabaseBusyError,
    ItemNotFoundError,
    PublishError,
)
from ..plex_db.locks import WAIT_CANCELLED, WORKER_BUSY_TIMEOUT_S, wait_cancelled
from ..plex_db.plan import Shown
from ..processing.types import ProcessableItem
from ..servers.base import ServerConfig, ServerType
from ..utils import log_swallowed
from .audio.fingerprint import ChromaprintState
from .credits.textdet_helper import TextDetState
from .job_log import RunNotes
from .locks import KeyedLocks as _KeyedLocks
from .outcomes import (
    LOOKUP_FAILED,
    NOT_IN_LIBRARY,
    PLEX_DB_BUSY,
    PLEX_DB_NODE_AWAY,
    PLEX_PASS_UNKNOWN,
    READ_BACK_FAILED,
    REPLACED_OWN,
    STATE_BY_STATUS,
    ServerStatus,
    is_kept_own,
    kept_note,
    replaced_own_note,
    replaced_stale_note,
    with_kept_note,
    with_sentence,
)
from .ownership import marker_matches
from .pipeline_context import PipelineContext, live_server_config
from .pipeline_facts import (
    Owning,
    capability_within,
    file_limits,
    identity_changed,
    item_record_for,
    kept_own_applies,
    live_markers_settings,
    markers_for_path,
    matching_owners,
    no_phase,
    owners_of_item,
    plex_pass_unknown,
    publisher_row,
)
from .pipeline_item import PATH_LOCKS, FileReplacedError, ItemBusyError, ItemServers
from .publishers.base import SERVER_MARKERS_OFF, MarkerPublisher, PublishResult, same_times
from .publishers.factory import publisher_for
from .settings import get_global_settings, load_server
from .store import MarkerStore, get_marker_store
from .store_rows import FileRecord, ItemPublishStateRow

# The Inspector editor's publish (``publish_now``) runs inside a web request on one of eight gunicorn threads, so it is
# bounded. Each server's own HTTP calls are capped by ``ServerConfig.timeout``, which the route shortens
# to this.
PUBLISH_NOW_SERVER_TIMEOUT_S = 8
# Plex waits on locks, not on HTTP, so its own bound is separate: ``plex_db.locks.BUSY_TIMEOUT_S`` is a job's
# 120 s wait, which alone outlasts the gate below. The publish-now path gives the database locks the same bound the
# servers' HTTP calls get, so one busy Plex can't hold a web thread for minutes.
PUBLISH_NOW_DB_WAIT_S = float(PUBLISH_NOW_SERVER_TIMEOUT_S)
# A START GATE, not a cancellation: a server the fan-out hasn't STARTED by then isn't started at all. It stops one
# unreachable server from multiplying into one wait per server; it cannot cut a server's call short once it began.
PUBLISH_NOW_DEADLINE_S = 25.0
# How long it waits for a job that is running the same file. A run can take minutes, so it gives up almost at once.
PUBLISH_NOW_LOCK_WAIT_S = 2.0
PUBLISH_DEADLINE_MESSAGE = "Couldn't publish to this server in time; the next Intro & Credits job publishes it"
# Not "that run publishes it": a job that already read the markers publishes the pre-save answer, and the run after
# it puts the user's marker there (the file's publish basis no longer matches, so it is written again).
PUBLISH_BUSY_MESSAGE = "Intro & Credits is running for this file; the next job publishes your marker"
ITEM_WAIT_CANCELLED = "Stopped waiting to publish this item: the job was cancelled"
# Versions of one Plex item run on different threads under different path locks. Each publish reads what is ours on
# the item, writes, and records the result; another version's publish in between would leave that record wrong and
# our markers on the item untracked.
_ITEM_LOCKS = _KeyedLocks()


def _one_version_shows_other_times(cfg: ServerConfig, item_row: ItemPublishStateRow, wanted: list[Marker]) -> bool:
    """Whether a one-version Plex item holds times of ours other than decided for a type both have.

    A one-version item holds other times when Plex's own length of a cut-short file cut a marker short
    (``publishers.plex_db``): sending it again is what restores the full marker once Plex measures the file again. So
    does an item written before 2026-09-25, which kept its earlier times when a decision moved by under
    ``VERSION_AGREEMENT_MS``. Neither changes the decision, so the publish basis still matches and only this sends it
    again.
    """
    if cfg.type is not ServerType.PLEX or item_row.item_files is None or len(item_row.item_files) != 1:
        return False
    for mtype in {m.type for m in item_row.markers}:
        decided = [m for m in wanted if m.type is mtype]
        if decided and not same_times([m for m in item_row.markers if m.type is mtype], decided):
            return True
    return False


def _previous_on_item(item_row: ItemPublishStateRow | None, publisher: MarkerPublisher) -> list[Marker] | None:
    """What this app last left on the server item, from any file (None = unknown).

    Plex serves one set per item across its versions, so this is the item's record, not the file's. It is still exact
    after a write that changed nothing. The Jellyfin plugin may have stored data before its error, and a Plex database
    node's answer can be lost after it wrote: then it is unknown, and a publisher clears what it can prove is ours.
    """
    if item_row is None:
        return []
    if item_row.status == "failed" and not publisher.atomic_writes:
        return None
    return list(item_row.markers)


def _consent_problem(ctx: PipelineContext, cfg: ServerConfig, path: str) -> str | None:
    """Why the saved settings no longer allow writing this file to this server, or None when they do.

    A Plex block whose database-write confirmation was cleared loads as off.
    """
    live = ctx.live_config(cfg.id)
    if live is None:
        return "This server was removed"
    if not live.enabled:
        return "This server is turned off on the Servers page"
    if not load_server(live.markers, live.type.value).enabled:
        return SERVER_MARKERS_OFF
    if live.exclude_paths and is_path_excluded(path, live.exclude_paths):
        return "This file is excluded on this server"
    if not marker_matches(path, [live]):
        return "This library isn't selected for Intro & Credits on this server"
    return None


def _shown_on_server(
    publisher: MarkerPublisher,
    cfg: ServerConfig,
    item_id: str,
    ours: list[Marker],
    kept_types: frozenset[MarkerType],
    item_files: tuple[str, ...] | None,
) -> Shown | None:
    """What the server shows of ``ours`` (and of the types it keeps as its own, and of the item's versions) now.

    Returns:
        None when it couldn't be read.
    """
    try:
        return publisher.shows(item_id, ours, kept_types=kept_types, item_files=item_files)
    except Exception as exc:
        # A transient read problem mustn't fail or rewrite a file whose records say it is up to date.
        log_swallowed(
            "DEBUG", "Couldn't read back the markers on {} for item {}: {!r}", cfg.name, item_id, exc, exc=exc
        )
        return None


def _busy_wording(ctx: PipelineContext, message: str, path: str) -> str:
    """A busy database's message for a file's row: "this job tries again ..." only where the job does queue the file's
    retry (``PipelineContext.promise_busy_retry``), its own "trying again on the next job" otherwise."""
    if not ctx.promise_busy_retry(path):
        return message
    then = RETRY_SOON if ctx.busy_holds_left(path) else RETRY_AT_END
    return message.replace(NEXT_RUN, then).replace(LEGACY_NEXT_RUN, then)


def _record_not_written(
    store: MarkerStore,
    rec: FileRecord,
    cfg: ServerConfig,
    status: ServerStatus,
    message: str,
    *,
    name: str = "",
    item_id: str | None = None,
    reason_code: str | None = None,
) -> dict:
    """Record that a file's markers weren't sent to a server this time, so the next run sends them.

    Args:
        store: markers.db.
        rec: The file.
        cfg: The server.
        status: The row's status.
        message: Why nothing was sent.
        name: The publisher's name, when one was built.
        item_id: The server's item, when known; else the file keeps the one it was last on.
        reason_code: The row's reason code.

    Returns:
        The server's row.
    """
    last = store.get_publish_state(rec.id, cfg.id)
    store.clear_publish_basis(rec.id, cfg.id)
    store.set_publish_state(
        rec.id,
        cfg.id,
        item_id=item_id or (last.item_id if last else None),
        markers=None,
        status=STATE_BY_STATUS[status],
        message=message,
    )
    return publisher_row(cfg, name, status, message, rec.canonical_path, reason_code=reason_code)


def publish_to(
    owner: Owning,
    rec: FileRecord,
    markers: dict[MarkerType, tuple[Marker, ...]],
    servers: ItemServers,
    ctx: PipelineContext,
    phase: Callable[[str], None],
    *,
    kept_own: frozenset[MarkerType] = frozenset(),
    brief_db_wait: bool = False,
    notes: RunNotes | None = None,
    cancellable: bool = False,
) -> dict:
    """Send a file's decided markers to one server and record the result (``_ServerPublish``).

    Args:
        owner: The server and its client.
        rec: The file.
        markers: The file's stored markers by type.
        servers: The file's item ids on its servers.
        ctx: The job's context.
        phase: Told what the run is doing.
        kept_own: Types left undecided while every server keeps its own and shows one. The row's wording names them,
            and the file is recorded on its item even with nothing to send; what is sent is exactly what an undecided
            type sends.
        brief_db_wait: A worker, or a held file's rerun with holds left, whose job retries a busy write waits for
            Plex's database only ``plex_db.locks.WORKER_BUSY_TIMEOUT_S`` (the retry comes a few minutes later), also
            for another thread's check of it.
        notes: So the job log's "Sent to" line can say "our last sent" (``RunNotes.sent_before``); None: unknown, the
            manual "publish now" path logs nothing.
        cancellable: The caller's job can be cancelled (``cancellable_waits``), which ends the wait for the item's
            lock.

    Returns:
        The server's row.

    Raises:
        FileReplacedError: The file changed on disk before it was written.
    """
    return _ServerPublish(
        owner,
        rec,
        markers,
        servers,
        ctx,
        phase,
        kept_own=kept_own,
        brief_db_wait=brief_db_wait,
        notes=notes,
        cancellable=cancellable,
    ).run()


class _ServerPublish:
    """One file's publish to one server (``publish_to`` documents the arguments): check the server takes markers, find
    the item, and under the item's lock decide whether it needs a write, write and record."""

    # Set by ``_check_server``, ``run`` and ``_read_records``.
    publisher: MarkerPublisher
    item_id: str
    wanted: list[Marker]
    decided_hash: str
    basis: tuple[str, int] | None
    own_previous: list[Marker] | None
    attempted_item: str
    # The types locked for this send only ("use ours"); None when the send keeps their real lock state.
    locked_types: frozenset[MarkerType] | None

    def __init__(
        self,
        owner: Owning,
        rec: FileRecord,
        markers: dict[MarkerType, tuple[Marker, ...]],
        servers: ItemServers,
        ctx: PipelineContext,
        phase: Callable[[str], None],
        *,
        kept_own: frozenset[MarkerType],
        brief_db_wait: bool,
        notes: RunNotes | None,
        cancellable: bool,
    ) -> None:
        self.owner = owner
        self.rec = rec
        self.servers = servers
        self.ctx = ctx
        self.phase = phase
        self.kept_own = kept_own
        self.brief_db_wait = brief_db_wait
        self.notes = notes
        self.cancellable = cancellable
        self.cfg = cfg = owner.config
        self.path = rec.canonical_path
        self.vendor = cfg.type.value.capitalize()
        self.db_timeout_s = ctx.db_timeout_s
        if self.db_timeout_s is None and brief_db_wait:
            self.db_timeout_s = WORKER_BUSY_TIMEOUT_S
        self.store = store = ctx.store
        if store.is_use_ours(rec.id):
            # A lock already beats "Keep Plex's" / "Keep Emby's" in every publisher, so the file's markers go out as
            # locked copies. The stored ones stay unlocked: this is a choice about sending, not a user's edit.
            # Only the publisher is sent them: what is recorded of the send keeps the markers' real lock state.
            self.locked_types = frozenset(mtype for mtype, spans in markers.items() if any(m.locked for m in spans))
            markers = {mtype: tuple(replace(m, locked=True) for m in spans) for mtype, spans in markers.items()}
        else:
            self.locked_types = None
        self.markers = markers
        self.publisher_name = ""  # until ``_check_server`` builds the publisher
        self.last = store.get_publish_state(rec.id, cfg.id)

    def run(self) -> dict:
        refused = self._check_server()
        if refused is not None:
            return refused
        item_id = self.servers.item_id(self.owner)
        if not item_id:
            why = self.servers.lookup_error(self.owner)
            if why is not None:
                message = f"Couldn't ask {self.vendor} for this file: {why}"
                return self._not_written(ServerStatus.WAITING, message, reason_code=LOOKUP_FAILED)
            message = "Not in this server's library yet"
            return self._not_written(ServerStatus.WAITING, message, reason_code=NOT_IN_LIBRARY)
        self.item_id = item_id
        self._read_records()
        return self._under_item_lock()

    def _not_written(
        self, status: ServerStatus, message: str, *, item_id: str | None = None, reason_code: str | None = None
    ) -> dict:
        return _record_not_written(
            self.store,
            self.rec,
            self.cfg,
            status,
            message,
            name=self.publisher_name,
            item_id=item_id,
            reason_code=reason_code,
        )

    def _check_server(self) -> dict | None:
        """Build the publisher and check the server can take markers now.

        Returns:
            None to go on, else the server's row saying why nothing was sent.
        """
        ctx, cfg, path, store = self.ctx, self.cfg, self.path, self.store
        owner, brief_db_wait, db_timeout_s = self.owner, self.brief_db_wait, self.db_timeout_s
        publisher = publisher_for(
            owner.server,
            cfg,
            sibling_markers=lambda p: markers_for_path(store, p),
            item_record=lambda other: item_record_for(store, cfg.id, other),
            settings_provider=lambda: live_markers_settings(ctx, cfg),
            ui_details=False,  # Plex's own detection settings are for the Edit dialog: one more Plex request per check
            db_timeout_s=db_timeout_s,
        )
        self.publisher, self.publisher_name = publisher, publisher.name
        # Another thread's check of the same Plex server can itself wait minutes for its busy database.
        capability_wait_s = db_timeout_s if brief_db_wait and cfg.type is ServerType.PLEX else None
        try:
            report = capability_within(ctx, cfg, publisher, wait_s=capability_wait_s)
        except Exception as exc:
            log_swallowed("WARNING", "Couldn't check whether {} can receive markers: {!r}", cfg.name, exc, exc=exc)
            message = f"Couldn't check this server: {type(exc).__name__}"
            return self._not_written(ServerStatus.FAILED, message)
        if report is None:
            if wait_cancelled():
                return self._not_written(ServerStatus.FAILED, WAIT_CANCELLED)
            message = _busy_wording(
                ctx, f"Another Intro & Credits task is still checking this Plex server; {NEXT_RUN}", path
            )
            return self._not_written(ServerStatus.FAILED, message, reason_code=PLEX_DB_BUSY)
        if report.details.get("db_busy"):
            # The check gave up on a busy database: the file fails as a busy write does, and the job retries it.
            return self._not_written(
                ServerStatus.FAILED,
                _busy_wording(ctx, report.message, path),
                reason_code=PLEX_DB_BUSY,
            )
        if report.details.get("node_waits"):
            return self._not_written(ServerStatus.WAITING, report.message, reason_code=PLEX_DB_NODE_AWAY)
        if not report.ready:
            return self._not_written(ServerStatus.SKIPPED, report.message or report.state.value)
        if plex_pass_unknown(report):
            # Plex serves no markers without a Pass. Usually Plex is restarting: a file a few seconds later
            # asks again and the job retries this one.
            return self._not_written(
                ServerStatus.WAITING,
                "Can't reach Plex to confirm Plex Pass",
                reason_code=PLEX_PASS_UNKNOWN,
            )
        return None

    def _read_records(self) -> None:
        """What is sent, what this file last sent here and the item that sending it is recorded against."""
        cfg, rec, last, item_id, publisher = self.cfg, self.rec, self.last, self.item_id, self.publisher
        if self.notes is not None:
            # A row's own ``markers`` field is trustworthy as what the server was last sent whenever it's non-empty (a
            # WAITING row can still store ``published=ours``; a FAILED row keeps the last WRITTEN set, per
            # ``_record_not_written``: "rows that don't know the item keep the last one") or when the status really is
            # ``written`` (which can itself carry an empty tuple -- markers we deliberately cleared, still a known
            # answer). A merge or split can move the file to a different item since that row was stored, whose markers
            # we've never sent.
            known = last is not None and last.item_id == item_id and (last.status == "written" or last.markers)
            self.notes.sent_before[cfg.id] = tuple(last.markers) if last is not None and known else None

        self.wanted = publisher.project([m for spans in self.markers.values() for m in spans])
        self.decided_hash = MarkerStore.markers_hash(self.wanted)
        self.basis = self.store.get_publish_basis(rec.id, cfg.id)
        # After a merge or split the file's part still carries what it published on its old item.
        moved = last is not None and last.item_id is not None and last.item_id != item_id and bool(last.markers)
        self.own_previous = list(last.markers) if last is not None and moved else None
        # Until the write lands, the old item is where this file's markers are: a failed attempt keeps pointing there
        # so the next run offers them again.
        self.attempted_item = (last.item_id if last is not None and moved else None) or item_id

    def _unchanged(self, item_version: int) -> bool:
        # Neither this file's decided set nor the item changed since this file last published there: another
        # version's publish (or failure) on the same Plex item changes the item row's version, and this file's own
        # failed attempts clear its basis.
        return (
            self.last is not None
            and self.last.item_id == self.item_id
            and self.last.status == "written"
            and self.basis == (self.decided_hash, item_version)
        )

    def _shown_differently(self, ours: list[Marker]) -> str:
        # How the server shows some of ours other than decided (Emby: credits that end before the file does).
        return self.publisher.projection_note(ours, duration_ms=self.rec.duration_ms)

    def _up_to_date(self, kept_types: frozenset[MarkerType]) -> dict:
        kept = kept_note(kept_types, self.wanted, self.vendor, not_decided=self.kept_own)
        message = with_kept_note("", kept) or "Up to date"
        shown = self._shown_differently([m for m in self.wanted if m.type not in kept_types])
        message = with_kept_note(message, shown)
        return publisher_row(
            self.cfg, self.publisher.name, ServerStatus.UP_TO_DATE, message, self.path, kept_types=kept_types
        )

    def _under_item_lock(self) -> dict:
        """Hold the item's lock from reading what is ours on it until the result is recorded (lock order: see
        ``KeyedLocks``). Items one write covers together (``items_sharing_files``) are all held, taken in sorted order
        so two publishes can't each wait for the other's."""
        ctx, cfg = self.ctx, self.cfg
        # The holder writes under this lock and may sit out its own database wait there, so waiting for it is bounded
        # like that wait. A worker's brief wait ends it for Plex only: just a busy Plex write is retried by the job.
        item_wait_s = self.db_timeout_s if cfg.type is ServerType.PLEX else ctx.db_timeout_s
        give_up_at = None if item_wait_s is None else time.monotonic() + item_wait_s

        def _stop_waiting() -> None:
            if wait_cancelled() or (give_up_at is not None and time.monotonic() >= give_up_at):
                raise ItemBusyError

        # Nothing ends the wait of a run that can't be cancelled and has no database bound.
        while_waiting = _stop_waiting if self.cancellable or give_up_at is not None else None
        try:
            with ExitStack() as held:
                for item_id in sorted({self.item_id, *self.publisher.items_sharing_files(self.item_id)}):
                    held.enter_context(_ITEM_LOCKS.hold((cfg.id, item_id), while_waiting=while_waiting))
                return self._publish_item()
        except ItemBusyError:
            if wait_cancelled():
                return self._not_written(ServerStatus.FAILED, ITEM_WAIT_CANCELLED)
            message = f"Another Intro & Credits task is still publishing this item; {NEXT_RUN}"
            busy = None
            if cfg.type is ServerType.PLEX:
                message, busy = _busy_wording(ctx, message, self.path), PLEX_DB_BUSY
            return self._not_written(ServerStatus.FAILED, message, item_id=self.attempted_item, reason_code=busy)

    def _publish_item(self) -> dict:
        ctx, cfg, path = self.ctx, self.cfg, self.path
        # The job's registry is a snapshot: switching Intro & Credits (or the server, or a library) off must stop
        # a running or paused job's very next write.
        try:
            refused = _consent_problem(ctx, cfg, path)
        except Exception as exc:
            log_swallowed("WARNING", "Couldn't read the saved settings of {}: {!r}", cfg.name, exc, exc=exc)
            ctx._capabilities.pop(cfg.id, None)
            message = f"Couldn't read this server's saved settings ({type(exc).__name__})"
            return self._not_written(ServerStatus.FAILED, message)
        if refused:
            ctx._capabilities.pop(cfg.id, None)
            return self._not_written(ServerStatus.SKIPPED, refused)
        item_row = self.store.get_item_publish_state(cfg.id, self.item_id)
        # A forced re-detect and a waiting row always look at the item again: a version may have been added (never
        # decided) or removed without this file's decision or the item row changing.
        if not ctx.force and item_row is not None and self._unchanged(item_row.version):
            reason = self._why_send_again(item_row)
            if isinstance(reason, dict):
                return reason
            logger.info("{} item {}: {}; publishing again", cfg.name, self.item_id, reason)
        return self._send(item_row)

    def _why_send_again(self, item_row: ItemPublishStateRow) -> str | dict:
        """Read back an item whose records say it is up to date.

        Returns:
            Why it is written again, else the up-to-date row.
        """
        ctx, cfg, publisher, item_id, wanted = self.ctx, self.cfg, self.publisher, self.item_id, self.wanted
        # Our records can't see the server: its own detection, or a rescan of the file, can drop or replace ours.
        # Whether a type is kept as the server's own (Keep Plex's) is the publisher's call, so any difference
        # goes through its write; so does a kept type once the server is set to restore ours.
        reason: str
        if not item_row.markers and not item_row.kept_types:
            return self._up_to_date(item_row.kept_types)  # nothing of ours there to look for
        if _one_version_shows_other_times(cfg, item_row, wanted):
            reason = "it shows other times than decided"
        else:
            shown = _shown_on_server(
                publisher, cfg, item_id, list(item_row.markers), item_row.kept_types, item_row.item_files
            )
            if shown is None:
                return {**self._up_to_date(item_row.kept_types), READ_BACK_FAILED: True}
            # A kept type goes back to ours once the server is set to use ours — and once the user locks it, since
            # a marker the user adjusted or locked wins over "Keep Plex's" / "Keep Emby's".
            # A lock alone doesn't change the decided times, so without this the unchanged test above would leave
            # the server showing its own markers for a type the user just took over.
            # The other episodes of a multi-episode file have their own kept types, and only this file runs.
            kept = item_row.kept_types | publisher.sibling_kept_types(item_id)
            released = bool(kept) and (
                not live_markers_settings(ctx, cfg).keeps_server_markers
                or bool(kept & {m.type for m in wanted if m.locked})
            )
            if shown is Shown.OURS and not released:
                return self._up_to_date(item_row.kept_types)
            reasons = {
                Shown.OURS: "set to restore this app's markers",
                Shown.VERSIONS_CHANGED: "the item's versions changed since last run",
                Shown.GONE: "the server no longer has this item",
            }
            reason = reasons.get(shown, f"markers {shown.value} since last run")
        return reason

    def _send(self, item_row: ItemPublishStateRow | None) -> dict:
        """Write the item (when there is anything to send or record) and record the result."""
        ctx, cfg, rec, path, store = self.ctx, self.cfg, self.rec, self.path, self.store
        publisher, item_id, wanted, markers = self.publisher, self.item_id, self.wanted, self.markers
        own_previous, kept_own, phase = self.own_previous, self.kept_own, self.phase
        attempted_item = self.attempted_item
        previous = _previous_on_item(item_row, publisher)
        # A kept type is released by the write alone: Emby's plugin still stores ours for it out of sight, and a Plex
        # record left holding one would be read back as drift on every Check servers run. Plex sends nothing then.
        holds_kept = item_row is not None and bool(item_row.kept_types)
        # A type left to the server's own marker goes through the write too, which sends nothing (no markers, nothing
        # of ours before) but records the file on its item, so Check servers reads the server's own marker back.
        nothing_to_send = not wanted and previous == [] and own_previous is None and not holds_kept
        if nothing_to_send and not kept_own:
            message = "This server can't show the markers found for this file" if markers else "No markers found"
            return publisher_row(cfg, publisher.name, ServerStatus.NONE, message, path)

        if identity_changed(rec):
            raise FileReplacedError(path)
        phase(f"Publishing to {cfg.name}…")
        try:
            result = publisher.write(
                item_id,
                wanted,
                previous=previous,
                own_previous=own_previous,
                duration_ms=rec.duration_ms,
                canonical_path=path,
                kept_types=item_row.kept_types if item_row is not None else frozenset(),
                limits=file_limits(rec),
            )
        except ItemNotFoundError as exc:
            return self._not_written(
                ServerStatus.WAITING,
                str(exc),
                item_id=attempted_item,
                reason_code=NOT_IN_LIBRARY,
            )
        except PublishError as exc:
            if exc.state not in (None, Capability.READY):
                # The server stopped being able to take markers (DB moved, Plex down, schema changed): check it again.
                # Per-item failures carry no state and say nothing about the server.
                ctx._capabilities.pop(cfg.id, None)
            unchanged = publisher.atomic_writes or exc.nothing_written
            store.set_item_publish_state(cfg.id, item_id, None, "not_written" if unchanged else "failed")
            if isinstance(exc, AgentUnreachableError):
                return self._not_written(
                    ServerStatus.WAITING, str(exc), item_id=attempted_item, reason_code=PLEX_DB_NODE_AWAY
                )
            # A database locked past the wait is usually free again within minutes: the job retries the file, and
            # only then does the row say so.
            busy = PLEX_DB_BUSY if isinstance(exc, DatabaseBusyError) else None
            message = _busy_wording(ctx, str(exc), path) if busy else str(exc)
            return self._not_written(ServerStatus.FAILED, message, item_id=attempted_item, reason_code=busy)
        except Exception as exc:
            logger.exception("Publishing markers to {} failed for {}", cfg.name, path)
            store.set_item_publish_state(cfg.id, item_id, None, "failed")
            message = f"{type(exc).__name__}: {exc}"
            return self._not_written(ServerStatus.FAILED, message, item_id=attempted_item)

        return self._record(item_row, result, nothing_to_send=nothing_to_send)

    def _record(self, item_row: ItemPublishStateRow | None, result: PublishResult, *, nothing_to_send: bool) -> dict:
        """Record a write that went through, and build its row."""
        cfg, rec, store, publisher = self.cfg, self.rec, self.store, self.publisher
        item_id, wanted, vendor = self.item_id, self.wanted, self.vendor
        ours = sorted(result.ours, key=lambda m: (m.start_ms, m.type.value))
        if self.locked_types is not None:
            # The use-ours locking was for this send only: recorded as locked, the copies would read back as the user's
            # lock (``previous``, and the removal of a server's own row of that type).
            ours = [m if m.type in self.locked_types else replace(m, locked=False) for m in ours]
        changed, kept, replaced_own = result.changed, result.kept_types, result.replaced_own
        if nothing_to_send and item_row is not None and item_row.status != "written":
            # Nothing was sent: another version's failed write stays on record for its retry (files_of_failed_items).
            version = item_row.version
        else:
            version = store.set_item_publish_state(
                cfg.id, item_id, ours, "written", kept_types=kept, item_files=result.item_files
            )
            # The other episodes of a multi-episode file were written with it: each keeps its own record, read back and
            # passed to the next write like the item's.
            for other, (other_ours, other_kept) in result.siblings.items():
                store.set_item_publish_state(
                    cfg.id,
                    other,
                    sorted(other_ours, key=lambda m: (m.start_ms, m.type.value)),
                    "written",
                    kept_types=other_kept,
                    item_files=result.item_files,
                )
        if not changed and self._unchanged(version):
            return self._up_to_date(kept)  # a forced run whose write changed nothing
        store.set_publish_basis(rec.id, cfg.id, decided_hash=self.decided_hash, item_version=version)
        note = with_kept_note(kept_note(kept, wanted, vendor, not_decided=self.kept_own), self._shown_differently(ours))
        # Ours replaced markers the server keeps: the user's lock, or the server's markers were made for an earlier
        # file.
        override = with_sentence(
            replaced_own_note(replaced_own, vendor),
            replaced_stale_note(result.replaced_stale, vendor),
        )

        if ours:
            message = f"{len(ours)} marker(s)"
        else:
            message = "Cleared this app's markers from this server" if changed or not note else ""
        message = with_sentence(with_kept_note(message, note), override)
        store.set_publish_state(
            rec.id,
            cfg.id,
            item_id=item_id,
            markers=ours,
            status=STATE_BY_STATUS[ServerStatus.WRITTEN],
            message=message,
        )
        written = publisher_row(cfg, publisher.name, ServerStatus.WRITTEN, message, self.path, kept_types=kept)
        # Recorded either way, but only a write that changed the server says so: it already showed this.
        if not changed:
            return self._up_to_date(kept)
        # The user's lock took the server's own markers off it although the server keeps its own: the row names the
        # types so the Inspector and the editor can say which servers that happened on.
        if replaced_own:
            written[REPLACED_OWN] = [t.value for t in MarkerType if t in replaced_own]
        return written


class FileNotAnalysedError(Exception):
    """The file has no stored duration, so nothing can be published for it yet (it was never detected)."""


class FileChangedError(Exception):
    """The file on disk is no longer the one markers.db describes."""


def publish_now(
    canonical_path: str,
    *,
    registry: Any,
    live_config: Callable[[str], ServerConfig | None] = live_server_config,
    deadline_s: float = PUBLISH_NOW_DEADLINE_S,
    lock_wait_s: float = PUBLISH_NOW_LOCK_WAIT_S,
    clock: Callable[[], float] = time.monotonic,
) -> list[dict]:
    """Publish a file's stored markers to every owning server once, inside one bounded web request.

    This is the Inspector editor's publish, not a job: it takes no worker slot, queues nothing and starts no thread,
    and every server it reaches goes through the same ``publish_to`` a job uses — the same ``previous``,
    ``duration_ms``, ``canonical_path``, ``own_previous`` and ``kept_types`` arguments, the same ``publish_state`` rows
    and the same messages (types the last run left to the servers' own markers read from its stored decisions), so
    Check servers can't tell the two apart.

    The bound has two halves. Each of a server's own calls is capped by its ``ServerConfig.timeout`` (HTTP), which the
    caller shortens for this path, or by ``PUBLISH_NOW_DB_WAIT_S`` (Plex's database locks) — **per call**, so a Plex
    leg that checks the server and then writes can spend that wait several times over (a wait for another publish of
    the same server item is bounded by ``PUBLISH_NOW_DB_WAIT_S`` too). On top of that, ``deadline_s``
    is a start gate: a server the fan-out hasn't started by then isn't started at all, its row says so and its publish
    basis is cleared, so the next run publishes it. So N slow servers can't multiply, and one server already under way
    runs to a small multiple of the shortened wait instead of a small multiple of ``plex_db.locks.BUSY_TIMEOUT_S``.

    Args:
        canonical_path: Local path of the file (already validated by the caller).
        registry: A ``ServerRegistry``, ideally built with shortened per-server timeouts.
        live_config: A server's saved config right now; consent is read from it before every write, as in a job.
        deadline_s: Seconds the whole fan-out may take before the servers left are reported instead of contacted.
        lock_wait_s: Seconds to wait for a job that is running this file right now.
        clock: Monotonic clock (tests pass a fake).

    Returns:
        One row per owning server, in registry order, in the job's ``publisher_rows`` shape. Servers with Intro &
        Credits off are included, as ``markers_skipped`` rows saying why.

    Raises:
        FileNotAnalysedError: The file isn't in markers.db, or its duration was never read.
        FileChangedError: The file on disk changed since it was analysed.
    """
    store = get_marker_store()
    rec = store.get_file(canonical_path)
    if rec is None or not rec.duration_ms:
        raise FileNotAnalysedError(canonical_path)
    if identity_changed(rec):
        raise FileChangedError(canonical_path)
    ctx = PipelineContext(
        registry=registry,
        config=None,  # only build_context's detector checks read it; this path runs no detector
        settings=get_global_settings(),
        store=store,
        priority=lambda: PRIORITY_LOW,
        ffprobe="",  # nothing here probes: the file was probed by the run that stored its duration
        clients={},
        local_detectors=(),
        chromaprint=ChromaprintState.ABSENT,
        credits_text=TextDetState.ABSENT,
        live_config=live_config,
        db_timeout_s=PUBLISH_NOW_DB_WAIT_S,
    )
    item = ProcessableItem(canonical_path=canonical_path, server_id="", item_id_by_server={})
    owning = owners_of_item(item, ctx)
    marker_owners = matching_owners(owning, canonical_path)
    owner_ids = {owner.config.id for owner in marker_owners}
    servers = ItemServers(item, marker_owners)
    markers = store.get_markers(rec.id)
    decisions = store.get_decisions(rec.id)
    # The types the file's last run left to the servers' own markers, so the rows say so as that run's did.
    kept_own = frozenset(mtype for mtype, d in decisions.items() if is_kept_own(d.status, d.rule))
    stop_at = clock() + deadline_s

    rows = []
    # A job already running this file decided from the evidence as it was before the save, so letting the two publish
    # at once could leave the user's edit on markers.db and the old answer on the servers. Waiting for the whole run
    # would block a web thread for minutes, so the request gives up quickly and leaves the publish to the next run.
    with PATH_LOCKS.try_hold(canonical_path, lock_wait_s) as taken:
        for owner in owning:
            cfg = owner.config
            if cfg.id not in owner_ids:
                try:
                    refused = _consent_problem(ctx, cfg, canonical_path)
                except Exception as exc:
                    log_swallowed("WARNING", "Couldn't read the saved settings of {}: {!r}", cfg.name, exc, exc=exc)
                    refused = f"Couldn't read this server's saved settings ({type(exc).__name__})"
                rows.append(publisher_row(cfg, "", ServerStatus.SKIPPED, refused or SERVER_MARKERS_OFF, canonical_path))
                continue
            if not taken:
                rows.append(_record_not_written(store, rec, cfg, ServerStatus.WAITING, PUBLISH_BUSY_MESSAGE))
                continue
            if clock() >= stop_at:
                rows.append(_record_not_written(store, rec, cfg, ServerStatus.FAILED, PUBLISH_DEADLINE_MESSAGE))
                continue
            try:
                # Only a server that still keeps its own and took the last run's rows: one switched to Use ours or
                # added since gets what an undecided type gets.
                left = kept_own if kept_own_applies(ctx, cfg, rec, store) else frozenset()
                rows.append(publish_to(owner, rec, markers, servers, ctx, no_phase, kept_own=left))
            except FileReplacedError:
                message = "The file changed while it was being published"
                rows.append(_record_not_written(store, rec, cfg, ServerStatus.FAILED, message))
            except Exception as exc:
                logger.exception("Publishing the user's markers to {} failed for {}", cfg.name, canonical_path)
                message = f"{type(exc).__name__}: {exc}"
                rows.append(_record_not_written(store, rec, cfg, ServerStatus.FAILED, message))
    return rows
