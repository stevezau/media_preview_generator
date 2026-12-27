"""The job log lines and result wording of one file."""

from __future__ import annotations

import os
from collections.abc import Callable
from typing import TYPE_CHECKING

from loguru import logger

from ..job_kinds import ItemOutcome
from ..jobs.worker import JOB_LOG_SKIP
from ..marker_types import SERVER_SOURCES, Marker, MarkerType, MediaIds, Source
from ..processing.preview_sources import source_replaced_reason
from ..processing.types import ProcessableItem
from ..utils import log_swallowed
from . import share
from .credits.detector_due import CUT_SHORT
from .decide_model import DecisionStatus, TypeDecision
from .decision_rules import Rule
from .external_ids import ids_from_path
from .job_log import (
    TIME_RANGE_DASH,
    RunNotes,
    ServerResult,
    clock,
    display_name,
    done_line,
    file_start_line,
    file_title,
    kept_types,
    nothing_was_sent,
    path_year,
    published_first_line,
    source_names,
    titled,
    version_tag,
    worker_completed_line,
    write_line,
)
from .outcomes import FILE_BUSY, PLEX_DB_BUSY, FileOutcome, ServerStatus, file_outcome
from .pipeline_context import PipelineContext
from .pipeline_currency import all_decided
from .pipeline_facts import Owning
from .pipeline_lookups import enabled_types
from .source_counts import decided_groups
from .store_rows import FileRecord
from .titles import TITLE_CACHE
from .titles import look_up as look_up_title

if TYPE_CHECKING:
    from .pipeline_item import ItemServers


def decisions_summary(
    decisions: dict[MarkerType, TypeDecision], types: frozenset[MarkerType], budget_exhausted: tuple[str, ...] = ()
) -> str:
    parts = []
    for mtype in MarkerType:
        d = decisions[mtype]
        if mtype not in types and not d.is_locked:
            continue
        if d.status is DecisionStatus.DECIDED and d.markers:
            spans = ", ".join(
                f"{clock(m.start_ms)}{TIME_RANGE_DASH}{clock(m.end_ms)} ({', '.join(source_names(m.decided_by))})"
                for m in d.markers
            )
            parts.append(f"{mtype.value} {spans}")
        elif d.status is DecisionStatus.DISABLED:
            # Only a type every server keeps its own of is off among the enabled types (``kept_own_reason``).
            parts.append(f"{mtype.value}: {d.reason}")
        elif d.rule is Rule.NO_EVIDENCE:
            parts.append(f"{mtype.value}: none")
        else:
            parts.append(f"{mtype.value}: none ({d.reason})")
    text = "; ".join(parts) or "Nothing to detect for this file"
    # Only when this file's result could still change once the source is available again: everything already
    # decided beyond chapters alone means asking it again would tell the user nothing new.
    if budget_exhausted and not all_decided(decisions, types):
        note = "; ".join(f"{label} not checked (daily limit reached)" for label in budget_exhausted)
        return f"{text}; {note}"
    return text


def not_on_disk(path: str, ctx: PipelineContext) -> ItemOutcome:
    """The outcome of a file not on disk, by previews' rule (``source_replaced_reason``): one a newer file replaced in
    its folder (on any disk of its library) is gone from disk for good, and its job queues no retry (the newer file is
    run on its own); any other is not found, and a webhook's job tries it again (it may still be copying in)."""
    replaced = source_replaced_reason(path, ctx.registry)
    if replaced is None:
        return ItemOutcome(FileOutcome.FILE_NOT_FOUND.value, "File not found on disk")
    # The app log's account; the job's log gets the file's one line (``log_closing``).
    logger.bind(**{JOB_LOG_SKIP: True}).info(
        "Source file {} is no longer on disk and a newer file took its place ({}); skipping without a retry. "
        "The newer file gets its own Intro & Credits run from its own webhook or the next scan.",
        path,
        replaced.removeprefix("Skipped: "),
    )
    return ItemOutcome(FileOutcome.SOURCE_GONE.value, replaced)


def built_line(build: Callable[[], str | None]) -> str | None:
    """``build()``, or None (logged at debug) when building it raised."""
    try:
        return build()
    except Exception as exc:
        log_swallowed("DEBUG", "Couldn't write a job log line: {!r}", exc, exc=exc)
        return None


def node_label(gpu: str | None, gpu_device_path: str | None) -> str:
    """``<node>/<GPUn|CPU>`` when this thread's reads run on a node, else ""."""
    from ..nodes.executor import placement_label

    try:
        return placement_label(None if gpu is None else (gpu, gpu_device_path or ""))
    except Exception as exc:  # a log line's wording must never stop the read
        log_swallowed("DEBUG", "Couldn't name the node for a job log line: {!r}", exc, exc=exc)
        return ""


def emit(notes: RunNotes | None, line: str, level: str = "INFO") -> None:
    """Write one of the file's lines, or hold it while the checking thread has only re-read what's stored.

    A file that ends with nothing new to send writes none of its held lines (``log_file``), like an unchanged
    preview; a file a detector reads, or that a worker picks up, is real work and logs live, so what a long read
    is doing is never hidden until it finishes.

    Args:
        notes: The run's notes; None writes at once.
        line: The line.
        level: Its level.
    """
    if notes is None or notes.live or notes.worker:
        write_line(line, level)
    else:
        notes.held.append((line, level))


def flush_held(notes: RunNotes, *, go_live: bool = True) -> None:
    """Write the lines held so far, in order, and (by default) log the rest of the file's lines as they happen."""
    held, notes.held = notes.held, []
    if go_live:
        notes.live = True
    for line, level in held:
        write_line(line, level)


def log_live(build: Callable[..., str], level: str = "INFO", *, notes: RunNotes | None = None) -> None:
    """Log one line as the file's work happens: live, or held until the file reads something (``emit``). Never raises:
    a bug building it (an unexpected shape in a step's own data) mustn't fail the file or hold up another owner's write
    -- the same guard ``log_file`` gives the file's last lines, for every line logged before them.

    Args:
        build: Builds the line's text; logged only when it doesn't raise.
        level: The line's level.
        notes: The run's notes, when the line may be held (``emit``).
    """
    line = built_line(build)
    if line is not None:
        emit(notes, line, level)


def log_source(notes: RunNotes, key: tuple[Source, str], build: Callable[..., str]) -> None:
    """A source's (or a server's own markers') line, guarded like ``log_live`` -- but logged at most once per run
    for the same ``key`` (a source, or a server's id for its own markers): a worker picking up where the checking
    thread left off, with nothing new to say about it, doesn't repeat the line. A fresh answer to that key clears
    it first (``RunNotes.answered``), so a genuine change is never held back by it, even for a source (an online
    lookup, say) whose own line is logged through here every time, answered or not.

    Args:
        notes: The run's notes (``logged_sources`` remembers each key, across stages).
        key: The source, and a server's id for its own markers' line (else "").
        build: Builds the line's text; logged only when it doesn't raise and this key hasn't logged yet this run.
    """
    if key in notes.logged_sources:
        return
    line = built_line(build)
    if line is None:
        return
    notes.logged_sources.add(key)
    emit(notes, line)


def queue_shares(
    ctx: PipelineContext,
    rec: FileRecord,
    markers: dict[MarkerType, tuple[Marker, ...]],
    servers: ItemServers,
    title: str,
) -> None:
    """Queue the file's confident markers for TheIntroDB when sharing is on; a failure never changes the file's
    outcome."""
    shared = share.sharing_key(ctx.settings)
    if shared is None:
        return

    def ref() -> share.ShareRef | None:
        servers.server_ids()
        return share.share_ref(rec.canonical_path, servers.answered_identity())

    answered = servers.answered_identity()
    try:
        share.queue_file(
            ctx.store,
            rec,
            markers,
            mode=shared[1],
            ref=ref,
            log_title=title,
            now=ctx.now(),
            ref_is_free=answered is not None and share.identity_is_definite(answered),
        )
    except Exception as exc:
        log_swallowed(
            "WARNING", "Couldn't queue {} for sharing with TheIntroDB: {!r}", rec.canonical_path, exc, exc=exc
        )


def _prior_markers(notes: RunNotes | None, evidence: list, server_id: str) -> tuple[tuple[Marker, ...] | None, bool]:
    """What a server held before this run's write, and whether that's ours to call a removal if a type is missing.

    Returns:
        ``(markers, is_ours)``: our own last-published record (``notes.sent_before``) when we've published there
        before -- ``is_ours`` True, so a type missing from it now really was removed; else the server's own markers
        as its evidence (read this run or saved) says -- ``is_ours`` False, since a type only there was never ours
        to send in the first place, so never ours to call removed either; else ``(None, False)`` when neither is
        known.
    """
    sent_before = notes.sent_before.get(server_id) if notes is not None else None
    if sent_before is not None:
        return sent_before, True
    own = [r for r in evidence if r.source in SERVER_SOURCES and r.origin == server_id]
    if not own:
        return None, False
    markers = tuple(
        Marker(r.type, r.start_ms, r.end_ms, ()) for r in own if r.type is not None and r.start_ms is not None
    )
    return markers, False


def server_result(
    ctx: PipelineContext,
    rec: FileRecord,
    row: dict,
    decisions: dict[MarkerType, TypeDecision],
    notes: RunNotes | None = None,
) -> ServerResult:
    """A server's row with our markers it has now, the types it keeps as its own, and what it held before this run's
    write (``notes``: None when nothing logs this run)."""
    ours: tuple[Marker, ...] = ()
    shown = (ServerStatus.WRITTEN.value, ServerStatus.UP_TO_DATE.value, ServerStatus.WAITING.value)
    state = ctx.store.get_publish_state(rec.id, row["server_id"]) if row["status"] in shown else None
    if state is not None:
        ours = tuple(state.markers)
    # From publish_to's own result, read under the same lock its write already took (see _ITEM_LOCKS there) --
    # never taken again here just to log, which would otherwise queue behind another version's write to the same
    # item with no bound.
    item_kept: frozenset[MarkerType] = row.get("kept_types") or frozenset()
    kept = kept_types(decisions, item_kept)
    withheld = frozenset(t for t in kept if decisions[t].status is DecisionStatus.DECIDED)
    had, had_is_ours = (
        _prior_markers(notes, ctx.store.evidence_rows(rec.id), row["server_id"])
        if row["status"] == (ServerStatus.WRITTEN.value)
        else (None, False)
    )
    return ServerResult(row, ours, kept, withheld, had, had_is_ours)


def _listed_title(item: ProcessableItem) -> str:
    """The title a server's library listing gave the item; "" for a file a sender or the store named (its title is its
    file name) or a listing that had no title (its path, or "<unknown>"). A file several servers list has no single
    server, but its listing still named a library."""
    title = (item.title or "").strip()
    if not (item.server_id or item.library_id) or not title or title.startswith("<") or "/" in title or "\\" in title:
        return ""
    return "" if title == os.path.basename(item.canonical_path) else title


def _claim_title(ctx: PipelineContext, title: str, path: str) -> str:
    """``title``, with a short tell-apart appended once another file of this job already has it (two copies of the
    same film, say): the file's own resolution or cut tag when its name gives one -- data already at hand, never a
    lookup -- else the plain title, same as the file it collides with.
    """
    with ctx._titles_guard:
        seen = ctx._titles_seen.get(title, 0)
        ctx._titles_seen[title] = seen + 1
    if seen == 0:
        return title
    tag = version_tag(path)
    return f"{title} ({tag})" if tag else title


def note_title(
    ctx: PipelineContext,
    notes: RunNotes,
    item: ProcessableItem,
    ids: MediaIds,
    servers: ItemServers,
    owners: list[Owning],
) -> str:
    """The file's title for its job log lines, found once per job (``job_log.file_title``). Never raises.

    An episode is named from its path, with no lookup; anything else by its server's title: from the answer this
    run already has, then the title this process kept (``titles.TITLE_CACHE``), then the title its library listing
    gave (the year from its file name); only when the file's server was never asked this process, one ask of a
    publishing owner whose item id this run already knows (``title_asks``: never a search for one). Without a
    title, its file name. A second file of this job that resolves to the same title -- two copies of one film, or
    two versions of one episode (``SxxEyy`` alone doesn't tell them apart) -- gets a short tell-apart
    (``_claim_title``). Called once the run's decisions are made (its log lines, or its hand-off to a worker),
    outside any publisher's or Plex database's lock.
    """
    if notes.title:
        return notes.title
    path = item.canonical_path
    if ids.is_episode or ids_from_path(path).is_episode:
        notes.title = _claim_title(ctx, display_name(path), path)
        return notes.title
    try:
        answer = servers.answered_title()
        if answer is not None:
            TITLE_CACHE.put(path, answer)  # the run's own ask counts as the file's one lookup
        found = answer if answer is not None and answer[0] else TITLE_CACHE.get(path)
        if found is not None and found[0]:
            title = file_title(path, *found)
        elif listed := _listed_title(item):
            title = file_title(path, listed, path_year(path))
        elif found is None:
            title = file_title(path, *look_up_title(path, servers.title_asks(owners)))
        else:
            title = display_name(path)
    except Exception as exc:
        log_swallowed("DEBUG", "Couldn't name {} for the job log: {!r}", path, exc, exc=exc)
        title = display_name(path)
    notes.title = _claim_title(ctx, title, path)
    return notes.title


def noting(noted: list[str], callback: Callable[[str], None] | None) -> Callable[[str], None] | None:
    """A detector's ``fallback_callback`` or ``phase_callback`` that also keeps what it was told (why a step fell back
    to the CPU, the steps it went through), for the detector's job log line."""
    if callback is None:
        return None

    def told(text: str) -> None:
        noted.append(text)
        callback(text)

    return told


# How a file's result names a local read that failed (``RunNotes.read_failed``).
_READ_FAILURE_LABELS = {
    Source.CREDITS_TEXT: "Couldn't read the credits",
    Source.SEASON_AUDIO: "Couldn't read the intro's audio",
}


def read_failure_words(notes: RunNotes) -> str:
    """Why this run's reads of the file itself failed, one sentence per detector in source order; "" when none did.

    Only a read of the file itself the detector gave up on after its own fallbacks counts
    (``DetectorUnavailableError`` with ``this_file``): a GPU error is the worker's CPU rerun, not a failed read, and a
    detector stopped by something else (no chromaprint ffmpeg, a sibling's folder unreadable) leaves the file at
    nothing found. The next run reads the file again as it would anyway (``_detector_due``), so no retry is queued.
    """
    parts = []
    for source in Source:
        why = notes.read_failed.get(source)
        if why:
            label = _READ_FAILURE_LABELS.get(source, f"Couldn't read the file for {source.value}")
            parts.append(f"{label}: {why}")
    return "; ".join(parts)


def keep_early_sends(notes: RunNotes, rows: list[dict], decisions: dict[MarkerType, TypeDecision]) -> list[dict]:
    """The rows of a file the checking stage already sent: what it sent stays sent. The read's own "up to date" doesn't
    undo it, and neither does a failed re-check of a server when the read changed nothing it sent."""
    if not notes.sent_early:
        return rows
    unchanged = _times_of(decisions) == notes.early_decided
    kept = [ServerStatus.UP_TO_DATE.value]
    if unchanged:
        kept += [ServerStatus.FAILED.value, ServerStatus.WAITING.value]
    early = {r["server_id"]: r for r in notes.early_rows}
    return [early[r["server_id"]] if r["server_id"] in notes.sent_early and r["status"] in kept else r for r in rows]


def _times_of(decisions: dict[MarkerType, TypeDecision]) -> dict[MarkerType, tuple[tuple[int, int | None], ...]]:
    """What a server would show of the decisions: each type's spans, not who decided them."""
    return {t: tuple((m.start_ms, m.end_ms) for m in d.markers) for t, d in decisions.items()}


def early_outcome(notes: RunNotes | None) -> ItemOutcome | None:
    """The outcome of a file the checking stage already sent when its worker stage ends without reading it (the job was
    cancelled, or another job holds the file): published, with the rows of what it sent. None when nothing was sent."""
    if notes is None or not notes.sent_early:
        return None
    return ItemOutcome(FileOutcome.PUBLISHED.value, notes.early_summary, list(notes.early_rows))


def publish_before_reading(
    settle: Callable[[], tuple[dict[MarkerType, TypeDecision], list[dict], str] | ItemOutcome],
    ctx: PipelineContext,
    notes: RunNotes,
    title: str,
    types: frozenset[MarkerType],
    rec: FileRecord,
) -> ItemOutcome | None:
    """Decide and publish a file the other sources decided, then hand it to a worker for the read that may correct it.

    Args:
        settle: The attempt's decide-and-publish step.
        ctx: The job's context.
        notes: The run's notes; its lines so far are written now, so the publish shows live and in order.
        title: How the log names the file.
        types: The types the file is checked for.
        rec: The file.

    Returns:
        None (the worker's read follows), or the cancelled outcome.
    """
    flush_held(notes)
    settled = settle()
    if isinstance(settled, ItemOutcome):
        return settled
    decisions, rows, _ = settled
    rows = keep_early_sends(notes, rows, decisions)  # what an earlier run wrote stays written
    ctx._note_finished(rows, counted=notes.sent_early)
    summary = decisions_summary(decisions, types, ())
    keep_sent(notes, rows, decisions, summary, rec)
    # The read may never happen (another job holds the file, or it can't be read): a busy row is tried again then too.
    busy = any(row.get("reason_code") in (PLEX_DB_BUSY, FILE_BUSY) for row in rows)
    if busy or notes.held_outcome is not None:
        outcome = file_outcome({row["status"] for row in rows})
        keep_held_result(notes, ItemOutcome(outcome.value, summary, rows), counted_groups(decisions, outcome))
    notes.published_first = True
    log_live(lambda: titled(title, published_first_line()), notes=notes)
    return None


def counted_groups(decisions: dict[MarkerType, TypeDecision], outcome: FileOutcome) -> dict[MarkerType, str]:
    """What a file with this outcome adds to the job's "Decided by" counts: nothing when it failed."""
    return decided_groups(decisions) if outcome is not FileOutcome.FAILED else {}


def keep_held_result(notes: RunNotes, result: ItemOutcome, groups: dict[MarkerType, str]) -> None:
    """Note the file's latest result, which it ends with if no later run has one of its own (``end_as_held``)."""
    notes.held_outcome, notes.held_groups = result, groups


def keep_sent(
    notes: RunNotes, rows: list[dict], decisions: dict[MarkerType, TypeDecision], summary: str, rec: FileRecord
) -> None:
    """Note what a file's publish wrote, for a later stage of the run to keep as written (``keep_early_sends``)."""
    notes.sent_for = (rec.size, rec.mtime_ns)
    notes.early_rows = [r for r in rows if r["status"] == ServerStatus.WRITTEN.value]
    notes.sent_early = {r["server_id"] for r in notes.early_rows}
    notes.early_decided = _times_of(decisions)
    notes.early_summary = summary


def detector_unanswered(reason: str) -> str:
    """How a detector's line says it had no answer: a file found cut short says so plainly (it isn't read again until it
    changes); anything else had no answer this time."""
    return reason if reason.startswith(CUT_SHORT) else f"no answer this time ({reason})"


def start_stage(notes: RunNotes, started: float, *, worker: str, cpu_rerun: bool) -> None:
    """Note which stage runs the file and when it started; a stage run again on the same worker (its CPU rerun, a retry
    after the file changed) keeps its first start."""
    if notes.started is None or notes.worker != worker:
        notes.started = started
    notes.worker = worker
    notes.cpu_rerun = cpu_rerun


def _stage_seconds(ctx: PipelineContext, notes: RunNotes) -> float | None:
    return None if notes.started is None else max(0.0, ctx.monotonic() - notes.started)


def _outcome_status(outcome: FileOutcome) -> str:
    if outcome in (FileOutcome.FAILED, FileOutcome.PARTLY_FAILED):
        return "failed"
    if outcome is FileOutcome.SKIPPED:
        return "skipped"
    return "success"


def _outcome_reason(rows: list[dict], status: str) -> str:
    """Why a worker's "completed" line ends "failed" or "skipped": the matching server row's own message, if one."""
    if status == "success":
        return ""
    matching = ServerStatus.FAILED.value if status == "failed" else ServerStatus.SKIPPED.value
    for row in rows:
        if row.get("status") == matching and row.get("message"):
            return str(row["message"])
    return ""


def _is_unchanged(notes: RunNotes, rows: list[dict], *, failed: bool) -> bool:
    """Whether a checking stage ended with nothing read and nothing to send, so the file logs what an unchanged
    preview does (debug only): a detector's read, a worker's stage and a failure are all work worth the log.
    """
    return not failed and not notes.worker and not notes.live and nothing_was_sent(rows)


def log_file(
    ctx: PipelineContext,
    rows: list[dict],
    notes: RunNotes,
    *,
    outcome: FileOutcome,
    title: str,
) -> None:
    """Log the file's last line: the worker's "completed" line or the checking thread's "done" line. Every other line
    -- each source's, "Decided" and each server's -- was logged live as that work happened, or held until now and
    written here (dropped for an unchanged file).

    Every file gets its "completed"/"done" line, whatever it did; an unchanged one only at DEBUG, like an unchanged
    preview. A failed file is always logged, at WARNING.
    """
    ctx._note_finished(rows, counted=notes.sent_early)
    failed = outcome in (FileOutcome.FAILED, FileOutcome.PARTLY_FAILED)
    seconds = _stage_seconds(ctx, notes)
    if _is_unchanged(notes, rows, failed=failed):
        logger.debug("{}", titled(title, done_line(seconds, nothing_sent=True)))
        notes.held = []
        notes.logged = True
        return
    flush_held(notes, go_live=False)
    level = "WARNING" if failed else "INFO"
    if notes.worker:
        status = _outcome_status(outcome)
        reason = _outcome_reason(rows, status)
        write_line(
            worker_completed_line(
                notes.worker, title, seconds, status=status, reason=reason, cpu_rerun=notes.cpu_rerun
            ),
            level,
        )
    else:
        write_line(titled(title, done_line(seconds, failed=failed, nothing_sent=nothing_was_sent(rows))), level)
    notes.logged = True


def log_failure(ctx: PipelineContext, path: str, notes: RunNotes, message: str) -> None:
    """Log a file that failed before its "Decided" line and its "completed"/"done" line were written (it couldn't be
    read, or kept changing while it was analysed): its start line too, if nothing logged it yet. Never raises: the
    file already has its outcome."""
    try:
        flush_held(notes)
        title = notes.title or display_name(path)
        path_ids = ids_from_path(path)
        types = notes.types if notes.types is not None else enabled_types(ctx.settings, path_ids)
        is_episode = notes.is_episode if notes.is_episode is not None else path_ids.is_episode
        if not notes.start_logged:
            notes.start_logged = True
            write_line(file_start_line(title, types, is_episode=is_episode, worker=notes.worker))
        write_line(titled(title, f"Failed: {message}"), "WARNING")
        seconds = _stage_seconds(ctx, notes)
        if notes.worker:
            write_line(
                worker_completed_line(
                    notes.worker, title, seconds, status="failed", reason=message, cpu_rerun=notes.cpu_rerun
                ),
                "WARNING",
            )
        else:
            write_line(titled(title, done_line(seconds, failed=True)), "WARNING")
        notes.logged = True
    except Exception as exc:
        log_swallowed("WARNING", "Couldn't write the job log lines for {}: {!r}", path, exc, exc=exc)


def log_closing(ctx: PipelineContext, path: str, notes: RunNotes, message: str) -> None:
    """Log the line that ends a file nothing was checked for (not on disk, no server has it, an extra), after whatever
    the run held: the worker's "completed" line when a worker ran the stage. Never raises."""
    try:
        flush_held(notes)
        title = notes.title or display_name(path)
        if notes.worker:
            write_line(
                worker_completed_line(
                    notes.worker,
                    title,
                    _stage_seconds(ctx, notes),
                    status="skipped",
                    reason=message,
                    cpu_rerun=notes.cpu_rerun,
                )
            )
        else:
            write_line(f"{title}: {message}")
        notes.logged = True
    except Exception as exc:
        log_swallowed("WARNING", "Couldn't write the job log line for {}: {!r}", path, exc, exc=exc)
