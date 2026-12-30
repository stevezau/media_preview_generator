"""Intro & Credits per-file pipeline.

owners → identity → kind → evidence in the user's source order (a normal run stops asking once every enabled type is
decided by more than chapters alone, but still reads a server never asked for the file; a forced re-detect asks every
source) →
decide from everything stored → store →
publish to each owner. ``check_item`` runs on the dispatcher's checking threads (no worker slot); it returns
None only when a registered local detector that needs a worker has to run (a type it can decide is undecided and its
answer is due, or its stored answer is from another version), which sends the item to a GPU/CPU worker where
``process_item`` runs the same steps plus the detectors. A detector that needs no worker runs right there, unless
another detector that has to run at the same source needs one: detectors at one source go to the worker together.
"""

from __future__ import annotations

import os
import stat
from collections.abc import Callable, Iterator
from enum import Enum
from typing import Any, cast

from loguru import logger

from ..job_kinds import PRIORITY_LOW, ItemOutcome, KindHandlers
from ..library_health.failures import NO_DURATION_MESSAGE, clear_failure, record_failure
from ..library_health.models import Feature
from ..marker_types import FileIdentity, MarkerType, MediaIds, Source
from ..media.ffprobe import IMPLAUSIBLE_LENGTH_MS, ProbeError, ProbeStalledError, ProbeTimeoutError, probe_media
from ..plex_db.locks import cancellable_waits
from ..processing.types import ProcessableItem
from ..shutdown import is_shutting_down
from ..utils import log_swallowed
from .audio.season_files import is_utf8_name
from .audio.season_members import season_intro_chapter_limit
from .credits.detector import CPU_RECHECK_PHASE
from .credits.frames import gpu_failure_lines
from .decide import DECIDE_RULES, DECIDE_RULES_VERSION
from .decide_model import DecisionStatus, TypeDecision
from .decision_rules import RowState, Rule
from .external_ids import ids_from_path, is_extra
from .intro_passes import decide_from_stored, outcomes_of_answers
from .job_log import (
    ALREADY_DECIDED,
    EPISODE_ONLY_SOURCES,
    RunNotes,
    chapter_names,
    decided_line,
    display_name,
    file_start_line,
    gpu_failure_line,
    last_seasons_audio_line,
    make_source_view,
    read_corrected_line,
    read_result_line,
    reading_line,
    server_result_line,
    server_source_line,
    source_line,
    titled,
    write_line,
)
from .missing import adopt_moved, mark_if_missing
from .outcomes import (
    EXTRAS_NOT_CHECKED,
    OUTCOME_KEYS,
    VERIFY_LATER,
    FileOutcome,
    ServerStatus,
    file_outcome,
    kept_own_reason,
)
from .pipeline_context import ONLINE_LABELS, LocalDetectorSpec, PipelineContext
from .pipeline_currency import (
    all_decided,
    carry_over_decisions,
    decided_beyond_chapters,
    decisions_changed,
    keep_published_before_rule_change,
    mark_refreshed,
    only_confirming_chapters,
    refreshing,
    row_answer_key,
    stale_evidence,
)
from .pipeline_detectors import (
    decided_with_a_due_answer,
    detector_needs_worker,
    detector_pending,
    only_checks,
    only_readers_of_decided,
    run_detector,
)
from .pipeline_facts import (
    Owning,
    identity_changed,
    keep_answers_of_other_codecs,
    no_phase,
    owners_of_item,
    publishing_owners,
)
from .pipeline_item import (
    FILE_BUSY_MESSAGE,
    FileReplacedError,
    ItemServers,
    end_as_held,
    file_run_lock,
    forget_run,
    hold_if_busy,
    is_holder_frozen,
    run_by_another_job,
)
from .pipeline_log import (
    built_line,
    counted_groups,
    decisions_summary,
    detector_unanswered,
    early_outcome,
    emit,
    flush_held,
    keep_early_sends,
    keep_held_result,
    keep_sent,
    log_closing,
    log_failure,
    log_file,
    log_live,
    log_source,
    node_label,
    not_on_disk,
    note_title,
    noting,
    publish_before_reading,
    queue_shares,
    read_failure_words,
    server_result,
    start_stage,
)
from .pipeline_lookups import (
    STORED_LOOKUPS,
    count_skipped,
    enabled_types,
    ids_for_lookup,
    job_wide_refusal,
    lookup,
    needs_lookup,
    note_series_answer,
    resolve_kind,
    series_lookups_paused_until,
    unstored_lookup,
)
from .pipeline_publish import publish_to
from .pipeline_server_markers import kept_by_every_destination, refresh_server_markers
from .progress import FileProgress
from .sources.chapters import CHAPTER_RULES_VERSION, chapter_candidates
from .sources.online import LookupResult, Refusal
from .store_rows import FileRecord

# A file replaced while it is analysed is detected again from scratch; one that keeps changing is being written.
MAX_ATTEMPTS = 3
_CANCELLED = "cancelled by user"
NAME_NOT_UTF8_MESSAGE = "Couldn't read the file: its name isn't valid UTF-8. Rename the file, then run the job again"
# Outcomes of a file nothing was checked for: its job log line says which (``log_closing``).
_NOTHING_CHECKED = frozenset(
    o.value for o in (FileOutcome.FILE_NOT_FOUND, FileOutcome.NO_OWNERS, FileOutcome.SOURCE_GONE)
)
# The longest a worker-stage online lookup waits for its source's next request slot (``ratelimit.capped_waits``): the
# worker holds a GPU or CPU worker previews need, so a slot taken by another request's spacing (0.5 s at most) is waited
# for, and a longer wait (a 429 block, a queue of requests) is refused: nothing is stored, so the next job that runs the
# file asks again (the weekly online re-check only lists files a source answered "no entry" for). The checking stage,
# which holds no worker, keeps the limiter's own wait.
WORKER_LOOKUP_WAIT_S = 1.0
# The longest a worker waits for a file another job is running when its own job retries the file a few minutes later:
# the worker holds a GPU or CPU worker previews need, and the other run may take minutes (a season step) or be paused.
WORKER_FILE_WAIT_S = 60.0
# The longest it waits when no retry can be promised: long enough for any running file (a season step), but a worker
# must never wait out another job paused for hours (the file goes to the next run instead).
WORKER_FILE_WAIT_NO_RETRY_S = 900.0


class _Turns(Enum):
    """How the sources' turns ended."""

    TAKEN = "taken"
    CANCELLED = "cancelled"
    NEEDS_WORKER = "needs_worker"


class _FileRun:
    """One run of a file through one stage: identify and probe it, give each enabled source its turn, then decide,
    publish and report (``run``). A checking stage that needs a worker stops part way and returns None."""

    # Set by ``_identify``.
    servers: ItemServers
    path_ids: MediaIds
    ids: MediaIds
    lookups_allowed: bool
    types: frozenset[MarkerType]
    title: str
    rec: FileRecord
    # Set by ``_take_turns``, and kept current as sources answer.
    intro_limit: int | None
    decisions: dict[MarkerType, TypeDecision]

    def __init__(
        self,
        item: ProcessableItem,
        ctx: PipelineContext,
        *,
        local: bool,
        gpu: str | None,
        gpu_device_path: str | None,
        gpu_label: str,
        phase: Callable[[str], None],
        cancel_check: Callable[[], bool] | None,
        pause_check: Callable[[], bool] | None,
        skipped: dict[Source, LookupResult],
        notes: RunNotes,
        ffmpeg_threads: int | None = None,
        fallback_callback: Callable[[str], None] | None = None,
        gpu_worker: bool = False,
        progress_callback: Callable[..., None] | None = None,
    ) -> None:
        """``skipped`` (updated in place) holds the sources the file was checked without for the whole job's reason,
        carried over from its earlier stages (``_run`` counts them once the file has its outcome), and ``notes``
        (updated in place) what the file's stages did with each source, for its job log lines."""
        self.item = item
        self.path = item.canonical_path
        self.ctx = ctx
        self.local = local
        self.gpu = gpu
        self.gpu_device_path = gpu_device_path
        self.gpu_label = gpu_label
        self.phase = phase
        self.cancel_check = cancel_check
        self.pause_check = pause_check
        self.skipped = skipped
        self.notes = notes
        self.ffmpeg_threads = ffmpeg_threads
        self.fallback_callback = fallback_callback
        self.gpu_worker = gpu_worker
        self.progress = None if progress_callback is None else FileProgress(progress_callback)
        self.owning: list[Owning] = []
        self.owners: list[Owning] = []
        # The file's row as it was before this run, and whether the file is still the one it describes.
        self.existing: FileRecord | None = None
        self.unchanged = False
        self.lookup_ids: MediaIds | None = None
        # Types every server the markers go to keeps its own of and shows now: an answer of ours would never be shown,
        # so no local detector reads the file for them. Asked once a detector would run or a type ends undecided, at
        # most once per run.
        self.kept_everywhere: frozenset[MarkerType] | None = None
        # A source skipped as "not needed (already decided)", with the types it was skipped for: a later step can take
        # away the evidence they were decided with (an older reader's Plex answer dropped, markers Plex now says were
        # made for an earlier file), so each is asked once more at the end of this run while one of them is no longer
        # decided.
        self.skipped_decided: dict[Source, frozenset[MarkerType]] = {}
        # The types of a read that only waits on a file already decided (``reads_every_answer``): after the remaining
        # sources, the file is published now if they are all still decided, and goes on to a worker for the read.
        self.deferred_types: frozenset[MarkerType] = frozenset()
        # The servers' markers are read ahead of the credit text when they come after it in the order (the reader
        # checks their credits sections, ``credits.detector_due.server_credits_sections_ms``); their own turn reports
        # this read.
        self.servers_read = False
        # What the store held when ``decisions`` were made (:meth:`_decide`).
        self.decided_at: tuple[int, int] | None = None

    def run(self) -> ItemOutcome | None:
        """Run the stage.

        Returns:
            The file's outcome, or None when a worker has to go on with it.

        Raises:
            FileReplacedError: The file changed on disk while it was analysed.
        """
        ctx = self.ctx
        self.owning = owners_of_item(self.item, ctx)
        owners = publishing_owners(self.item, ctx, self.owning)
        if isinstance(owners, ItemOutcome):
            return owners
        self.owners = owners
        stopped = self._identify()
        if stopped is not None:
            return stopped
        if not self.rec.duration_ms:
            return ItemOutcome(FileOutcome.FAILED.value, NO_DURATION_MESSAGE)
        keep_answers_of_other_codecs(ctx, self.rec)
        turns = self._take_turns()
        if turns is _Turns.NEEDS_WORKER:
            return None
        if (
            turns is _Turns.CANCELLED or self._cancelled()
        ):  # a detector stopped part way decides nothing: the file is left for the next run
            return self._cancelled_outcome()
        if self.progress is not None:
            self.progress.finish()
        if self.deferred_types:
            self._note_title()  # the worker's pickup line names the file
            # A later source (a server's own markers) can take away the evidence the types were decided with: then
            # nothing is published before the read, as it was before.
            later = decide_from_stored(ctx, self.rec, self.types, self.intro_limit)
            if all(later[t].status is DecisionStatus.DECIDED for t in self.deferred_types):
                return publish_before_reading(self._settle, ctx, self.notes, self.title, self.types, self.rec)
            return None
        settled = self._settle()
        if isinstance(settled, ItemOutcome):
            return settled
        return self._finish(*settled)

    def _cancelled(self) -> bool:
        return bool(self.cancel_check and self.cancel_check())

    def _cancelled_outcome(self) -> ItemOutcome:
        return ItemOutcome(FileOutcome.FAILED.value, _CANCELLED)

    def _note_title(self) -> str:
        return note_title(self.ctx, self.notes, self.item, self.ids, self.servers, self.owners)

    def _identify(self) -> ItemOutcome | None:
        """Find the file on disk, probe it when needed and store what it is (``rec``, ``ids``, ``types``).

        Returns:
            None to go on, else the outcome that ends the run here.
        """
        ctx, path, notes = self.ctx, self.path, self.notes
        if not is_utf8_name(path):  # before the first store lookup, which would raise a codec error
            return ItemOutcome(FileOutcome.FAILED.value, NAME_NOT_UTF8_MESSAGE)
        try:
            st = os.stat(path)
        except (FileNotFoundError, NotADirectoryError):
            # Held under the file's run lock; the row is read before its disk is checked.
            if mark_if_missing(ctx.store, ctx.store.get_file(path), list(ctx.registry.configs())):
                ctx.note_missing()
            return not_on_disk(path, ctx)
        except OSError as exc:
            return ItemOutcome(FileOutcome.FAILED.value, f"Couldn't read the file: {type(exc).__name__}")
        if not stat.S_ISREG(st.st_mode):
            return ItemOutcome(FileOutcome.FILE_NOT_FOUND.value, "File not found on disk")

        refresh_probe = refreshing(ctx, path, Source.CHAPTERS)
        existing = ctx.store.get_file(path) or adopt_moved(ctx.store, path, st.st_size, st.st_mtime_ns)
        if existing is not None and existing.missing_since is not None:
            ctx.store.clear_missing(existing.id)  # on disk again, even if this run stops before storing it
        unchanged = existing is not None and (existing.size, existing.mtime_ns) == (st.st_size, st.st_mtime_ns)
        self.existing, self.unchanged = existing, unchanged
        unchanged_rec = cast(FileRecord, existing)  # only read while ``unchanged``, which implies a stored row
        if path not in ctx._answers_before:
            ctx._answers_before[path] = (
                frozenset(row_answer_key(r) for r in ctx.store.evidence_rows(unchanged_rec.id))
                if unchanged
                else frozenset()
            )
            # A parked job's restored True stays: the stage before the park already stored the new file.
            ctx._replaced_at_start[path] = ctx._replaced_at_start.get(path, False) or (
                existing is not None and not unchanged
            )
        elif existing is not None and not unchanged:
            ctx._answers_before[path] = frozenset()  # what the new file had stored is read again
            ctx._replaced_at_start[path] = True
        # Against the disk, not the store: another job may have stored the replacement already.
        if notes.sent_for not in (None, (st.st_size, st.st_mtime_ns)):
            notes.forget_sent()
        probe = None
        stale_rules = (
            unchanged and ctx.store.evidence_version(unchanged_rec.id, Source.CHAPTERS) != CHAPTER_RULES_VERSION
        )
        # A stored length over 12 h is measured once more (one ffprobe, no decode): an older build took a subtitle
        # track's garbage length as the file's. Whatever the answer, it isn't asked again.
        needs_remeasure = (
            unchanged
            and (unchanged_rec.duration_ms or 0) > IMPLAUSIBLE_LENGTH_MS
            and ctx.store.duration_remeasure_stamp(unchanged_rec.id) is None
        )
        must_probe = refresh_probe or not unchanged or not unchanged_rec.duration_ms or stale_rules
        if must_probe or needs_remeasure:
            self.phase("Reading chapters…")
            try:
                probe = probe_media(path, ffprobe=ctx.ffprobe)
            except ProbeError as exc:
                if not os.path.exists(path):
                    return not_on_disk(path, ctx)
                if must_probe:
                    return ItemOutcome(FileOutcome.FAILED.value, f"Couldn't read the file: {exc}")
                logger.debug("Couldn't measure {} again; its stored length stands: {}", os.path.basename(path), exc)
                # A stalled or timed-out ffprobe (a stuck mount) never looked at the length, so it isn't stamped.
                looked = not isinstance(exc, ProbeStalledError | ProbeTimeoutError)
                if needs_remeasure and looked:
                    ctx.store.mark_duration_remeasured(unchanged_rec.id)
        if self._cancelled():
            return self._cancelled_outcome()

        self.servers = servers = ItemServers(self.item, self.owning, self.cancel_check)
        known_kind = ctx.store.get_server_kind(unchanged_rec.id) if unchanged else None
        self.path_ids = path_ids = ids_from_path(path)
        self.ids, self.lookups_allowed, confirmed_kind = resolve_kind(path_ids, servers, known_kind)
        ids = self.ids
        self.types = types = enabled_types(ctx.settings, ids)
        notes.types, notes.is_episode = types, ids.is_episode
        self.title = title = self._note_title()
        if not notes.worker and not notes.start_logged:
            # A worker's own pickup line already named this (``log_pickup``); the checking thread names itself here,
            # live, rather than waiting for the file to finish.
            notes.start_logged = True
            log_live(lambda: file_start_line(title, types, is_episode=ids.is_episode), notes=notes)
        new_length = probe.duration_ms if probe is not None else None
        if probe is not None and probe.end_read_unanswered and unchanged and unchanged_rec.duration_ms:
            new_length = None  # a length nothing checked doesn't replace the stored one
        if needs_remeasure and new_length and new_length != unchanged_rec.duration_ms:
            # Before the new length is stored: a stop between the two leaves the stamp, so the next run forgets again.
            ctx.store.forget_length_answers(unchanged_rec.id)  # read against the old length: asked again
        self.rec = rec = ctx.store.upsert_file(
            FileIdentity(path, st.st_size, st.st_mtime_ns),
            duration_ms=new_length,
            season_key=os.path.dirname(path) if ids.is_episode else None,
            is_movie=ids.kind == "movie",
            original_title=self.item.original_title or servers.answered_original_title(),
        )
        if probe is not None and not probe.end_read_unanswered:
            ctx.store.mark_duration_remeasured(rec.id)  # last: once the length and its answers are settled
        if confirmed_kind is not None:
            ctx.store.set_server_kind(rec.id, confirmed_kind)
        if probe is not None:
            ctx.store.set_frame_rate(rec.id, probe.frame_rate, identity=(rec.size, rec.mtime_ns))
            # The episode-only chapter names read the kind from the PATH, not the resolved kind: the path is
            # part of the file's identity, so stored candidates can never disagree with it, while a resolved
            # kind can change under a cache that only re-reads on CHAPTER_RULES_VERSION. Measured cost of the
            # stricter input: none.
            ctx.store.replace_evidence(
                rec.id,
                Source.CHAPTERS,
                chapter_candidates(probe, is_episode=path_ids.is_episode),
                version=CHAPTER_RULES_VERSION,
            )
            notes.answered(Source.CHAPTERS)
        # Read this run or saved, the line comes from what is stored.
        self._log_source_line(Source.CHAPTERS, {}, frozenset())
        mark_refreshed(ctx, path, Source.CHAPTERS)
        return None

    def _source_view(self, decided: dict[MarkerType, TypeDecision], for_types: frozenset[MarkerType]) -> Any:
        rows = self.ctx.store.evidence_rows(self.rec.id)
        return make_source_view(rows, self.notes, self.skipped, decided, for_types)

    def _log_source_line(
        self, source: Source, decided: dict[MarkerType, TypeDecision], for_types: frozenset[MarkerType]
    ) -> None:
        # A source that is off is never shown, nor an episode-only one for a film.
        hidden = source in EPISODE_ONLY_SOURCES and not self.notes.is_episode
        if self.ctx.settings.source_enabled(source.value) and not hidden:
            log_source(
                self.notes,
                (source, ""),
                lambda: titled(self.title, source_line(source, self._source_view(decided, for_types))),
            )

    def _sources_in_order(self) -> Iterator[Source]:
        yield from (Source(source_id) for source_id in self.ctx.settings.ordered_enabled_sources())
        for skipped_source, skipped_for in list(self.skipped_decided.items()):
            if not all_decided(self.decisions, skipped_for):
                self.notes.not_asked.pop(skipped_source, None)
                # It's being asked for real this time (a later step took away the evidence it was "already decided"
                # with): its "not needed" line from earlier in this same run mustn't hold back the answer it gets.
                self.notes.logged_sources.discard((skipped_source, ""))
                yield skipped_source

    def _take_turns(self) -> _Turns:
        """Give each source its turn, deciding again after each.

        Returns:
            How they ended: all taken, or cut short by a cancel or by a read that needs a worker.
        """
        ctx, path = self.ctx, self.path
        # Season step for chapters: an intro chapter far longer than the season's others needs a second source.
        # Siblings are compared before any detector can hand this file to a worker.
        self.intro_limit = None
        if MarkerType.INTRO in self.types and ctx.settings.source_enabled(Source.CHAPTERS.value):
            self.phase("Comparing the season's intro chapters…")
            self.intro_limit = season_intro_chapter_limit(ctx, path)
        # A normal run stops asking once stored answers decide everything beyond chapters alone (answers from an older
        # parser, reader or detector version are still asked again; ``detector_pending`` says when a detector runs); a
        # forced run asks every source and runs every detector once, so no stale answer is left behind. A server never
        # asked for this file is still read once everything is decided: its own markers can shorten decided credits.
        # Once we publish to a server its markers are never read again, but for Jellyfin's when the file is redone.
        self._decide()
        to_read = {
            spec.source
            for spec in ctx.local_detectors
            if spec.types & self.types and ctx.settings.source_enabled(spec.source.value)
        }

        for source in self._sources_in_order():
            to_read.discard(source)
            refresh = refreshing(ctx, path, source)
            ran, read_deferred = False, False
            if self._not_needed(source):
                self.notes.not_asked[source] = ALREADY_DECIDED
                self.skipped_decided[source] = self.types
                if source is not Source.CHAPTERS:  # logged by ``_identify``
                    self._log_source_line(source, self.decisions, self.types)
                continue
            if self._cancelled():
                return _Turns.CANCELLED
            if source in ONLINE_LABELS:
                if self._kept_for_undecided_files(source):
                    continue
                self._ask_online(source, refresh)
            elif source is Source.SERVER_MARKERS:
                self._read_servers()
            else:
                if source is Source.CREDITS_TEXT and ctx.settings.source_enabled(Source.SERVER_MARKERS.value):
                    self._read_servers()
                pending = self._pending_detectors(source, refresh)
                if not self.local and any(detector_needs_worker(ctx, self.rec, spec) for spec in pending):
                    if ctx.force or not only_readers_of_decided(pending, self.decisions, self.types):
                        self._note_title()  # the worker's pickup line names the file
                        return _Turns.NEEDS_WORKER  # sources already refreshed stay marked; the worker does the rest
                    # Nothing waits on the read: the decided answer is published after the remaining sources, and the
                    # worker's read corrects it only if it finds something else.
                    read_deferred = True
                    self.deferred_types |= frozenset(t for spec in pending for t in spec.types & self.types)
                    pending = []
                if pending and self.progress is not None:
                    self.progress.next_source(later=len(to_read))
                for spec in pending:
                    self._run_local_detector(source, spec)
                ran = bool(pending)
                if ran:
                    ctx.run_memo(path).clear()  # what the detectors' hooks read before they ran is out of date now
                    self.decided_at = None  # and so is what was decided from it, stored answer or none
                    # Its Reading/result lines already said this: a later stage's "already decided" render of the
                    # same source (``log_source`` below) doesn't repeat it.
                    self.notes.logged_sources.add((source, ""))
            mark_refreshed(ctx, path, source)
            if not ctx.force:
                self._decide()
            self._log_turn(source, ran=ran, read_deferred=read_deferred)
        return _Turns.TAKEN

    def _decide(self) -> None:
        """Decide from what is stored, unless nothing was stored since this run last did: most sources' answers are
        saved ones, and deciding is most of the work of checking a file that is done."""
        stored = self.ctx.store.reads_as_of()
        if self.decided_at != stored:
            self.decisions = decide_from_stored(self.ctx, self.rec, self.types, self.intro_limit)
            self.decided_at = stored

    def _not_needed(self, source: Source) -> bool:
        """Whether a source's turn passes unasked because stored answers already decide everything."""
        return (
            not self.ctx.force
            and source is not Source.SERVER_MARKERS
            and all_decided(self.decisions, self.types)
            and not stale_evidence(self.ctx, self.rec, source)
            and not decided_with_a_due_answer(self.ctx, self.rec, source, self.decisions, self.types)
        )

    def _kept_for_undecided_files(self, source: Source) -> bool:
        """Whether the only daily-budgeted source is kept for files it could still decide (said in the job log)."""
        if not (
            source is Source.THEINTRODB
            and not self.ctx.force
            and self.ctx.priority() >= PRIORITY_LOW
            and only_confirming_chapters(self.decisions, self.types)
        ):
            return False
        self.notes.not_asked[source] = "not asked (daily lookups kept for files it could still decide)"
        self._log_source_line(source, self.decisions, self.types)
        return True

    def _ask_online(self, source: Source, refresh: bool) -> None:
        ctx, notes = self.ctx, self.notes
        client = ctx.clients.get(source.value)
        if not self.lookups_allowed:
            notes.not_asked[source] = "not asked (no server confirmed whether it's a movie or an episode)"
        elif client is None:
            notes.not_asked[source] = "not asked (not set up)"
        elif self.local and source in notes.unanswered:
            # An earlier stage or attempt of this file's run asked it and got no answer to store (unavailable,
            # blocked, paused for the show): asked again, it would hold this worker for the same answer. Its note
            # stays, and the next job that runs the file asks.
            pass
        elif needs_lookup(ctx, self.rec, source, refresh):
            self.lookup_ids = lookup_ids = self.lookup_ids or ids_for_lookup(self.ids, self.servers)
            paused_until = series_lookups_paused_until(ctx, source, lookup_ids, self.path)
            if paused_until is not None:
                # Shown in place of any older saved answer: this run didn't ask.
                notes.unanswered[source] = f"skipped (no data for this show; asked again after {paused_until:%Y-%m-%d})"
                return
            self.phase(f"Looking up {ONLINE_LABELS[source]}…")
            if source is Source.THEINTRODB and lookup_ids.is_episode:
                self.servers.server_ids()  # one cached request; the order rule needs the server's answer
            result = lookup(
                client,
                source,
                lookup_ids,
                self.rec,
                ctx,
                self.cancel_check,
                max_wait_s=WORKER_LOOKUP_WAIT_S if self.local else None,
                identity=self.servers.answered_identity(),
            )
            note_series_answer(ctx, source, lookup_ids, self.path, result)
            refusal = job_wide_refusal(result)
            if refusal is not None:
                self.skipped[source] = refusal
            elif result is not None and result.status in STORED_LOOKUPS:
                self.skipped.pop(source, None)  # an earlier stage's refusal no longer holds (the budget reset)
                notes.answered(source)
            else:
                notes.unanswered[source] = unstored_lookup(source, result)

    def _read_servers(self) -> None:
        """Read the owning servers' own markers, once per run."""
        if self.servers_read:
            return
        self.servers_read = True
        self.phase("Reading markers already on servers…")
        first_read_only = not self.ctx.force and all_decided(self.decisions, self.types)
        servers_refresh = refreshing(self.ctx, self.path, Source.SERVER_MARKERS)
        asked, dropped = refresh_server_markers(
            self.ctx, self.rec, self.servers, servers_refresh, first_read_only=first_read_only, notes=self.notes
        )
        for server_id in asked:
            self.notes.answered(Source.SERVER_MARKERS, server_id)
        for server_id in dropped:
            self.notes.dropped_evidence(Source.SERVER_MARKERS, server_id)

    def _pending_detectors(self, source: Source, refresh: bool) -> list:
        """The source's detectors that have to read the file, noting why when none does."""
        ctx, rec, notes, types = self.ctx, self.rec, self.notes, self.types
        here = [spec for spec in ctx.local_detectors if spec.source is source]
        pending = [spec for spec in here if detector_pending(ctx, rec, spec, self.decisions, types, refresh=refresh)]
        # Shown only when the file has no saved answer from this source.
        if not here:
            notes.not_asked[source] = "not available here"
        elif not any(spec.types & types for spec in here):
            notes.not_asked[source] = "doesn't apply to this file"
        elif not pending:
            notes.not_asked[source] = ALREADY_DECIDED
            if not ctx.force:
                answerable = frozenset(t for spec in here for t in spec.types & types)
                self.skipped_decided[source] = frozenset(
                    t for t in answerable if decided_beyond_chapters(self.decisions[t])
                )
        if pending and self.kept_everywhere is None:
            self.kept_everywhere = kept_by_every_destination(ctx, rec, self.servers, self.owners, types)
        kept_everywhere = self.kept_everywhere
        if pending and kept_everywhere:
            reading = [
                spec
                for spec in pending
                if detector_pending(ctx, rec, spec, self.decisions, types - kept_everywhere, refresh=refresh)
            ]
            if len(reading) < len(pending):
                kept_names = " and ".join(t.value for t in MarkerType if t in kept_everywhere)
                logger.debug(
                    "Not reading {} at {}: every server keeps its own {}",
                    os.path.basename(self.path),
                    source.value,
                    kept_names,
                )
                notes.not_asked[source] = f"not read (every server keeps its own {kept_names})"
            pending = reading
        return pending

    def _run_local_detector(self, source: Source, spec: LocalDetectorSpec) -> None:
        ctx, rec, notes, title = self.ctx, self.rec, self.notes, self.title
        fell_back: list[str] = []
        phases: list[str] = []
        on_gpu = self.gpu is not None
        node = node_label(self.gpu, self.gpu_device_path)
        # A detector is about to read the file, which can take a while: log from here on, live.
        flush_held(notes)
        log_live(
            lambda: titled(title, reading_line(source, on_gpu=on_gpu, device=self.gpu_label, node=node)),
            notes=notes,
        )
        read_started = ctx.monotonic()
        try:
            unanswered = run_detector(
                ctx,
                rec,
                spec,
                gpu=self.gpu,
                gpu_device_path=self.gpu_device_path,
                phase=cast(Callable[[str], None], noting(phases, self.phase)),
                cancel_check=self.cancel_check,
                pause_check=self.pause_check,
                ffmpeg_threads=self.ffmpeg_threads,
                fallback_callback=noting(fell_back, self.fallback_callback),
                gpu_worker=self.gpu_worker,
                progress_callback=self.progress,
            )
        except Exception as exc:
            # The worker reruns the file on the CPU and names the reason; what ffmpeg itself said on the GPU
            # is lost with this run unless it is logged here.
            said = gpu_failure_lines(exc)
            if said:
                log_live(
                    lambda e=exc: titled(title, gpu_failure_line(source, str(e), said)),
                    "WARNING",
                    notes=notes,
                )
            raise
        if unanswered is not None and unanswered.timed_out and spec.check_gave_up is not None:
            if only_checks(spec, self.decisions, self.types):
                ctx.store.set_detector_failure(rec.id, spec.source, spec.check_gave_up(rec, ctx))
        if unanswered is None:
            notes.read_failed.pop(spec.source, None)
            for stored in spec.stored_sources:
                notes.answered(stored)
        else:
            reason = str(unanswered) or type(unanswered).__name__
            notes.unanswered[spec.source] = detector_unanswered(reason)
            if unanswered.this_file:
                notes.read_failed[spec.source] = reason
        seconds = ctx.monotonic() - read_started

        def _result_line() -> str:
            evidence_now = ctx.store.evidence_rows(rec.id)
            own_rows = [r for r in evidence_now if r.source is source and r.origin == ""]
            return titled(
                title,
                read_result_line(
                    source,
                    notes.unanswered.get(source),
                    own_rows,
                    chapter_names(evidence_now),
                    seconds=seconds,
                    fallback=fell_back[0] if fell_back else "",
                    gpu_read_nothing=CPU_RECHECK_PHASE in phases,
                ),
            )

        log_live(_result_line, notes=notes)

    def _log_turn(self, source: Source, *, ran: bool, read_deferred: bool) -> None:
        """The job log's line for a source that just had its turn (``ran``: a detector's own lines already said it)."""
        notes, title = self.notes, self.title
        if source is Source.SERVER_MARKERS:
            for owner in self.owning:
                cfg = owner.config
                log_source(
                    notes,
                    (Source.SERVER_MARKERS, cfg.id),
                    lambda i=cfg.id, n=cfg.name: titled(
                        title,
                        server_source_line(i, n, self._source_view(self.decisions, self.types), _UNUSED_SERVER_MARKERS),
                    ),
                )
        elif source is not Source.CHAPTERS and not ran and not read_deferred:
            self._log_source_line(source, self.decisions, self.types)
        elif source is Source.SEASON_AUDIO and ran and notes.is_episode:
            extra = built_line(lambda: last_seasons_audio_line(self._source_view(self.decisions, self.types)) or None)
            if extra:
                emit(notes, titled(title, extra))

    def _settle(self) -> tuple[dict[MarkerType, TypeDecision], list[dict], str] | ItemOutcome:
        """Decide the file from what is stored now, store the decisions and publish them to every owner.

        Returns:
            The decisions, each owner's row and the failure of a read of the file itself ("" when none); the
            cancelled outcome when the job was cancelled before a write.
        """
        ctx, path, rec, notes, title = self.ctx, self.path, self.rec, self.notes, self.title
        servers, owners, types = self.servers, self.owners, self.types
        decisions = decide_from_stored(ctx, rec, types, self.intro_limit)
        # A type that ends undecided while every server keeps its own and shows one is nothing for the user to review:
        # the servers' own markers stay whatever it would decide. That holds whether the file was skipped for it or an
        # answer stored earlier left it undecided. A decided type stays decided (the publisher's own kept note names
        # it). Plex's marker made for an earlier file counts as the server's own here, though not before detection: the
        # file was read for its type, and with nothing of ours decided for it, Plex's marker is still the closest there
        # is.
        undecided = frozenset(t for t in types if decisions[t].status is not DecisionStatus.DECIDED)
        kept_own = (
            undecided & kept_by_every_destination(ctx, rec, servers, owners, undecided, stale_counts=True)
            if undecided
            else frozenset()
        )
        if kept_own:
            reason = kept_own_reason(owner.config.type.value.capitalize() for owner in owners)
            decisions = {
                **decisions,
                **{t: TypeDecision(t, DecisionStatus.DISABLED, (), None, reason, rule=Rule.KEPT_OWN) for t in kept_own},
            }
        decisions = keep_published_before_rule_change(ctx, rec, decisions)
        decisions = carry_over_decisions(ctx, rec, servers, owners, decisions)
        log_live(lambda: titled(title, decided_line(decisions, types, ctx.store.evidence_rows(rec.id))), notes=notes)
        fingerprint = ctx.settings.detection_fingerprint()
        stored = ctx.store.get_decisions(rec.id)
        changed = decisions_changed(ctx.store, rec.id, stored, decisions, fingerprint)
        if changed:
            ctx.store.save_decisions(rec.id, decisions, settings_fingerprint=fingerprint)
        answers = outcomes_of_answers(ctx, rec, types, decisions, self.intro_limit)
        ctx.store.save_answers(rec.id, answers, stored={} if changed else stored)
        if ctx.store.version_rerun(rec.id, DECIDE_RULES) != DECIDE_RULES_VERSION:
            # Decided under today's rules: only a start after they change lists it to be decided again
            # (``markers.versions``).
            ctx.store.record_version_reruns([(rec.canonical_path, DECIDE_RULES, DECIDE_RULES_VERSION)])
        if ctx.store.get_intro_chapter_limit(rec.id) != (True, self.intro_limit):
            ctx.store.set_intro_chapter_limit(rec.id, self.intro_limit)
        markers = ctx.store.get_markers(rec.id)
        queue_shares(ctx, rec, markers, servers, title)
        read_failure = read_failure_words(notes)
        if identity_changed(rec):
            raise FileReplacedError(path)
        replaced = ctx._replaced_at_start.get(path, self.existing is not None and not self.unchanged)
        rows = []
        # When this job retries a write Plex's busy database refused, a worker (previews need it) waits for that
        # database only briefly, and so does a held file's rerun while it has holds left. The checking stage's first run
        # and a held file's last wait as long as a job may.
        held_again = ctx.busy_holds_taken(path) > 0 and ctx.busy_holds_left(path)
        brief_db_wait = (self.local or held_again) and ctx.may_promise_busy_retry(path)
        for owner in owners:
            # Per-server publish state already tolerates a partial fan-out; a busy Plex DB can hold a write for 120 s
            # (``plex_db.locks.WORKER_BUSY_TIMEOUT_S`` with brief_db_wait).
            if self._cancelled():
                return self._cancelled_outcome()
            with cancellable_waits(self.cancel_check):  # a cancelled job stops waiting for a busy database
                row = publish_to(
                    owner,
                    rec,
                    markers,
                    servers,
                    ctx,
                    self.phase,
                    kept_own=kept_own,
                    brief_db_wait=brief_db_wait,
                    notes=notes,
                    cancellable=self.cancel_check is not None,
                )
            if replaced and row["status"] in (ServerStatus.WRITTEN.value, ServerStatus.UP_TO_DATE.value):
                row[VERIFY_LATER] = True
            if read_failure and row["status"] == ServerStatus.NONE.value:
                # Nothing to send because a read of the file itself failed: that is the row's result, not "no markers".
                row["status"], row["message"] = ServerStatus.FAILED.value, read_failure
            rows.append(row)
            # A bug describing what a server got mustn't stop the next owner's write: each row is already stored above.
            log_live(
                lambda r=row: titled(title, server_result_line(server_result(ctx, rec, r, decisions, notes))),
                notes=notes,
            )
        return decisions, rows, read_failure

    def _finish(self, decisions: dict[MarkerType, TypeDecision], rows: list[dict], read_failure: str) -> ItemOutcome:
        """The file's outcome from what was published, with its last job log lines."""
        ctx, notes, title, types = self.ctx, self.notes, self.title, self.types
        if (
            notes.published_first
            and (Source.CREDITS_TEXT, "") in notes.asked
            and Source.CREDITS_TEXT not in notes.unanswered
        ):
            # The read's own result line is above; this one says what it did to what was sent before it.
            updated = any(
                r["status"] == ServerStatus.WRITTEN.value and r["server_id"] in notes.sent_early for r in rows
            )
            sections = len(decisions[MarkerType.CREDITS].markers) if MarkerType.CREDITS in decisions else 0
            log_live(lambda: titled(title, read_corrected_line(updated=updated, sections=sections)), notes=notes)
        rows = keep_early_sends(notes, rows, decisions)
        outcome = file_outcome({r["status"] for r in rows})
        retry_in_s = hold_if_busy(ctx, self.path, title, rows)
        counted = counted_groups(decisions, outcome)
        if retry_in_s is None:
            ctx.decided_by.add(counted)
        try:
            log_file(ctx, rows, notes, outcome=outcome, title=title)
        except Exception as exc:
            # The file is done: a problem describing it mustn't fail it.
            log_swallowed("WARNING", "Couldn't write the job log lines for {}: {!r}", self.path, exc, exc=exc)
        labels = tuple(
            sorted(ONLINE_LABELS[source] for source, answer in self.skipped.items() if answer.reason is Refusal.BUDGET)
        )
        summary = decisions_summary(decisions, types, labels)
        if read_failure:
            # A failed file leads with why; a file whose other type was written keeps its result and adds the failure.
            summary = f"{read_failure}; {summary}" if outcome is FileOutcome.FAILED else f"{summary}; {read_failure}"
        if notes.unanswered and is_shutting_down():
            # The stop can have ended that read. A file that fails in a stop runs again on the next start, and one whose
            # other markers were sent has to as well.
            outcome = FileOutcome.FAILED
        if retry_in_s is not None:
            # The next run keeps what this one wrote as written, as a worker's read keeps an early publish.
            keep_sent(notes, rows, decisions, summary, self.rec)
            keep_held_result(notes, ItemOutcome(outcome.value, summary, rows), counted)
            ctx._run_notes[self.path] = notes.carried()
        return ItemOutcome(outcome.value, summary, rows, retry_in_s=retry_in_s)


# Plain words for a server's stored markers answer that says they weren't used.
_UNUSED_SERVER_MARKERS = {
    RowState.UNUSABLE: "couldn't be used (unreadable, another cut, or its library hides a type in Plex)",
    RowState.PLUGINS_UNKNOWN: "not used (couldn't read its plugins)",
    RowState.OURS_SHOWN: "not used (read by an earlier version; it shows this app's markers now)",
    RowState.OURS_ON_ITEM: "not used (read by an earlier version; its item may show this app's markers now)",
}


def log_pickup(item: ProcessableItem, worker: str, *, ctx: PipelineContext) -> None:
    """Log that a worker started a file (``KindHandlers.pickup_fn``): its title and what it's checked for, as the
    checking stage that ran before it found them (from its path, checking nothing yet known, when no checking stage
    ran it first).

    Args:
        item: The file.
        worker: The worker's display name.
        ctx: The job's context.
    """
    path = item.canonical_path
    notes = ctx._run_notes.get(path)
    title = (notes.title if notes is not None else "") or display_name(path)
    path_ids = ids_from_path(path)
    is_episode = notes.is_episode if notes is not None and notes.is_episode is not None else path_ids.is_episode
    # No checking stage ran first to work out the file's real ids (a server's own kind, an online id lookup): its
    # settings alone still say what it's checked for, rather than wrongly saying every type it could have is off.
    types = notes.types if notes is not None and notes.types is not None else enabled_types(ctx.settings, path_ids)
    if notes is not None:
        notes.start_logged = True
        flush_held(notes)  # a file a worker works on shows what the checking stage found, before the worker's line
    write_line(file_start_line(title, types, is_episode=is_episode, worker=worker))


def _run(
    item: ProcessableItem,
    ctx: PipelineContext,
    *,
    local: bool,
    gpu: str | None = None,
    gpu_device_path: str | None = None,
    phase_callback: Callable[[str], None] | None = None,
    progress_callback: Callable[..., None] | None = None,
    cancel_check: Callable[[], bool] | None = None,
    pause_check: Callable[[], bool] | None = None,
    job_paused: Callable[[], bool] | None = None,
    ffmpeg_threads: int | None = None,
    fallback_callback: Callable[[str], None] | None = None,
    gpu_worker: bool = False,
    worker_name: str | None = None,
    gpu_label: str = "",
) -> ItemOutcome | None:
    """Run one stage of a file under its run lock (``check_item``, ``process_item``).

    ``pause_check`` goes to the detectors (a worker's ``ctx.freeze_check``); ``job_paused`` is the dispatcher's pause
    for the job, which only decides whether a worker waiting for another job's run of the file gives it back.
    ``worker_name`` and ``gpu_label`` name the worker and its GPU in the file's job log lines.
    """
    started = ctx.monotonic()
    if cancel_check and cancel_check():
        early = early_outcome(ctx._run_notes.get(item.canonical_path))
        if early is not None:
            forget_run(ctx, item.canonical_path)
        return early or ItemOutcome(FileOutcome.FAILED.value, _CANCELLED)
    if is_extra(item.canonical_path):
        # No source describes a trailer or featurette and no server lists one as an item, so checking it would only
        # wait (and queue retries) for an item that never comes. Folder jobs and library listings both contain them.
        log_closing(ctx, item.canonical_path, RunNotes(), EXTRAS_NOT_CHECKED)
        return ItemOutcome(FileOutcome.SKIPPED.value, EXTRAS_NOT_CHECKED)
    path = item.canonical_path
    # A worker waiting for another job's run of the file gives it back with a retry (taken as it gives it back) after
    # WORKER_FILE_WAIT_S, or at once while its own job is paused or frozen or the holder is frozen; with no retry left
    # it waits on, for the next run, until the holder is frozen or WORKER_FILE_WAIT_NO_RETRY_S. A cancel ends any wait.
    retried = False
    freeze_check_errors: set[str] = set()

    def stop_waiting(waited_s: float) -> bool:
        nonlocal retried
        if cancel_check and cancel_check():
            return True
        if not local:
            return False  # the check stage never waits (its ``wait_s`` is 0) and never takes a retry promise
        holder_frozen = is_holder_frozen(path, freeze_check_errors)
        paused = bool(job_paused and job_paused()) or bool(pause_check and pause_check())
        if (waited_s >= WORKER_FILE_WAIT_S or paused or holder_frozen) and ctx.promise_busy_retry(path):
            retried = True
            return True
        return holder_frozen or waited_s >= WORKER_FILE_WAIT_NO_RETRY_S

    notes: RunNotes | None = None
    for _ in range(MAX_ATTEMPTS):
        try:
            wait_s = None if local else 0.0
            # The check stage is never frozen (``check_item``), so only a worker's run can hold a file frozen.
            frozen = ctx.freeze_check if local else None
            with file_run_lock(path, wait_s=wait_s, stop=stop_waiting, frozen=frozen) as held:
                if not held:
                    if not local:
                        logger.debug("{} is being run by another job; its worker stage runs it", path)
                        return None
                    kept = ctx._run_notes.get(path)
                    if kept is not None and kept.held_outcome is not None and not (cancel_check and cancel_check()):
                        ended = end_as_held(ctx, path, kept, why=FILE_BUSY_MESSAGE)
                        if ended.retry_in_s is None:
                            count_skipped(ctx, ctx._pending_skips.pop(path, {}))
                        forget_run(ctx, path, held=ended.retry_in_s is not None)
                        return ended
                    early = early_outcome(kept)
                    if early is not None:
                        # What this job already sent stays the file's result; the other job's run reads it.
                        forget_run(ctx, path)
                        if retried:
                            ctx.release_busy_retry(path)
                        return early
                    if cancel_check and cancel_check():
                        forget_run(ctx, path)
                        if retried:
                            ctx.release_busy_retry(path)
                        return ItemOutcome(FileOutcome.FAILED.value, _CANCELLED)
                    given_back = run_by_another_job(item, ctx, retried=retried)
                    forget_run(ctx, path, held=given_back.retry_in_s is not None)
                    if retried and given_back.outcome_key == FileOutcome.NO_OWNERS.value:
                        ctx.release_busy_retry(path)  # nothing to publish for this job: no retry follows it
                    return given_back
                with ctx._running(path):
                    skipped = ctx._pending_skips.pop(path, {})
                    notes = ctx._run_notes.pop(path, None) or RunNotes()
                    start_stage(
                        notes,
                        started,
                        worker=(worker_name or "a worker") if local else "",
                        cpu_rerun=local and gpu_worker and gpu is None,
                    )
                    try:
                        outcome = _FileRun(
                            item,
                            ctx,
                            local=local,
                            gpu=gpu,
                            gpu_device_path=gpu_device_path,
                            gpu_label=gpu_label,
                            phase=phase_callback or no_phase,
                            cancel_check=cancel_check,
                            pause_check=pause_check,
                            skipped=skipped,
                            notes=notes,
                            ffmpeg_threads=ffmpeg_threads,
                            fallback_callback=fallback_callback,
                            gpu_worker=gpu_worker,
                            progress_callback=progress_callback,
                        ).run()
                    except BaseException:
                        # A rerun goes on from here: the retry below after the file changed, or the worker's CPU rerun
                        # after a GPU error; a forced run doesn't ask the sources it already asked again.
                        if skipped:
                            ctx._pending_skips[path] = skipped
                        ctx._run_notes[path] = notes
                        raise
                    if outcome is None:  # handed to a worker
                        if skipped:
                            ctx._pending_skips[path] = skipped
                        ctx._run_notes[path] = notes
                        return None
                    if outcome.outcome_key == FileOutcome.FAILED.value and outcome.message == _CANCELLED:
                        outcome = early_outcome(notes) or outcome
                    if notes.held_outcome is not None:
                        if outcome.outcome_key in _NOTHING_CHECKED or outcome.outcome_key == FileOutcome.SKIPPED.value:
                            ctx.release_busy_retry(path)  # no retry follows a file there is nothing to send for
                        elif (
                            outcome.outcome_key == FileOutcome.FAILED.value
                            and outcome.message != _CANCELLED
                            and not outcome.publisher_rows
                        ):  # the file couldn't be read this time: the held run's result is still the latest
                            log_failure(ctx, path, notes, outcome.message)
                            outcome = end_as_held(ctx, path, notes, error=outcome.message)
                            if outcome.retry_in_s is not None:
                                ctx._run_notes[path] = notes.carried()
                    held = outcome.retry_in_s is not None
                    forget_run(ctx, path, held=held)
                    if held:
                        if skipped:
                            ctx._pending_skips[path] = skipped
                    else:
                        count_skipped(ctx, skipped)
                    if (
                        not notes.logged
                        and outcome.outcome_key == FileOutcome.FAILED.value
                        and outcome.message != _CANCELLED
                    ):
                        log_failure(ctx, path, notes, outcome.message)
                    elif not notes.logged and outcome.outcome_key in _NOTHING_CHECKED:
                        log_closing(ctx, path, notes, outcome.message)
                    elif not notes.logged:
                        flush_held(notes)  # e.g. a cancelled file: its lines so far are still the job's record
                    return outcome
        except FileReplacedError:
            logger.info("{} changed while its markers were detected; detecting again", path)
            ctx._answers_before.pop(path, None)  # what the new file had stored is read again
            ctx._replaced_at_start.pop(path, None)
            if (kept := ctx._run_notes.get(path)) is not None:
                kept.forget_sent()
    forget_run(ctx, path)
    message = "The file kept changing while it was analysed; it will be tried again on the next job"
    log_failure(ctx, path, notes or RunNotes(), message)
    return ItemOutcome(FileOutcome.FAILED.value, message)


def check_item(
    item: ProcessableItem, *, ctx: PipelineContext, cancel_check: Callable[[], bool] | None = None
) -> ItemOutcome | None:
    """Check stage: decide from cheap sources and publish.

    Args:
        item: The file.
        ctx: The job's context.
        cancel_check: True once the job is cancelled.

    Returns:
        The item's outcome, or None when a local detector that needs a worker has to run, or another job is running the
        file (send it to a worker, which waits for that run). A detector that doesn't need one runs here, unless
        another detector that has to run at the same source needs a worker.
    """
    # Never frozen here: the detectors that run on a checking thread are the cheap ones (a season step from cached
    # fingerprints), and a job frozen by its schedule's stop time would otherwise keep checking threads other jobs need.
    return _told_library_health(item.canonical_path, _run(item, ctx, local=False, cancel_check=cancel_check))


def process_item(
    item: ProcessableItem,
    *,
    ctx: PipelineContext,
    gpu: str | None = None,
    gpu_device_path: str | None = None,
    progress_callback: Callable[..., None] | None = None,
    phase_callback: Callable[[str], None] | None = None,
    cancel_check: Callable[[], bool] | None = None,
    pause_check: Callable[[], bool] | None = None,
    ffmpeg_threads: int | None = None,
    fallback_callback: Callable[[str], None] | None = None,
    gpu_worker: bool = False,
    worker_name: str | None = None,
    gpu_label: str = "",
) -> ItemOutcome:
    """Worker stage: the same steps plus local detectors on the worker's GPU/CPU.

    A job paused on its own doesn't block here: the running file finishes (holding a worker for it would keep previews
    from it). Everything paused, or the job's schedule's stop time, freezes the detectors' running ffmpeg where it is,
    as it freezes previews' (``ctx.freeze_check``). A file another job is running is waited for in slices a cancel
    ends. It is given back for the job's retry (``FILE_BUSY``, the promise taken then) after ``WORKER_FILE_WAIT_S``, or
    at once while this job is paused or frozen or the holder is frozen. With no retry to promise it is given back for
    the next run at once when the holder is frozen, else after ``WORKER_FILE_WAIT_NO_RETRY_S``.

    Args:
        item: The file.
        ctx: The job's context.
        gpu: The worker's GPU type, None on a CPU worker.
        gpu_device_path: The worker's device.
        progress_callback: The worker row's progress ``(percent, done_s, total_s, speed, remaining_s)``; the detectors'
            FFmpeg runs report through it as one bar for the file (:class:`.progress.FileProgress`).
        phase_callback: Shows the current step on the worker row.
        cancel_check: True once the job is cancelled.
        pause_check: The dispatcher's pause for the job (its own pause included). Only a wait for another job's run of
            the file uses it (``WORKER_FILE_WAIT_S``); the detectors get ``ctx.freeze_check`` instead.
        ffmpeg_threads: The GPU worker's own ``ffmpeg_threads`` (its GPU's ``gpu_config`` entry); None on a CPU worker
            and for a GPU worker's CPU rerun, which leave ffmpeg its own thread count, as previews do.
        fallback_callback: Shows on the worker's row that a step fell back from the GPU to the CPU inside a detector.
        gpu_worker: Whether a GPU worker runs the file, its CPU rerun included (``gpu`` None): CPU text detection it
            asks for then is its own, not one of the CPU workers' (``TextDetectorPool.detect_boxes``).
        worker_name: The worker's display name, for the file's job log lines.
        gpu_label: The name of the worker's GPU, for the same lines.

    Returns:
        The item's outcome.
    """
    outcome = cast(
        ItemOutcome,
        _run(
            item,
            ctx,
            local=True,
            gpu=gpu,
            gpu_device_path=gpu_device_path,
            phase_callback=phase_callback,
            progress_callback=progress_callback,
            cancel_check=cancel_check,
            pause_check=ctx.freeze_check,
            job_paused=pause_check,
            ffmpeg_threads=ffmpeg_threads,
            fallback_callback=fallback_callback,
            gpu_worker=gpu_worker,
            worker_name=worker_name,
            gpu_label=gpu_label,
        ),
    )
    _told_library_health(item.canonical_path, outcome)
    return outcome


# Outcomes that prove intro & credits ran on the file, so its length was read; the others (skipped, waiting, no owners,
# file gone) never got that far.
_RAN_OUTCOMES = frozenset({FileOutcome.PUBLISHED.value, FileOutcome.UP_TO_DATE.value, FileOutcome.NO_MARKERS.value})


def _told_library_health(path: str, outcome: ItemOutcome | None) -> ItemOutcome | None:
    """Tell Library Health when intro and credits can't be done for a file (no readable length), or now can be.

    Both stages decide files: a file the check stage settles never reaches a worker.

    Args:
        path: The file.
        outcome: The stage's outcome; None (handed to a worker) says nothing yet.

    Returns:
        ``outcome``, unchanged.
    """
    if outcome is None:
        return None
    if outcome.failed and outcome.message == NO_DURATION_MESSAGE:
        record_failure((Feature.INTRO, Feature.CREDITS), path, NO_DURATION_MESSAGE)
    elif outcome.outcome_key in _RAN_OUTCOMES:
        clear_failure((Feature.INTRO, Feature.CREDITS), path)
    return outcome


def kind_handlers(ctx: PipelineContext) -> KindHandlers:
    """Dispatcher handlers bound to one job's context.

    Args:
        ctx: The job's context.

    Returns:
        Handlers for ``submit_items(kind=intro_credits)``.
    """
    return KindHandlers(
        check_fn=lambda item, *, cancel_check=None: check_item(item, ctx=ctx, cancel_check=cancel_check),
        process_fn=lambda item, **kwargs: process_item(item, ctx=ctx, **kwargs),
        pickup_fn=lambda item, worker: log_pickup(item, worker, ctx=ctx),
        outcome_keys=OUTCOME_KEYS,
        check_label="Looking up markers…",
        check_worker_label="Intro & Credits",
        # Half the checking threads, like loudness: a done file's check is mostly waiting on the share and Plex, so
        # more threads finish a scan sooner. The dispatcher keeps a quarter free for preview checks when both run.
        check_share=0.5,
    )
