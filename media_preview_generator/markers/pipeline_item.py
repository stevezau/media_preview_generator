"""One run at a time per file, and what a run learns from the file's servers."""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Callable, Iterable, Iterator
from contextlib import contextmanager
from dataclasses import replace
from typing import Any, cast

from loguru import logger

from ..job_kinds import ItemOutcome
from ..marker_types import Candidate, MarkerType, MediaIds
from ..plex_db.errors import NEXT_RUN, RETRY_AT_END, RETRY_SOON
from ..processing.types import ProcessableItem
from ..servers.base import different_title
from ..utils import log_swallowed, redact_secrets
from . import pipeline_context
from .external_ids import ServerIdentity, server_identity
from .job_log import RunNotes
from .locks import FILE_RUN_LOCKS
from .outcomes import FILE_BUSY, PLEX_DB_BUSY, FileOutcome, ServerStatus
from .pipeline_context import PipelineContext
from .pipeline_facts import Owning, publisher_row, publishing_owners
from .sources.server_markers import read_server_markers
from .titles import NO_TITLE, title_of

# A job's whole run of one file (``locks.FILE_RUN_LOCKS``).
PATH_LOCKS = FILE_RUN_LOCKS
# How long a worker waits for a file's run lock between asking whether to stop waiting.
_PATH_LOCK_SLICE_S = 0.5
FILE_BUSY_MESSAGE = "Another Intro & Credits job is running this file"

# The run lock holders' freeze checks (``PipelineContext.freeze_check`` of a worker's run), so a waiter can tell a
# holder stopped where it is (Pause all, its schedule's stop time) from one still running.
_FILE_RUN_HOLDERS: dict[str, Callable[[], bool]] = {}
_FILE_RUN_HOLDERS_GUARD = threading.Lock()


def is_holder_frozen(path: str, logged: set[str]) -> bool:
    """Whether the run holding ``path``'s lock is frozen: it keeps the file until its job resumes.

    Args:
        path: The file.
        logged: The errors of its freeze check this wait has logged, added to in place: a waiter asks twice a second.
    """
    with _FILE_RUN_HOLDERS_GUARD:
        frozen = _FILE_RUN_HOLDERS.get(path)
    try:
        return bool(frozen is not None and frozen())
    except Exception as exc:  # another job's check failing must not end this job's run
        error = type(exc).__name__
        if error not in logged:
            logged.add(error)
            log_swallowed(
                "DEBUG",
                "Couldn't tell whether the job running {} is paused: {!r}",
                os.path.basename(path),
                exc,
                exc=exc,
            )
        return False


@contextmanager
def file_run_lock(
    path: str,
    *,
    wait_s: float | None,
    stop: Callable[[float], bool],
    frozen: Callable[[], bool] | None = None,
) -> Iterator[bool]:
    """Hold a file's run lock (``PATH_LOCKS``) for the block; yields whether it is held.

    Another job's worker can hold it for minutes. The checking stage doesn't wait for it (``wait_s`` 0): the file goes
    to a worker, as a preview check hands on a file it can't finish, and the checking thread is free for the job's other
    files. A worker waits for it in slices, until ``wait_s`` runs out or ``stop`` says so.

    Args:
        path: The file.
        wait_s: The longest wait; 0 tries once, None waits until ``stop``.
        stop: Asked between slices with the seconds waited so far; True gives up.
        frozen: The holder's freeze check while it holds the lock (``is_holder_frozen``); None: never frozen.

    Yields:
        True while holding the lock; False when it wasn't taken.
    """
    started = time.monotonic()
    deadline = None if wait_s is None else started + wait_s
    while True:
        left = (
            _PATH_LOCK_SLICE_S if deadline is None else max(0.0, min(_PATH_LOCK_SLICE_S, deadline - time.monotonic()))
        )
        with PATH_LOCKS.try_hold(path, left) as held:
            if not held and deadline is not None and time.monotonic() >= deadline:
                # Out of time (the check stage tries once): nothing to ask ``stop``, which may take a retry promise.
                yield False
                return
            if held:
                if frozen is not None:
                    with _FILE_RUN_HOLDERS_GUARD:
                        _FILE_RUN_HOLDERS[path] = frozen
                try:
                    yield True
                finally:
                    if frozen is not None:
                        with _FILE_RUN_HOLDERS_GUARD:
                            _FILE_RUN_HOLDERS.pop(path, None)
                return
            if stop(time.monotonic() - started):
                yield False
                return


def run_by_another_job(item: ProcessableItem, ctx: PipelineContext, *, retried: bool) -> ItemOutcome:
    """The outcome of a file a worker gave back because another job kept running it (``_run``): every server the job
    publishes it to waits (``FILE_BUSY``), for the job's retry when it promised one, else for the next run. Nothing
    about the file was read or stored (a file the checking stage already sent never gets here: ``_run`` ends it
    published).

    Args:
        item: The file.
        ctx: The job's context.
        retried: Whether the job promised the file a retry (``PipelineContext.promise_busy_retry``).

    Returns:
        The file's outcome.
    """
    path = item.canonical_path
    owners = publishing_owners(item, ctx)
    if isinstance(owners, ItemOutcome):
        return owners
    then = NEXT_RUN
    if retried:
        then = RETRY_SOON if ctx.busy_holds_left(path) else RETRY_AT_END
    message = f"{FILE_BUSY_MESSAGE}; {then}"
    logger.info("{}: {}", os.path.basename(path), message)
    rows = [
        publisher_row(owner.config, "", ServerStatus.WAITING, message, path, reason_code=FILE_BUSY) for owner in owners
    ]
    outcome = ItemOutcome(FileOutcome.WAITING.value, message, rows)
    retry_in_s = hold_if_busy(ctx, path, item.title or os.path.basename(path), rows) if retried else None
    if retry_in_s is None:
        return outcome
    notes = ctx._run_notes.setdefault(path, RunNotes())
    notes.held_outcome = notes.held_outcome or outcome
    return replace(outcome, retry_in_s=retry_in_s)


def end_as_held(ctx: PipelineContext, path: str, notes: RunNotes, *, why: str = "", error: str = "") -> ItemOutcome:
    """What a held file's rerun ends as when it has no result of its own: the held run's result
    (``RunNotes.held_outcome``). The file is held again while it has holds left; else this is its last run, its retry
    promise stands, and it is counted in ``decided_by``.

    Args:
        ctx: The job's context.
        path: The file.
        notes: The file's notes, with the held result.
        why: Why the rerun has nothing of its own, for the job log.
        error: Why the rerun couldn't read the file; a last run's message leads with it.

    Returns:
        The file's outcome.
    """
    held = cast(ItemOutcome, notes.held_outcome)
    title = notes.title or os.path.basename(path)
    retry_in_s = hold_if_busy(ctx, path, title, held.publisher_rows, why=why)
    if retry_in_s is not None:
        return replace(held, retry_in_s=retry_in_s)

    def at_end(text: str) -> str:
        return text.replace(RETRY_SOON, RETRY_AT_END)

    rows = [{**row, "message": at_end(row.get("message", ""))} for row in held.publisher_rows]
    message = at_end(held.message)
    if why and path in ctx.busy_promised():
        logger.info("{}: {}; {}", title, why, RETRY_AT_END)
    if error:
        message = f"{error}; {message}"
    ctx.decided_by.add(notes.held_groups)
    return ItemOutcome(held.outcome_key, message, rows)


def hold_if_busy(ctx: PipelineContext, path: str, title: str, rows: list[dict], *, why: str = "") -> float | None:
    """``PipelineContext.busy_hold`` for a run's rows, saying in the job log that the file is tried again.

    Args:
        ctx: The job's context.
        path: The file.
        title: How the log names it.
        rows: The run's per-server rows.
        why: What the log line says is in the way; "" reads it from the rows.

    Returns:
        ``ItemOutcome.retry_in_s`` for the run.
    """
    delay = ctx.busy_hold(path, rows)
    if delay is not None:
        codes = {row.get("reason_code") for row in rows}
        why = why or ("Plex's database is busy" if PLEX_DB_BUSY in codes else FILE_BUSY_MESSAGE)
        logger.info(
            "{}: {}; trying again in {:g} min (try {} of {})",
            title,
            why,
            delay / 60,
            ctx.busy_holds_taken(path),
            pipeline_context.BUSY_HOLDS,
        )
    return delay


def forget_run(ctx: PipelineContext, path: str, *, held: bool = False) -> None:
    """Drop what the job kept about a file's run between its stages, once the file has its outcome.

    Args:
        ctx: The job's context.
        path: The file.
        held: The file runs again in this job (``ItemOutcome.retry_in_s``): keep what a forced run already asked, what
            it was skipped without, what it sent and what the file was when the job began.
    """
    ctx._fitted_logged.pop(path, None)
    if held:
        return
    ctx._refreshed.pop(path, None)
    ctx._pending_skips.pop(path, None)
    ctx._run_notes.pop(path, None)
    ctx._answers_before.pop(path, None)
    ctx._replaced_at_start.pop(path, None)


class FileReplacedError(Exception):
    """The file on disk no longer has the identity that was analysed."""


class ItemBusyError(Exception):
    """The wait for another publish of the same server item was given up: the job was cancelled, or it ran past the
    publish's database wait."""


class ItemServers:
    """The owning servers of one file, asked for item ids, external ids and markers at most once each."""

    def __init__(
        self, item: ProcessableItem, owning: list[Owning], cancel_check: Callable[[], bool] | None = None
    ) -> None:
        self._path = item.canonical_path
        # The job's cancel, for the database reads made on the file's behalf before detection.
        self.cancel_check = cancel_check
        # A hint for a file a photo library holds too can be that library's copy, so such a file is looked up instead.
        looked_up = {o.config.id for o in owning if len(o.item_library_ids()) < len(o.matches)}
        self._hints = {sid: hint for sid, hint in (item.item_id_by_server or {}).items() if sid not in looked_up}
        self.owning = owning
        self._item_ids: dict[str, str | None] = {}
        # Why a server couldn't be asked for the file: not the same as it not having the file.
        self._lookup_errors: dict[str, str] = {}
        self._asked_ids = False
        self._server_ids: MediaIds | None = None
        self._title: tuple[str | None, object] = NO_TITLE
        self._original_title: str | None = None
        self._identity: ServerIdentity | None = None
        self._markers: dict[str, list[Candidate] | None] = {}
        self._parts: dict[str, dict[str, list[int | None] | None]] = {}
        self._stale: dict[str, frozenset[MarkerType] | None] = {}

    def item_id(self, owner: Owning) -> str | None:
        """The server's item id for this file (hint first); None when the server doesn't have it (yet) or couldn't be
        asked (``lookup_error`` then says why).

        Looked up in the libraries that hold the file (``Owning.item_library_ids``): Plex otherwise searches only
        libraries with previews on.
        """
        sid = owner.config.id
        if sid not in self._item_ids:
            hint = self._hints.get(sid)
            if hint:
                self._item_ids[sid] = str(hint)
            else:
                try:
                    self._item_ids[sid] = owner.server.find_item_id(self._path, library_ids=owner.item_library_ids())
                except Exception as exc:
                    why = redact_secrets(str(exc))
                    logger.warning("Couldn't ask {} for {}: {}", owner.config.name, self._path, why)
                    self._lookup_errors[sid] = why
                    self._item_ids[sid] = None
        return self._item_ids[sid]

    def lookup_error(self, owner: Owning) -> str | None:
        """Why ``item_id`` couldn't ask this server; None when it answered."""
        return self._lookup_errors.get(owner.config.id)

    def server_ids(self) -> MediaIds | None:
        """External ids from the first owning server that answers, or None when none could."""
        if not self._asked_ids:
            self._asked_ids = True
            for owner in self.owning:
                item_id = self.item_id(owner)
                if not item_id:
                    continue
                try:
                    raw = owner.server.get_external_ids(item_id)
                except Exception as exc:
                    log_swallowed(
                        "DEBUG", "External ids from {} failed for {}: {}", owner.config.name, self._path, exc, exc=exc
                    )
                    continue
                if isinstance(raw, dict):
                    self._identity = server_identity(raw)
                    self._server_ids = self._identity.ids
                    self._title = title_of(raw)
                    self._original_title = different_title(raw.get("original_title"), self._title[0] or "")
                    break
        return self._server_ids

    def answered_identity(self) -> ServerIdentity | None:
        """The ids, episode id and order in the external ids answer this run already has; None without one."""
        return self._identity

    def answered_original_title(self) -> str | None:
        """The film's original-language title in the external ids answer this run already has; None without one."""
        return self._original_title

    def answered_title(self) -> tuple[str | None, object] | None:
        """The title and year in the external ids answer this run already has, without asking.

        Returns:
            ``(title, year)``; ``titles.NO_TITLE`` when the run asked and no server gave a title; None when the run
            didn't ask.
        """
        return self._title if self._asked_ids else None

    def title_asks(self, owners: Iterable[Owning]) -> list[Callable[..., object]]:
        """Per publishing owner whose item id for the file this run already knows (a hint, or looked up for another
        step), a call for its external ids answer; a server whose id isn't known yet isn't asked for it.

        The id is never searched for here: ``resolve_remote_path_to_item_id`` writes ``self._item_ids`` with no
        lock, so calling it from the title lookup while the file's own thread might be doing the same for the same
        server races -- whichever finishes last wins, even if it found nothing, which once cost a file its real
        item id and turned it FAILED/WAITING for reasons that had nothing to do with its markers. Naming the file
        is not worth that: without an id already at hand, it's simply named by its file name.
        """
        asks: list[Callable[..., object]] = []
        for owner in owners:
            item_id = self._item_ids.get(owner.config.id) or self._hints.get(owner.config.id)
            if item_id:
                asks.append(lambda server=owner.server, item_id=str(item_id): server.get_external_ids(item_id))
        return asks

    def markers(self, owner: Owning, item_id: str, duration_ms: int | None) -> list[Candidate] | None:
        """The server's markers for this file (``read_server_markers``), read at most once per run.

        The check for types every server keeps its own markers of runs before the evidence read, so the two share one
        answer. None: they couldn't be read, or may describe another cut.
        """
        sid = owner.config.id
        if sid not in self._markers:
            server = _PartsKept(owner.server, self._parts.setdefault(sid, {}))
            try:
                self._markers[sid] = read_server_markers(
                    server, owner.config, item_id, duration_ms=duration_ms, canonical_path=self._path
                )
            except Exception as exc:
                log_swallowed(
                    "DEBUG", "Reading markers on {} failed for {}: {}", owner.config.name, self._path, exc, exc=exc
                )
                self._markers[sid] = None
        return self._markers[sid]

    def stale_types(
        self, owner: Owning, read: Callable[[], frozenset[MarkerType] | None]
    ) -> frozenset[MarkerType] | None:
        """The types whose own markers the server shows for this file were made for an earlier file at its path, read
        at most once per run (``read``); None when the server can't tell."""
        sid = owner.config.id
        if sid not in self._stale:
            self._stale[sid] = read()
        return self._stale[sid]

    def part_count(self, owner: Owning, item_id: str) -> int | None:
        """How many parts the server's item has across its versions (Plex), as the markers read got them; None when
        that read got no answer."""
        durations = self._parts.get(owner.config.id, {}).get(item_id)
        return len(durations) if durations else None


class _PartsKept:
    """A server client whose ``get_part_durations`` answers are kept, so the markers read's request is asked once.

    The markers read hands back the part durations from its own response, so a file asks Plex once, not twice.
    """

    def __init__(self, server: Any, kept: dict[str, list[int | None] | None]) -> None:
        self._server = server
        self._kept = kept

    def __getattr__(self, name: str) -> Any:
        return getattr(self._server, name)

    def get_markers(self, item_id: str, **kwargs: Any) -> list[dict] | None:
        seen: dict[str, list[int | None]] = {}
        rows = self._server.get_markers(item_id, part_durations=seen, **kwargs)
        if item_id in seen:
            self._kept.setdefault(item_id, seen[item_id])
        return rows

    def get_part_durations(self, item_id: str) -> list[int | None] | None:
        if item_id not in self._kept:
            self._kept[item_id] = self._server.get_part_durations(item_id)
        return self._kept[item_id]
