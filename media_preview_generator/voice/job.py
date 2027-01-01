"""The voice activity job kind: which files need it (check stage), analysing their audio (workers), and the job runner.

It runs on the shared audio job runner of ``audio_jobs.runner`` (``AudioJobKind``), so it has the same dispatcher,
worker pool, priorities, job gate, pause, cancel, resume ledger and retry chain as loudness. A file is checked against
each Plex server with voice activity on for its library: a part Plex (or an earlier job) finished, with its mark and its
blob, is skipped and never reaches a worker.
"""

from __future__ import annotations

import hashlib
import os
import threading
import time
from collections import deque
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import partial
from typing import Any

from loguru import logger

from ..audio_jobs.fingerprint import SourceFingerprint
from ..audio_jobs.kind import (
    FAILED,
    FILE_NOT_FOUND,
    RECHECK_S,
    SOURCE_GONE,
    AudioJobKind,
    PlexAudioContext,
    not_on_disk,
    read_source,
    server_row,
    settle,
)
from ..audio_jobs.nice_level import loudness_nice_level
from ..audio_jobs.owners import feature_owners
from ..audio_jobs.runner import audio_handlers, create_kind_job, run_kind_job, start_kind_job_async
from ..job_kinds import JOB_KIND_LABELS, JOB_KIND_VOICE, PARTLY_FAILED, ItemOutcome, KindHandlers
from ..library_health.failures import clear_failure, record_failure
from ..library_health.models import Feature
from ..markers.external_ids import is_extra
from ..markers.job_log import display_name, titled, write_line
from ..markers.progress import FileProgress
from ..markers.settings import saved_server_node_id
from ..nodes import remote_ops
from ..nodes.executor import current_placement
from ..output.plex_hash import calculate_plex_hash
from ..path_mapping import apply_inverse_path_mappings
from ..plex_db.errors import Capability, DatabaseBusyError, PublishError, SourceChangedError, WrittenUnconfirmed
from ..plex_db.locks import BUSY_TIMEOUT_S, cancellable_waits
from ..plex_db.schema import ANALYSED_TYPES, PLEX_TYPE_EXTRA, PLEX_TYPE_TRACK
from ..processing.types import ProcessableItem
from ..results_versions import registry
from ..servers.base import ServerConfig, ServerType
from . import analyze, written
from . import blob as voice_blob
from .guard import create_voice_db
from .plex_db import VoicePart, mark_done, mark_newer
from .settings import load_server_voice, voice_enabled_anywhere, voice_libraries, voice_matches
from .tracks import AudioTrack, choose_track, fallback_tracks

# This module's clock, so a test can move it without moving every thread's.
_monotonic = time.monotonic

# Seconds of wall clock the worker's speed and time left are measured over, and the least that gives a speed (node
# reports arrive in bursts, so two a few milliseconds apart would show a made-up speed).
SPEED_WINDOW_S = 10.0
SPEED_MIN_SPAN_S = 2.0

LABEL = JOB_KIND_LABELS[JOB_KIND_VOICE]
WRITTEN = "voice_written"
UP_TO_DATE = "voice_up_to_date"
NO_OWNERS = "voice_no_owners"
NOT_IN_LIBRARY = "voice_not_in_library"
# Plex's database couldn't be written just then (Plex restarting, its lock busy), or Plex hasn't read the file's length
# yet: tried again later, like NOT_IN_LIBRARY.
WAITING = "voice_waiting"
# Extras and music, which Plex analyses no voice activity for.
SKIPPED = "voice_skipped"
OUTCOME_KEYS = (
    WRITTEN,
    UP_TO_DATE,
    NO_OWNERS,
    NOT_IN_LIBRARY,
    WAITING,
    SKIPPED,
    FILE_NOT_FOUND,
    SOURCE_GONE,
    PARTLY_FAILED,
    FAILED,
)
EXTRAS_NOT_ANALYSED = "Extras aren't analysed for voice activity"
_NOT_ANALYSED_MESSAGES = {
    PLEX_TYPE_EXTRA: EXTRAS_NOT_ANALYSED,
    PLEX_TYPE_TRACK: "Music isn't analysed for voice activity",
}
NOT_ANALYSED_FALLBACK = "This kind of item isn't analysed for voice activity"
NO_AUDIO = "No audio track"
TRACK_WHY = {
    "selected": "the track selected in Plex",
    "language": "the first track in the Plex owner's audio language",
    "first": "the first track",
}


@dataclass
class VoiceContext(PlexAudioContext):
    """What every item of one voice activity job shares."""

    # Redo only the parts this app wrote with an earlier results version (and only while Plex still holds that blob).
    redo_older: bool = False
    # server id → (the part ids that have a blob, when they were read): one blobs.db query per server per RECHECK_S.
    _blob_ids: dict[str, tuple[frozenset[int], float]] = field(default_factory=dict)
    _blob_locks: dict[str, threading.Lock] = field(default_factory=dict)
    # The ``(results version, blob sha256)`` recorded per ``(server id, part hash)`` (``written``), read once per job
    # and kept current.
    _records: dict[written.Key, tuple[int, str]] | None = None
    _records_lock: threading.Lock = field(default_factory=threading.Lock)

    def _create_db(self, cfg: ServerConfig) -> Any:
        # Kept for the job: the saved server's node is read per request, so a re-pointed server stops it.
        return create_voice_db(cfg, self.registry.get(cfg.id), live_node_id=partial(saved_server_node_id, cfg.id))

    def blob_ids(self, cfg: ServerConfig) -> frozenset[int]:
        """The ids of the server's parts that have a voice activity blob, read at most once per ``RECHECK_S``.

        Raises:
            PublishError: ``blobs.db`` couldn't be read.
        """
        db, _ = self.db(cfg)
        with self._locks_lock:
            lock = self._blob_locks.setdefault(cfg.id, threading.Lock())
        with lock:
            known = self._blob_ids.get(cfg.id)
            if known is not None and _monotonic() - known[1] < RECHECK_S:
                return known[0]
            deadline = _monotonic() + BUSY_TIMEOUT_S
            ids = db.blob_part_ids(deadline=deadline)
            self._blob_ids[cfg.id] = (ids, _monotonic())
            return ids

    def note_blob(self, cfg: ServerConfig, part_id: int) -> None:
        """Add a part this job just wrote to the server's list of parts with a blob."""
        with self._locks_lock:
            lock = self._blob_locks.setdefault(cfg.id, threading.Lock())
        with lock:
            known = self._blob_ids.get(cfg.id)
            if known is not None:
                self._blob_ids[cfg.id] = (known[0] | {part_id}, known[1])

    def forget_cached_reads(self) -> None:
        """Read the blob lists and this app's records again at their next use: another job has written to them."""
        with self._locks_lock:
            locks = list(self._blob_locks.items())
        for server_id, lock in locks:
            # Under the server's lock, so a read already under way can't put the old list back.
            with lock:
                self._blob_ids.pop(server_id, None)
        with self._records_lock:
            self._records = None

    def records(self) -> dict[written.Key, tuple[int, str]]:
        """The ``(results version, blob sha256)`` recorded for each ``(server id, part hash)`` this app wrote; server
        ``""`` holds the rows from before records were per server."""
        with self._records_lock:
            if self._records is None:
                read = written.read_records()
                if read is None:
                    return {}  # unreadable: nothing counts as older, and the next file reads it again
                self._records = read
            return self._records

    def note_written(self, cfg: ServerConfig, part: VoicePart, sha256: str) -> None:
        """Record that this job wrote a part's blob on the server with the current results version. Only the server's
        own record: a legacy row is left for the other server."""
        if part.part_hash and written.record(cfg.id, part.part_hash, sha256):
            with self._records_lock:
                if self._records is not None:
                    self._records = {**self._records, (cfg.id, part.part_hash): (registry.VOICE_VERSION, sha256)}

    def forget_record(self, cfg: ServerConfig, part: VoicePart) -> None:
        """Settle a refused redo: Plex's blob is not the one the record names, so it is no longer the app's to redo.
        When a legacy record exists, which another server may still need, it stays and the server gets its own
        current-version row with an empty sha256 (matches no blob), replacing any own row, so its next redo finds the
        part current instead of analysing it again. With no legacy record the server's own record is dropped."""
        if not part.part_hash:
            return
        if ("", part.part_hash) in self.records():
            self.note_written(cfg, part, "")  # replaces the own row too, so the redo never falls back to the legacy one
            return
        written.forget(cfg.id, [part.part_hash])
        with self._records_lock:
            if self._records is not None:
                self._records = {k: v for k, v in self._records.items() if k != (cfg.id, part.part_hash)}

    def replace_own(self, cfg: ServerConfig, part: VoicePart) -> str | None:
        """The sha256 of the earlier blob a ``redo_older`` job replaces for this part on the server: the one this app
        wrote with an earlier results version, by the server's own record or else the legacy one. None when the job
        isn't a redo or the part has no such record. The sha256 is only a thing to look for: Plex's blob is rewritten
        only if it is exactly that one."""
        if not self.redo_older or not part.part_hash:
            return None
        recorded = written.lookup(self.records(), cfg.id, part.part_hash)
        if recorded is None or recorded[0] >= registry.VOICE_VERSION or not recorded[1]:
            return None  # no record, current, or a refusal's sentinel (no sha): nothing to replace
        return recorded[1]


def owners(canonical_path: str, registry, server_id: str | None = None) -> list[ServerConfig]:
    """The Plex servers voice activity goes to for the file (``feature_owners``)."""
    return feature_owners(canonical_path, registry, server_id, load_server_voice)


def _needs_work(ctx: VoiceContext, cfg: ServerConfig, part: VoicePart, with_blob: frozenset[int]) -> bool:
    """Whether a part gets analysed: its mark or its blob is missing, or a redo replaces the blob this app wrote
    earlier. A mark of a newer version than this app writes is Plex's own to keep.

    Raises:
        PublishError: Plex's mark isn't a version number; the part is left alone.
    """
    if mark_newer(part.mark):
        return False
    if not (mark_done(part.mark) and part.part_id in with_blob):
        return True
    return ctx.replace_own(cfg, part) is not None


def _lookup(ctx: VoiceContext, cfg: ServerConfig, path: str) -> tuple[dict | None, list[VoicePart]]:
    """The server's parts of the file that need analysing; or, instead, the server's row when there's nothing to
    analyse there (not in Plex yet, an extra, no audio, nothing left to do, the database unreadable just then)."""
    try:
        db, why = ctx.db(cfg)
        if why:
            status = WAITING if ctx.state(cfg.id) is Capability.UNREACHABLE else FAILED
            return server_row(cfg, status, why), []
        plex_paths = apply_inverse_path_mappings(path, cfg.path_mappings or [])
        deadline = _monotonic() + BUSY_TIMEOUT_S
        parts = db.read_parts(plex_paths, deadline=deadline)
        if not parts:
            if is_extra(path):
                return server_row(cfg, SKIPPED, EXTRAS_NOT_ANALYSED), []
            return server_row(cfg, NOT_IN_LIBRARY, "Plex hasn't added this file yet"), []
        analysed = [part for part in parts if part.metadata_type in ANALYSED_TYPES]
        if not analysed:
            message = _NOT_ANALYSED_MESSAGES.get(parts[0].metadata_type, NOT_ANALYSED_FALLBACK)
            return server_row(cfg, SKIPPED, message), []
        with_audio = [part for part in analysed if part.tracks]
        if not with_audio:
            return server_row(cfg, UP_TO_DATE, NO_AUDIO), []
        with_blob = ctx.blob_ids(cfg)
        todo = [part for part in with_audio if _needs_work(ctx, cfg, part, with_blob)]
    except (DatabaseBusyError, SourceChangedError, OSError) as exc:
        return server_row(cfg, WAITING, str(exc)), []
    except PublishError as exc:
        status = WAITING if exc.state is Capability.UNREACHABLE else FAILED
        return server_row(cfg, status, f"Couldn't read the file's voice activity in Plex: {exc}"), []
    if any(not part.duration_ms for part in todo):
        return server_row(cfg, WAITING, "Plex hasn't read the file's length yet"), []
    return None, todo


def check_item(item: ProcessableItem, *, ctx: VoiceContext) -> ItemOutcome | None:
    """Check stage: settle a file with nothing to analyse; None sends it to a worker."""
    path = item.canonical_path
    if read_source(path) is None:
        if os.path.normpath(path) in ctx.deleted_paths:
            deleted = "Skipped: import webhook confirmed this absent source was deleted"
            write_line(titled(display_name(path), deleted))
            return ItemOutcome(SOURCE_GONE, deleted)
        return not_on_disk(path, ctx)
    servers = owners(path, ctx.registry, ctx.server_id)
    if not servers:
        return ItemOutcome(NO_OWNERS, "No Plex server has voice activity on for its library")
    rows = []
    for cfg in servers:
        row, todo = _lookup(ctx, cfg, path)
        if row is not None:
            rows.append(row)
            if row["status"] == NOT_IN_LIBRARY:
                ctx.request_plex_scan(cfg, path)
        elif todo:
            return None
        else:
            rows.append(server_row(cfg, UP_TO_DATE))
    return settle(rows, VOICE_KIND)


class _FileRun:
    """One file's analysis across the servers that own it: each audio track is analysed once, whoever asks."""

    def __init__(
        self,
        ctx: VoiceContext,
        path: str,
        cancel_check: Callable[[], bool] | None,
        phase_callback: Callable[[str], None] | None,
        progress_callback: Callable[..., None] | None,
        pause_check: Callable[[], bool] | None = None,
    ) -> None:
        self.ctx = ctx
        self.path = path
        self.title = display_name(path)
        self.cancel_check = cancel_check
        self.phase_callback = phase_callback
        self.progress_callback = progress_callback
        # The job's own freeze check wins over the worker's pause, as loudness does.
        self.pause_check = ctx.freeze_check or pause_check
        self.source: SourceFingerprint | None = None
        self._current_hash: str | None = None
        # (stream index, seconds) → the speech map, or the error that track gave.
        self._results: dict[tuple[int, int], list[bool] | analyze.VoiceNoDecoder] = {}

    def say(self, text: str, level: str = "INFO") -> None:
        write_line(titled(self.title, text), level)

    def verified_source(self, parts: list[VoicePart]) -> SourceFingerprint:
        """The file's identity, proven to be the file Plex indexed for each part.

        Raises:
            SourceChangedError: The file changed, or Plex hasn't indexed it as it is now.
            OSError: The file couldn't be read.
        """
        if self.source is None:
            self.source = SourceFingerprint.read(self.path)
        if self._current_hash is None:
            self._current_hash = calculate_plex_hash(self.path)
        if any(not part.part_hash or part.size is None for part in parts):
            raise SourceChangedError("Plex has not fully indexed the audio source; retry after its scan")
        if any(part.size != self.source.size or part.part_hash != self._current_hash for part in parts):
            raise SourceChangedError("Plex's indexed source differs from the file; retry after Plex scans it")
        self.source.verify()
        return self.source

    def speech_map(self, part: VoicePart, server_name: str) -> list[bool]:
        """The part's per-second speech map from the track Plex would analyse, or the next track ffmpeg can decode.

        Raises:
            analyze.VoiceNoDecoder: No track of the part has a decoder.
            analyze.VoiceError: Analysis failed, was cancelled or timed out.
        """
        chosen = choose_track(
            part.tracks, selected_stream_id=part.selected_stream_id, default_language=part.default_language
        )
        if chosen is None:
            raise analyze.VoiceUnanalysable(f"{self.title} has no audio track")
        first, reason = chosen
        seconds = voice_blob.seconds_for(part.duration_ms or 0)
        attempts = [(first, TRACK_WHY[reason]), *fallback_tracks(part.tracks, first)]
        failure: analyze.VoiceNoDecoder | None = None
        previous: AudioTrack | None = None
        for track, why in attempts:
            if previous is not None:
                self.say(
                    f"FFmpeg can't decode audio track {previous.index} ({previous.codec}); "
                    f"trying audio track {_describe(track)}, {why}"
                )
            previous = track
            known = self._results.get((track.index, seconds))
            if isinstance(known, analyze.VoiceNoDecoder):
                failure = known
                continue
            if known is not None:
                self.say(f"[{server_name}] Using the speech map of audio track {track.index} made for another server")
                return known
            if track is first:
                self.say(f"Analysing audio track {_describe(track)}, {why}")
            try:
                bits = self._run(track, seconds, part.duration_ms)
            except analyze.VoiceNoDecoder as exc:
                self._results[(track.index, seconds)] = exc
                failure = exc
                continue
            self._results[(track.index, seconds)] = bits
            speech = sum(bits) / len(bits) * 100 if bits else 0.0
            self.say(f"Analysed {len(bits)} s of audio, {speech:.0f}% speech")
            return bits
        assert failure is not None
        raise failure

    def _run(self, track: AudioTrack, seconds: int, duration_ms: int | None) -> list[bool]:
        # A remote worker analyses on its node; the writes stay here.
        run = remote_ops.voice_run if current_placement() else analyze.run
        if self.phase_callback:
            self.phase_callback("Voice activity")
        return run(
            self.ctx.ffmpeg,
            self.path,
            track.index,
            seconds,
            cancel_check=self.cancel_check,
            pause_check=self.pause_check,
            on_progress=self._progress(seconds),
            nice_level=loudness_nice_level(),
            timeout_s=analyze.timeout_for(duration_ms),
        )

    def _progress(self, seconds: int) -> Callable[[float], None] | None:
        callback = self.progress_callback
        if callback is None:
            return None

        # (wall clock, audio seconds) over about the last SPEED_WINDOW_S: after a pause the speed shows the new rate
        # about one window later instead of staying low for the rest of the file.
        recent: deque[tuple[float, float]] = deque()

        def report(processed_s: float) -> None:
            percent = max(0.0, min(100.0, processed_s / seconds * 100)) if seconds > 0 else 0.0
            now = _monotonic()
            recent.append((now, processed_s))
            while len(recent) > 1 and now - recent[1][0] >= SPEED_WINDOW_S:
                recent.popleft()
            span = now - recent[0][0]
            speed = (processed_s - recent[0][1]) / span if span >= SPEED_MIN_SPAN_S else 0.0
            shown = f"{speed:.1f}x" if speed > 0 else None
            remaining = max(0.0, seconds - processed_s) / speed if speed > 0 else None
            try:
                callback(percent, processed_s, float(seconds), shown, remaining)
            except Exception as exc:  # a display error must not lose a finished analysis
                logger.warning("Voice activity progress callback failed: {}", exc)

        return report

    def _settle_records(
        self,
        cfg: ServerConfig,
        wrote: list[tuple[VoicePart, bytes]],
        refused: list[VoicePart],
        unredone: set[str | None],
    ) -> None:
        """Record what was written and drop what Plex refused, per part hash. A hash with a copy still to redo
        (``unredone``) keeps its record as it is: it has to keep naming the old blob that copy holds."""
        for part, blob in wrote:
            if part.part_hash not in unredone:
                self.ctx.note_written(cfg, part, hashlib.sha256(blob).hexdigest())
        settled = unredone | {part.part_hash for part, _blob in wrote}
        for part in refused:
            if part.part_hash not in settled:
                self.ctx.forget_record(cfg, part)

    def serve(self, cfg: ServerConfig, todo: list[VoicePart]) -> tuple[dict, bool]:
        """Analyse and write the server's parts that need it.

        Returns:
            The server's outcome row, and whether the file itself can't be analysed (so the next job fails the same
            way), not a cancel, a timeout or a busy Plex.
        """
        ctx = self.ctx
        db, _ = ctx.db(cfg)
        try:
            source = self.verified_source(todo)
        except (DatabaseBusyError, SourceChangedError, OSError) as exc:
            return server_row(cfg, WAITING, str(exc)), False
        errors: list[str] = []
        waiting: list[str] = []
        unanalysable = False
        handled: list[VoicePart] = []
        # Copies of one file share a record, so what each may replace is decided before the first write changes it.
        replacing = {part.part_id: ctx.replace_own(cfg, part) for part in todo}
        unanswered = {part.part_id for part in todo if replacing[part.part_id] is not None}
        wrote: list[tuple[VoicePart, bytes]] = []
        refused: list[VoicePart] = []
        try:
            for part in todo:
                if self.cancel_check and self.cancel_check():
                    errors.append(f"cancelled before part {part.part_id}")
                    break
                try:
                    bits = self.speech_map(part, cfg.name)
                    blob = voice_blob.encode(bits)
                    with cancellable_waits(self.cancel_check):
                        did_write = db.write_part(
                            part.part_id,
                            blob,
                            deadline=_monotonic() + BUSY_TIMEOUT_S,
                            expected=part,
                            source=source,
                            cancel_check=self.cancel_check,
                            replace_own=replacing[part.part_id],
                        )
                    unanswered.discard(part.part_id)
                    if did_write:
                        wrote.append((part, blob))
                        ctx.note_blob(cfg, part.part_id)
                    elif replacing[part.part_id] is not None:
                        refused.append(part)
                    handled.append(part)
                except WrittenUnconfirmed as exc:
                    # Committed in Plex: kept on record, and the problem reported.
                    unanswered.discard(part.part_id)
                    wrote.append((part, blob))
                    ctx.note_blob(cfg, part.part_id)
                    errors.append(str(exc))
                except (DatabaseBusyError, SourceChangedError, analyze.VoiceStalled) as exc:
                    waiting.append(str(exc))
                    break
                except (analyze.VoiceCancelled, analyze.VoiceTimeout) as exc:
                    errors.append(str(exc))
                    break
                except analyze.VoiceUnanalysable as exc:
                    errors.append(str(exc))
                    unanalysable = True
                except analyze.VoiceError as exc:
                    errors.append(str(exc))
                except PublishError as exc:
                    if exc.state is Capability.UNREACHABLE:
                        waiting.append(str(exc))
                        break
                    errors.append(str(exc))
        finally:
            # Also after an unexpected error: a written blob without its record could never be redone.
            self._settle_records(cfg, wrote, refused, {p.part_hash for p in todo if p.part_id in unanswered})
        if not errors and not waiting and handled:
            try:
                db.verify_parts(handled)
                source.verify()
            except (DatabaseBusyError, SourceChangedError) as exc:
                waiting.append(str(exc))
            except PublishError as exc:
                (waiting if exc.state is Capability.UNREACHABLE else errors).append(str(exc))
        if errors:
            return server_row(
                cfg, FAILED, "; ".join([*errors, *waiting]), retryable=bool(waiting)
            ), unanalysable and not waiting
        if waiting:
            return server_row(cfg, WAITING, "; ".join(waiting)), False
        if wrote:
            self.say(f"[{cfg.name}] Wrote voice activity")
            parts = f" for {len(wrote)} parts" if len(wrote) > 1 else ""
            return server_row(cfg, WRITTEN, f"Voice activity written{parts}"), False
        self.say(f"[{cfg.name}] Voice activity was already in Plex")
        return server_row(cfg, UP_TO_DATE, "Voice activity was already in Plex"), False


def _describe(track: AudioTrack) -> str:
    detail = f"{track.codec}, {track.language}" if track.language else track.codec
    return f"{track.index} ({detail})"


def process_item(
    item: ProcessableItem,
    *,
    ctx: VoiceContext,
    cancel_check: Callable[[], bool] | None = None,
    pause_check: Callable[[], bool] | None = None,
    phase_callback: Callable[[str], None] | None = None,
    progress_callback: Callable[..., None] | None = None,
    **_ignored,
) -> ItemOutcome:
    """Analyse each part's audio once, then write the result into each owning server's Plex database.

    A GPU worker never takes this kind (``CPU_ONLY_KINDS``).
    """
    if cancel_check and cancel_check():
        return ItemOutcome(FAILED, "Voice activity analysis cancelled")
    path = item.canonical_path
    # One analysis serves every server; when another is needed (a file of another length), the bar stays full.
    progress = None if progress_callback is None else FileProgress(progress_callback, step_fills=1.0)
    run = _FileRun(ctx, path, cancel_check, phase_callback, progress, pause_check)
    rows = []
    unanalysable = False
    for cfg in owners(path, ctx.registry, ctx.server_id):
        row, todo = _lookup(ctx, cfg, path)
        if row is None:
            row, cant = run.serve(cfg, todo)
            unanalysable = unanalysable or cant
        rows.append(row)
    if progress is not None:
        progress.finish()
    if not rows:
        return ItemOutcome(NO_OWNERS, "No Plex server has voice activity on for its library")
    outcome = settle(rows, VOICE_KIND)
    if outcome.failed and unanalysable:
        record_failure((Feature.VOICE,), path, outcome.message)
    elif outcome.outcome_key in (WRITTEN, UP_TO_DATE):
        clear_failure((Feature.VOICE,), path)
    return outcome


def kind_handlers(
    ctx: VoiceContext,
    *,
    active_files_callback: Callable[[str, bool], None] | None = None,
    completion_ledger: Any = None,
) -> KindHandlers:
    """The voice activity kind's handlers for one job."""
    return audio_handlers(
        ctx,
        kind=VOICE_KIND.kind,
        up_to_date=VOICE_KIND.up_to_date,
        check=lambda item, **kwargs: check_item(item, **kwargs),
        process=lambda item, **kwargs: process_item(item, **kwargs),
        forget_cached_reads=lambda: ctx.forget_cached_reads(),
        outcome_keys=OUTCOME_KEYS,
        check_label="Checking Plex voice activity…",
        check_worker_label="Voice activity",
        active_files_callback=active_files_callback,
        completion_ledger=completion_ledger,
    )


def run_voice_job(job_id: str) -> None:
    """Run or resume one voice activity job."""
    run_kind_job(job_id, VOICE_KIND)


def start_voice_job_async(job_id: str, config_overrides: dict | None = None) -> None:
    """Start the voice activity job on a daemon thread."""
    start_kind_job_async(job_id, VOICE_KIND, config_overrides)


def create_voice_job(**kwargs: Any):
    """Create and start a voice activity job; takes the arguments of ``create_loudness_job``."""
    return create_kind_job(VOICE_KIND, **kwargs)


# Late-bound, so a replaced module name applies to a running kind.
VOICE_KIND = AudioJobKind(
    kind=JOB_KIND_VOICE,
    label=LABEL,
    noun="voice activity",
    written=WRITTEN,
    up_to_date=UP_TO_DATE,
    waiting=WAITING,
    not_in_library=NOT_IN_LIBRARY,
    skipped=SKIPPED,
    enabled=lambda server: server.type is ServerType.PLEX and load_server_voice(server).enabled,
    enabled_anywhere=lambda configs: voice_enabled_anywhere(configs),
    matches=lambda path, configs: voice_matches(path, configs),
    libraries=lambda server: voice_libraries(server),
    pick_ffmpeg=lambda configured: configured,
    make_context=lambda **kwargs: VoiceContext(**kwargs),
    check_item=lambda *args, **kwargs: check_item(*args, **kwargs),
    handlers=lambda *args, **kwargs: kind_handlers(*args, **kwargs),
    create=lambda *args, **kwargs: create_voice_job(*args, **kwargs),
    start=lambda *args, **kwargs: start_voice_job_async(*args, **kwargs),
    run=lambda job_id: run_voice_job(job_id),
)
