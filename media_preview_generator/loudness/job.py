"""The loudness job kind: which files need it (check stage), analysing their streams (workers), and the job runner.

Runs through the same dispatcher, worker pool, priorities, job gate, pause and cancel as previews and Intro & Credits
(``job_kinds.KindHandlers``). A file is checked against each Plex server with loudness on for its library: streams
Plex already analysed are skipped, so a file Plex (or an earlier job) finished never reaches a worker.
"""

from __future__ import annotations

import os
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass, field
from functools import partial
from typing import Any, cast

from loguru import logger

from ..audio_jobs.fingerprint import SourceFingerprint
from ..audio_jobs.kind import (
    FAILED,
    FILE_NOT_FOUND,
    SOURCE_GONE,
    AudioJobKind,
    PlexAudioContext,
    not_on_disk,
    read_source,
    server_row,
    settle,
)
from ..audio_jobs.ledger import CompletionLedger
from ..audio_jobs.nice_level import loudness_nice_level
from ..audio_jobs.owners import feature_owners
from ..audio_jobs.runner import (
    audio_handlers,
    create_kind_job,
    run_kind_job,
    start_kind_job_async,
)
from ..job_kinds import JOB_KIND_LABELS, JOB_KIND_LOUDNESS, PARTLY_FAILED, ItemOutcome, KindHandlers
from ..jobs.worker import JOB_LOG_SKIP
from ..library_health.failures import clear_failure, record_failure
from ..library_health.models import Feature
from ..markers.external_ids import is_extra
from ..markers.job_log import display_name, write_line
from ..markers.progress import FileProgress
from ..markers.settings import saved_server_node_id
from ..nodes import remote_ops
from ..nodes.executor import current_placement
from ..output.plex_hash import calculate_plex_hash
from ..path_mapping import apply_inverse_path_mappings
from ..plex_db.database import LocalPlexDb
from ..plex_db.errors import (
    Capability,
    DatabaseBusyError,
    NotAnalysedError,
    PublishError,
    SourceChangedError,
    WrittenUnconfirmed,
)
from ..plex_db.locks import BUSY_TIMEOUT_S, cancellable_waits
from ..plex_db.schema import PLEX_TYPE_EXTRA
from ..processing.types import ProcessableItem
from ..results_versions import registry as results_registry
from ..servers.base import ServerConfig, ServerType
from . import analyze, measured, silent, undecodable
from .guard import GuardedLoudnessDb, RemoteLoudnessDb, create_loudness_db
from .plex_db import (
    AudioStream,
    decode_extra_data,
    has_silent_loudness,
    mark_item,
    needs_analysis,
    read_item_snapshot,
    read_streams,
    write_stream,
)
from .settings import load_server_loudness, loudness_enabled_anywhere, loudness_libraries, loudness_matches

LABEL = JOB_KIND_LABELS[JOB_KIND_LOUDNESS]
WRITTEN = "loudness_written"
UP_TO_DATE = "loudness_up_to_date"
NO_OWNERS = "loudness_no_owners"
NOT_IN_LIBRARY = "loudness_not_in_library"
# Plex's database couldn't be written just then (Plex restarting, its lock busy): tried again later, like
# NOT_IN_LIBRARY.
WAITING = "loudness_waiting"
# A trailer or other extra, as Plex lists it (``plex_db.schema.PLEX_TYPE_EXTRA``), or by its path
# (``external_ids.is_extra``) when Plex doesn't list the file: Plex reads no loudness for one, as markers check none.
SKIPPED = "loudness_skipped"
LEFT_TO_JOB = "loudness_left_to_job"
EXTRAS_NOT_ANALYSED = "Extras aren't analysed for loudness"
OUTCOME_KEYS = (
    WRITTEN,
    UP_TO_DATE,
    NO_OWNERS,
    NOT_IN_LIBRARY,
    WAITING,
    SKIPPED,
    LEFT_TO_JOB,
    FILE_NOT_FOUND,
    SOURCE_GONE,
    PARTLY_FAILED,
    FAILED,
)
# A batch uses one decoder and loudnorm filter per track concurrently; keep its peak CPU and memory bounded.
MAX_AUDIO_BATCH = 3


@dataclass
class LoudnessContext(PlexAudioContext):
    """What every item of one loudness job shares."""

    # What this ffmpeg can't measure, read from loudness.db on first use and kept current as this job records more.
    _undecodable: frozenset[tuple[str, int, str]] | None = None
    _undecodable_lock: threading.Lock = field(default_factory=threading.Lock)
    # Streams already measured silent over their whole length (``silent``), read and kept current the same way.
    _silent: frozenset[tuple[str, int, str]] | None = None
    _silent_lock: threading.Lock = field(default_factory=threading.Lock)
    # Redo the streams this app measured with an earlier results version (and only those).
    redo_older: bool = False
    # The results version and fingerprint recorded per stream (``measured``), read once per job and kept current as it
    # writes.
    _measured: dict[measured.Key, tuple[int, str | None]] | None = None
    _measured_lock: threading.Lock = field(default_factory=threading.Lock)

    def undecodable_keys(self) -> frozenset[tuple[str, int, str]]:
        """The ``(part hash, stream index, codec)`` keys this job's ffmpeg can't measure, read once per job."""
        with self._undecodable_lock:
            return self._load_undecodable()

    def note_undecodable(self, streams: list[AudioStream]) -> None:
        """Add streams this job just recorded as ones it can't measure."""
        with self._undecodable_lock:
            if self._undecodable is not None:  # not loaded yet: the first read gets these from loudness.db
                self._undecodable = self._undecodable | {
                    (s.part_hash, s.index, s.codec) for s in streams if s.part_hash
                }

    def _load_undecodable(self) -> frozenset[tuple[str, int, str]]:
        if self._undecodable is None:
            read = undecodable.read_skipped_keys(undecodable.ffmpeg_identity(self.ffmpeg))
            if read is None:
                return frozenset()  # unreadable: not remembered, so the next file reads it again
            self._undecodable = read
        return self._undecodable

    def forget_cached_reads(self) -> None:
        """Read this app's records again at their next use: another job has written to them."""
        with self._silent_lock:
            self._silent = None
        with self._measured_lock:
            self._measured = None
        with self._undecodable_lock:
            self._undecodable = None

    def silent_keys(self) -> frozenset[tuple[str, int, str]]:
        """The ``(part hash, stream index, codec)`` keys already measured silent over their whole length."""
        with self._silent_lock:
            if self._silent is None:
                read = silent.read_keys()
                if read is None:
                    return frozenset()  # unreadable: the next file reads it again
                self._silent = read
            return self._silent

    def note_silent(self, streams: list[AudioStream]) -> None:
        """Add streams this job just recorded as silent."""
        with self._silent_lock:
            if self._silent is not None:
                self._silent = self._silent | {(s.part_hash, s.index, s.codec) for s in streams if s.part_hash}

    def measured_records(self) -> dict[measured.Key, tuple[int, str | None]]:
        """The ``(results version, fingerprint)`` recorded for each ``(server id, part hash, stream index, codec)`` this
        app measured; server ``""`` holds the rows from before records were per server."""
        with self._measured_lock:
            if self._measured is None:
                read = measured.read_records()
                if read is None:
                    return {}  # unreadable: nothing counts as older, and the next file reads it again
                self._measured = read
            return self._measured

    def note_measured(self, cfg: ServerConfig, stream: AudioStream, fingerprint: str | None) -> None:
        """Record that this job measured a stream on the server with the current results version. Only the server's
        own record: a legacy row is left for the other server."""
        with self._measured_lock:
            if self._measured is not None and stream.part_hash:
                self._measured = {
                    **self._measured,
                    (cfg.id, stream.part_hash, stream.index, stream.codec): (
                        results_registry.LOUDNESS_VERSION,
                        fingerprint,
                    ),
                }

    def forget_measured(self, cfg: ServerConfig, stream: AudioStream) -> None:
        """Settle a stream that is no longer the app's to redo on this server. When a legacy record exists, which
        another server may still need, it stays and the server gets its own current-version row with a fingerprint
        that never matches (replacing any own row), so its next redo finds nothing to do instead of reading the legacy
        row again. With no legacy record the server's own record is dropped."""
        if not stream.part_hash:
            return
        key = (stream.part_hash, stream.index, stream.codec)
        if (measured.LEGACY_SERVER, *key) in self.measured_records():
            if measured.record(cfg.id, *key, fingerprint=measured.NEVER_MATCHES):
                self.note_measured(cfg, stream, measured.NEVER_MATCHES)
            return
        measured.forget(cfg.id, [key])
        with self._measured_lock:
            if self._measured is not None:
                self._measured = {k: v for k, v in self._measured.items() if k != (cfg.id, *key)}

    def _create_db(self, cfg: ServerConfig) -> LocalPlexDb | RemoteLoudnessDb:
        # Kept for the job: the saved server's node is read per request, so a re-pointed server stops it.
        return create_loudness_db(cfg, self.registry.get(cfg.id), live_node_id=partial(saved_server_node_id, cfg.id))


def owners(canonical_path: str, registry, server_id: str | None = None) -> list[ServerConfig]:
    """The Plex servers loudness goes to for the file (``feature_owners``)."""
    return feature_owners(canonical_path, registry, server_id, load_server_loudness)


def _verify_source(
    path: str, streams: list[AudioStream], source: SourceFingerprint, *, trust_server_hash: bool
) -> None:
    """Prove the file is the one Plex indexed for ``streams``, and unchanged since ``source`` was read.

    Raises:
        SourceChangedError: The file changed, or Plex hasn't indexed it as it is now.
        OSError: The file couldn't be read.
    """
    if any(not s.part_hash or s.part_size is None for s in streams):
        raise SourceChangedError("Plex has not fully indexed the audio source; retry after its scan")
    current_hash = None if trust_server_hash else calculate_plex_hash(path, fingerprint=source[1:])
    source.verify()
    if any((current_hash is not None and s.part_hash != current_hash) or s.part_size != source.size for s in streams):
        raise SourceChangedError("Plex's indexed source differs from the file; retry after its scan")


def _lookup(
    ctx: LoudnessContext,
    cfg: ServerConfig,
    path: str,
    source: SourceFingerprint | None = None,
    *,
    trust_server_hash: bool = False,
) -> tuple[dict | None, list[AudioStream], list[AudioStream]]:
    """The file's audio streams in the server's Plex and those to measure (without loudness yet, or stored as ``-inf``
    and not measured again since, ``_remeasure_silent``); or, instead, the server's row when
    there's nothing to analyse there (not in Plex yet, no audio track, the database unreadable just then).

    ``source`` is the file's identity the caller already read; the one re-stat at the end proves it didn't change.
    ``trust_server_hash`` skips reading the file when Plex's recorded size equals its current size."""
    try:
        db, why = ctx.db(cfg)
        if why:
            status = WAITING if ctx.state(cfg.id) is Capability.UNREACHABLE else FAILED
            return server_row(cfg, status, why), [], []
        plex_paths = apply_inverse_path_mappings(path, cfg.path_mappings or [])
        streams, in_plex = read_streams(db, plex_paths, deadline=time.monotonic() + BUSY_TIMEOUT_S)
        if streams:
            source = source or SourceFingerprint.read(path)
            _verify_source(path, streams, source, trust_server_hash=trust_server_hash)
        skipped = ctx.undecodable_keys()
        present = [s for s in streams if not undecodable.is_skipped(s, skipped)]
        unmeasured = [s for s in present if needs_analysis(s) or _remeasure_silent(ctx, db, s)]
        _forget_remeasured(ctx, cfg, db, [s for s in present if s not in unmeasured])
        needed = [s for s in present if s in unmeasured or _redo_older_stream(ctx, cfg, db, s)]
    except (DatabaseBusyError, SourceChangedError, OSError) as exc:
        return server_row(cfg, WAITING, str(exc)), [], []
    except NotAnalysedError as exc:
        if exc.plex_type == PLEX_TYPE_EXTRA:
            return server_row(cfg, SKIPPED, EXTRAS_NOT_ANALYSED), [], []
        return server_row(cfg, FAILED, f"Couldn't read the file's audio streams in Plex: {exc}"), [], []
    except PublishError as exc:
        status = WAITING if exc.state is Capability.UNREACHABLE else FAILED
        return server_row(cfg, status, f"Couldn't read the file's audio streams in Plex: {exc}"), [], []
    if (
        streams
        and not needed
        and all(s.item_marked for s in streams)
        and isinstance(db, GuardedLoudnessDb | RemoteLoudnessDb)
    ):
        try:
            # verify_streams requires complete loudness on every stream it is given, which ones this ffmpeg can't
            # measure never have.
            db.verify_streams(present)
            cast(SourceFingerprint, source).verify()
        except (DatabaseBusyError, SourceChangedError, OSError) as exc:
            return server_row(cfg, WAITING, str(exc)), [], []
        except PublishError as exc:
            status = WAITING if exc.state is Capability.UNREACHABLE else FAILED
            return server_row(cfg, status, str(exc)), [], []
    if not in_plex and is_extra(path):
        # Plex ignores some extras (samples) and lists the rest as extras: waiting for it to add one would only retry.
        return server_row(cfg, SKIPPED, EXTRAS_NOT_ANALYSED), [], []
    if not in_plex:
        return server_row(cfg, NOT_IN_LIBRARY, "Plex hasn't added this file yet"), [], []
    if not streams:
        return server_row(cfg, UP_TO_DATE, "No audio track"), [], []
    return None, streams, needed


def _remeasure_silent(ctx: LoudnessContext, db: LocalPlexDb | RemoteLoudnessDb, stream: AudioStream) -> bool:
    """Whether a stream stored as ``-inf`` gets measured again: once per file, on a local Plex database only, since a
    Plex database node can't replace stored loudness. Older releases stored ``-inf`` for audio that changed near its
    end (``silent``)."""
    return (
        not isinstance(db, RemoteLoudnessDb)
        and has_silent_loudness(stream.extra_data)
        and (stream.part_hash, stream.index, stream.codec) not in ctx.silent_keys()
    )


def _recorded_value(
    ctx: LoudnessContext, cfg: ServerConfig, db: LocalPlexDb | RemoteLoudnessDb, stream: AudioStream
) -> tuple[int, bool] | None:
    """For a ``redo_older`` job, the results version recorded for a stream and whether Plex's row still holds what the
    app wrote. None when there is nothing to judge: no redo, no record (Plex's own, or this app's before versions were
    recorded), a refusal's sentinel, or a Plex database node, which can't replace stored loudness."""
    if not ctx.redo_older or isinstance(db, RemoteLoudnessDb) or not stream.part_hash:
        return None
    recorded = measured.lookup(ctx.measured_records(), cfg.id, stream.part_hash, stream.index, stream.codec)
    if recorded is None:
        return None
    version, written = recorded
    if written == measured.NEVER_MATCHES:
        return None  # a refusal's sentinel: no values of the app's to compare
    holds = written is not None and written == measured.fingerprint(decode_extra_data(stream.extra_data)[0])
    return version, holds


def _redo_older_stream(
    ctx: LoudnessContext, cfg: ServerConfig, db: LocalPlexDb | RemoteLoudnessDb, stream: AudioStream
) -> bool:
    """Whether a ``redo_older`` job measures a stream again: this app measured it with an earlier results version
    (by the server's own record, else the legacy one) and Plex's row still holds what the app wrote."""
    recorded = _recorded_value(ctx, cfg, db, stream)
    return recorded is not None and recorded[1] and recorded[0] < results_registry.LOUDNESS_VERSION


def _forget_remeasured(
    ctx: LoudnessContext, cfg: ServerConfig, db: LocalPlexDb | RemoteLoudnessDb, streams: list[AudioStream]
) -> None:
    """Settle the records no row matches any more: Plex measured those streams again, so they are Plex's
    (``forget_measured``; a legacy record is left for the other servers). One file can be listed under several items
    that share a record, so it stays while any of their rows still holds what the app wrote."""
    held: set[tuple[str | None, int, str]] = set()
    remeasured: dict[tuple[str | None, int, str], AudioStream] = {}
    for stream in streams:
        recorded = _recorded_value(ctx, cfg, db, stream)
        if recorded is None:
            continue
        key = (stream.part_hash, stream.index, stream.codec)
        if recorded[1]:
            held.add(key)
        else:
            remeasured[key] = stream
    for key, stream in remeasured.items():
        if key not in held:
            ctx.forget_measured(cfg, stream)


def _skip_undecodable(
    path: str, index: int, same: list[AudioStream], exc: analyze.LoudnessCantMeasure, ffmpeg: str
) -> tuple[bool, str]:
    """Remember a stream this ffmpeg can't measure so it isn't tried again until the file or the ffmpeg changes.

    Returns:
        Whether every row of the stream was remembered, and the text for the outcome row.
    """
    codec = same[0].codec
    if isinstance(exc, analyze.LoudnessNoDecoder):
        why, what = "FFmpeg can't decode it", f"ffmpeg can't decode audio track {index} ({codec})"
    else:
        why, what = "its audio format changes mid-track", f"audio track {index} ({codec}) changes format mid-track"
    identity = undecodable.ffmpeg_identity(ffmpeg)
    remembered = all(undecodable.record(s.part_hash, s.index, s.codec, str(exc), identity) for s in same)
    if not remembered:
        return False, f"stream {index} ({codec}): {why} and that couldn't be remembered: {exc}"
    write_line(f"{display_name(path)}: {what}; loudness skips it")
    logger.bind(**{JOB_LOG_SKIP: True}).info("{}: {}; loudness skips it", os.path.basename(path), what)
    return True, f"stream {index} ({codec}) skipped: {why}"


def check_item(item: ProcessableItem, *, ctx: LoudnessContext) -> ItemOutcome | None:
    """Check stage: settle a file with nothing to analyse; None sends it to a worker."""
    path = item.canonical_path
    source = read_source(path)
    if source is None:
        if os.path.normpath(path) in ctx.deleted_paths:
            deleted = "Skipped: import webhook confirmed this absent source was deleted"
            write_line(f"{display_name(path)}: {deleted}")
            return ItemOutcome(SOURCE_GONE, deleted)
        return not_on_disk(path, ctx)
    servers = owners(path, ctx.registry, ctx.server_id)
    if not servers:
        return ItemOutcome(NO_OWNERS, "No Plex server has loudness on for its library")
    rows = []
    for cfg in servers:
        row, streams, todo = _lookup(ctx, cfg, path, source, trust_server_hash=ctx.trust_server_hash)
        if row is not None:
            rows.append(row)
            if row["status"] == NOT_IN_LIBRARY:
                ctx.request_plex_scan(cfg, path)
        elif todo or not all(s.item_marked for s in streams):
            # Analysis to do, or an item analysed but not yet marked (Plex would analyse it again).
            return None
        else:
            rows.append(server_row(cfg, UP_TO_DATE))
    outcome = settle(rows, LOUDNESS_KIND)
    if outcome.outcome_key == SKIPPED:
        write_line(f"{display_name(path)}: {EXTRAS_NOT_ANALYSED}")
    return outcome


def _stream_progress_reporter(
    progress_callback: Callable[[float, float, float, str | None, float | None], None] | None,
    *,
    n: int,
    streams: int,
    durations_s: list[float],
) -> Callable[[float, float | None], None] | None:
    """The ``analyze.run`` progress hook for stream ``n`` (1-based) of ``streams``: a batch of that one track."""
    return _batch_progress_reporter(
        progress_callback,
        first=n,
        count=1,
        streams=streams,
        duration_s=durations_s[n - 1],
        later_s=sum(durations_s[n:]),
    )


def _batch_progress_reporter(
    progress_callback: Callable[[float, float, float, str | None, float | None], None] | None,
    *,
    first: int,
    count: int,
    streams: int,
    duration_s: float,
    later_s: float,
) -> Callable[[float, float | None], None] | None:
    """Report parallel audio tracks as one file-time span covering ``count`` stream slots, in the worker callback's
    terms.

    The percent spans the whole file: finished streams plus this span's fraction, each stream counting equally. The ETA
    is this span's remainder plus ``later_s``, the later streams' lengths, at the current speed.
    """
    if progress_callback is None:
        return None

    def report(processed_s: float, speed_x: float | None) -> None:
        fraction = min(1.0, processed_s / duration_s) if duration_s > 0 else 0.0
        percent = max(0.0, min(100.0, (first - 1 + count * fraction) / streams * 100))
        remaining = (max(0.0, duration_s - processed_s) + later_s) / speed_x if speed_x and duration_s > 0 else None
        progress_callback(percent, processed_s, duration_s, f"{speed_x:.1f}x" if speed_x else None, remaining)

    return report


class _ServerRun:
    """One file on one server: each missing audio stream is measured once, written, its items marked and read back."""

    def __init__(
        self,
        ctx: LoudnessContext,
        cfg: ServerConfig,
        path: str,
        streams: list[AudioStream],
        needed: list[AudioStream],
        *,
        cancel_check: Callable[[], bool] | None,
        pause_check: Callable[[], bool] | None,
        phase_callback: Callable[[str], None] | None,
        progress_callback: Callable[[float, float, float, str | None, float | None], None] | None,
    ) -> None:
        self.ctx = ctx
        self.cfg = cfg
        self.path = path
        self.streams = streams
        self.db, _ = ctx.db(cfg)
        self.cancel_check = cancel_check
        # The job's own freeze check wins over the worker's pause.
        self.pause_check = ctx.freeze_check or pause_check
        self.phase_callback = phase_callback
        self.progress_callback = progress_callback
        # Plex can list one file under several parts (duplicate items): the same stream of the same file is analysed
        # once and written to each.
        by_index: dict[int, list[AudioStream]] = {}
        for stream in needed:
            by_index.setdefault(stream.index, []).append(stream)
        self.ordered = sorted(by_index.items())
        self.durations_s = [(same[0].duration_ms or 0) / 1000 for _index, same in self.ordered]
        # Decided for every copy before the first write, which changes the record they share.
        self.redo = {s.id for s in needed if _redo_older_stream(ctx, cfg, self.db, s)}
        self.written = 0
        self.marked = 0
        self.errors: list[str] = []
        self.waiting: list[str] = []
        self.skipped: list[str] = []
        self.measure_failed = False

    def run(self, source: SourceFingerprint | None) -> tuple[dict, bool]:
        """Do the whole file on this server.

        Args:
            source: The file's identity, read before ``streams`` were looked up.

        Returns:
            The server's outcome row, and whether ffmpeg failed on the file itself.
        """
        try:
            source = source or SourceFingerprint.read(self.path)
            snapshots = {
                item_id: read_item_snapshot(self.db, item_id, deadline=time.monotonic() + BUSY_TIMEOUT_S)
                for item_id in {s.metadata_item_id for s in self.streams}
            }
            source.verify()
        except (DatabaseBusyError, SourceChangedError, OSError) as exc:
            return server_row(self.cfg, WAITING, str(exc)), False
        except PublishError as exc:
            status = WAITING if exc.state is Capability.UNREACHABLE else FAILED
            return server_row(self.cfg, status, str(exc)), False
        self._analyse(source)
        if not self.errors and not self.waiting:
            self._mark_items(source, snapshots)
        if not self.errors and not self.waiting and isinstance(self.db, GuardedLoudnessDb | RemoteLoudnessDb):
            self._read_back(source)
        return self._row(), self.measure_failed and bool(self.errors) and not self.waiting

    def _cancelled(self) -> bool:
        return bool(self.cancel_check and self.cancel_check())

    def _analyse(self, source: SourceFingerprint) -> None:
        for index, same in self.ordered:
            if has_silent_loudness(same[0].extra_data):
                write_line(
                    f"{display_name(self.path)}: audio track {index} ({same[0].codec}) was stored as silent; "
                    "measuring it again over the whole track"
                )
        for start in range(0, len(self.ordered), MAX_AUDIO_BATCH):
            group = self.ordered[start : start + MAX_AUDIO_BATCH]
            batch_fields = self._measure_batch(start, group, source)
            if batch_fields is None:
                return
            for offset, (index, same) in enumerate(group):
                last_of_group = offset == len(group) - 1
                if not self._stream(start + offset + 1, index, same, batch_fields, last_of_group, source):
                    return

    def _measure_batch(
        self, start: int, group: list[tuple[int, list[AudioStream]]], source: SourceFingerprint
    ) -> dict[int, dict[str, str] | analyze.LoudnessError] | None:
        """Measure a group of several tracks in one read of the file.

        Returns:
            Each stream's fields or its own error; empty when the tracks are to be measured one at a time (a group of
            one, or a batch that failed); None when the file stops here.
        """
        if len(group) == 1:
            return {}
        if self._cancelled():
            self.errors.append(f"cancelled before stream {group[0][0]}")
            return None
        total = len(self.ordered)
        if self.phase_callback:
            self.phase_callback(f"Loudness {start + 1}-{start + len(group)}/{total}")
        # A remote worker measures on its node; the writes stay here.
        run_many = remote_ops.loudness_run_many if current_placement() else analyze.run_many
        try:
            return run_many(
                self.ctx.ffmpeg,
                self.path,
                [(index, same[0].codec, same[0].duration_ms) for index, same in group],
                cancel_check=self.cancel_check,
                pause_check=self.pause_check,
                nice_level=loudness_nice_level(),
                on_progress=_batch_progress_reporter(
                    self.progress_callback,
                    first=start + 1,
                    count=len(group),
                    streams=total,
                    duration_s=max(self.durations_s[start : start + len(group)]),
                    later_s=sum(
                        max(self.durations_s[next_start : next_start + MAX_AUDIO_BATCH])
                        for next_start in range(start + len(group), total, MAX_AUDIO_BATCH)
                    ),
                ),
            )
        except analyze.LoudnessStalled as exc:
            self.waiting.append(str(exc))
            return None
        except (analyze.LoudnessCancelled, analyze.LoudnessTimeout) as exc:
            self.errors.append(f"streams {[index for index, _same in group]}: {exc}")
            return None
        except analyze.LoudnessError as exc:
            if self._cancelled():
                self.errors.append(f"cancelled before retrying streams {[index for index, _same in group]}")
                return None
            try:
                source.verify()
            except (SourceChangedError, OSError) as changed:
                self.waiting.append(str(changed))
                return None
            logger.warning(
                "Loudness batch failed for {}: {}; retrying its streams separately", os.path.basename(self.path), exc
            )
            return {}

    def _stream(
        self,
        n: int,
        index: int,
        same: list[AudioStream],
        batch_fields: dict[int, dict[str, str] | analyze.LoudnessError],
        last_of_group: bool,
        source: SourceFingerprint,
    ) -> bool:
        """Measure (unless the batch did) and write one stream; False when the file stops here."""
        if self._cancelled():
            self.errors.append(f"cancelled before stream {index}")
            return False
        label = f"stream {index} ({same[0].codec})"
        if self.phase_callback and not batch_fields:
            self.phase_callback(f"Loudness {n}/{len(self.ordered)}")
        try:
            fields = batch_fields.get(index)
            if isinstance(fields, analyze.LoudnessError):
                # A single-track run would hit the same deterministic failure.
                self.errors.append(f"{label}: {fields}")
                self.measure_failed = self.measure_failed or isinstance(fields, analyze.LoudnessUnmeasurable)
                return True
            if fields is None:
                fields = self._measure_one(n, index, same[0])
            self._write(same, fields, source)
            if fields["ln:loudness"] == "-inf" and all(silent.record(s.part_hash, s.index, s.codec) for s in same):
                self.ctx.note_silent(same)
            if self.progress_callback and (not batch_fields or last_of_group):
                duration_s = self.durations_s[n - 1]
                try:
                    self.progress_callback(n / len(self.ordered) * 100, duration_s, duration_s, None, 0.0)
                except Exception as exc:  # a display error must not lose a finished measurement
                    logger.warning("Loudness progress callback failed: {}", exc)
        except (DatabaseBusyError, SourceChangedError, analyze.LoudnessStalled) as exc:
            self.waiting.append(f"{label}: {exc}")
            return False
        except analyze.LoudnessCantMeasure as exc:
            remembered, text = _skip_undecodable(self.path, index, same, exc, self.ctx.ffmpeg)
            if remembered:
                self.ctx.note_undecodable(same)
                for stream in same:
                    self.ctx.forget_measured(self.cfg, stream)
            (self.skipped if remembered else self.errors).append(text)
        except (analyze.LoudnessError, PublishError) as exc:
            if isinstance(exc, PublishError) and exc.state is Capability.UNREACHABLE:
                self.waiting.append(f"{label}: {exc}")
                return False
            self.errors.append(f"{label}: {exc}")
            self.measure_failed = self.measure_failed or isinstance(exc, analyze.LoudnessUnmeasurable)
        return True

    def _measure_one(self, n: int, index: int, stream: AudioStream) -> dict[str, str]:
        run_one = remote_ops.loudness_run if current_placement() else analyze.run
        return run_one(
            self.ctx.ffmpeg,
            self.path,
            index,
            duration_ms=stream.duration_ms,
            codec=stream.codec,
            cancel_check=self.cancel_check,
            pause_check=self.pause_check,
            nice_level=loudness_nice_level(),
            on_progress=_stream_progress_reporter(
                self.progress_callback, n=n, streams=len(self.ordered), durations_s=self.durations_s
            ),
        )

    def _write(self, same: list[AudioStream], fields: dict[str, str], source: SourceFingerprint) -> None:
        """Write one measurement to every copy of a stream, then record it for the results version."""
        written: list[AudioStream] = []
        unredone = {s.id for s in same if s.id in self.redo}
        try:
            with cancellable_waits(self.cancel_check):
                for stream in same:
                    try:
                        if write_stream(
                            self.db,
                            stream.id,
                            fields,
                            deadline=time.monotonic() + BUSY_TIMEOUT_S,
                            expected=stream,
                            source=source,
                            cancel_check=self.cancel_check,
                            replace_silent=has_silent_loudness(stream.extra_data),
                            # What the row held when the redo was decided, which was the app's own
                            # (``_redo_older_stream``).
                            replace_own=measured.fingerprint(decode_extra_data(stream.extra_data)[0])
                            if stream.id in self.redo
                            else None,
                        ):
                            self.written += 1
                            written.append(stream)
                    except WrittenUnconfirmed:
                        # Committed in Plex, so it is the app's to record; the caller reports the problem.
                        written.append(stream)
                        unredone.discard(stream.id)
                        raise
                    unredone.discard(stream.id)
        finally:
            # The copies share a record. While one still holds the old values, the record has to keep naming them, or
            # no later redo would know that copy is the app's.
            if not unredone and not isinstance(self.db, RemoteLoudnessDb):
                self._record(written, fields)

    def _record(self, streams: list[AudioStream], fields: dict[str, str]) -> None:
        fingerprint = measured.fingerprint(fields)
        for stream in streams:
            if measured.record(
                self.cfg.id,
                stream.part_hash,
                stream.index,
                stream.codec,
                fingerprint=fingerprint,
            ):
                self.ctx.note_measured(self.cfg, stream, fingerprint)

    def _mark_items(self, source: SourceFingerprint, snapshots: dict[int, tuple]) -> None:
        # Plex analyses an item again unless it's marked; marked once all its streams (all versions) are measured or
        # recorded as ones this ffmpeg can't measure.
        for item_id in sorted({s.metadata_item_id for s in self.streams if not s.item_marked}):
            try:
                with cancellable_waits(self.cancel_check):
                    self.marked += mark_item(
                        self.db,
                        item_id,
                        deadline=time.monotonic() + BUSY_TIMEOUT_S,
                        expected=snapshots[item_id],
                        source=source,
                        cancel_check=self.cancel_check,
                        skipped=self.ctx.undecodable_keys(),
                    )
            except (DatabaseBusyError, SourceChangedError) as exc:
                self.waiting.append(f"marking item {item_id}: {exc}")
            except PublishError as exc:
                target = self.waiting if exc.state is Capability.UNREACHABLE else self.errors
                target.append(f"marking item {item_id}: {exc}")

    def _read_back(self, source: SourceFingerprint) -> None:
        try:
            current, _ = read_streams(
                self.db,
                apply_inverse_path_mappings(self.path, self.cfg.path_mappings or []),
                deadline=time.monotonic() + BUSY_TIMEOUT_S,
            )
            if {s.identity() for s in current} != {s.identity() for s in self.streams}:
                raise SourceChangedError("Plex's audio sources changed before playback verification")
            skipped = self.ctx.undecodable_keys()
            cast("GuardedLoudnessDb | RemoteLoudnessDb", self.db).verify_streams(
                [s for s in current if not undecodable.is_skipped(s, skipped)]
            )
            source.verify()
        except (DatabaseBusyError, SourceChangedError) as exc:
            self.waiting.append(str(exc))
        except PublishError as exc:
            target = self.waiting if exc.state is Capability.UNREACHABLE else self.errors
            target.append(str(exc))

    def _row(self) -> dict:
        if self.errors:
            message = "; ".join([*self.errors, *self.waiting])
            return server_row(self.cfg, FAILED, message, retryable=bool(self.waiting))
        if self.waiting:
            return server_row(self.cfg, WAITING, "; ".join(self.waiting))
        if self.written:
            done = [f"{self.written} stream(s)"] + (["item marked analysed"] if self.marked else []) + self.skipped
            return server_row(self.cfg, WRITTEN, ", ".join(done))
        if self.marked:
            first = "Item marked analysed" if self.skipped else "Existing loudness reused; item marked analysed"
            return server_row(self.cfg, UP_TO_DATE, ", ".join([first, *self.skipped]))
        return server_row(self.cfg, UP_TO_DATE, ", ".join(self.skipped))


def process_item(
    item: ProcessableItem,
    *,
    ctx: LoudnessContext,
    cancel_check: Callable[[], bool] | None = None,
    pause_check: Callable[[], bool] | None = None,
    phase_callback: Callable[[str], None] | None = None,
    progress_callback: Callable[[float, float, float, str | None, float | None], None] | None = None,
    **_ignored,
) -> ItemOutcome:
    """Analyse missing audio in groups of at most three, then write each result through Plex's guarded path.

    Each group reads the file once; a file with more than three missing streams needs multiple input passes.
    A GPU worker never takes this kind (``CPU_ONLY_KINDS``).
    """
    if cancel_check and cancel_check():
        return ItemOutcome(FAILED, "Loudness analysis cancelled")
    path = item.canonical_path
    rows = []
    unmeasurable = False
    progress = None if progress_callback is None else FileProgress(progress_callback, step_fills=1.0)
    servers = owners(path, ctx.registry, ctx.server_id)
    for n, cfg in enumerate(servers, 1):
        source = read_source(path)
        row, streams, needed = _lookup(ctx, cfg, path, source)
        if row is None:
            if progress is not None:
                progress.next_source(later=len(servers) - n)
            run = _ServerRun(
                ctx,
                cfg,
                path,
                streams,
                needed,
                cancel_check=cancel_check,
                pause_check=pause_check,
                phase_callback=phase_callback,
                progress_callback=progress,
            )
            row, cant_measure = run.run(source)
            unmeasurable = unmeasurable or cant_measure
        rows.append(row)
    if progress is not None:
        progress.finish()
    if not rows:
        return ItemOutcome(NO_OWNERS, "No Plex server has loudness on for its library")
    outcome = settle(rows, LOUDNESS_KIND)
    if outcome.failed and unmeasurable:
        record_failure((Feature.LOUDNESS,), path, outcome.message)
    elif outcome.outcome_key in (WRITTEN, UP_TO_DATE):
        clear_failure((Feature.LOUDNESS,), path)
    return outcome


def kind_handlers(
    ctx: LoudnessContext,
    *,
    active_files_callback: Callable[[str, bool], None] | None = None,
    completion_ledger: CompletionLedger | None = None,
) -> KindHandlers:
    """The loudness kind's handlers for one job."""
    return audio_handlers(
        ctx,
        LOUDNESS_KIND,
        check=lambda item, **kwargs: check_item(item, **kwargs),
        process=lambda item, **kwargs: process_item(item, **kwargs),
        outcome_keys=OUTCOME_KEYS,
        check_label="Checking Plex loudness…",
        check_worker_label="Loudness",
        active_files_callback=active_files_callback,
        completion_ledger=completion_ledger,
    )


def run_loudness_job(job_id: str) -> None:
    """Run or resume one loudness job."""
    run_kind_job(job_id, LOUDNESS_KIND)


def start_loudness_job_async(job_id: str, config_overrides: dict | None = None) -> None:
    """Start the loudness job on a daemon thread."""
    start_kind_job_async(job_id, LOUDNESS_KIND, config_overrides)


def create_loudness_job(**kwargs: Any):
    """Create and start a loudness job (``create_kind_job`` explains the arguments)."""
    return create_kind_job(LOUDNESS_KIND, **kwargs)


# Late-bound, so a replaced module name (a test's) applies to a running kind.
LOUDNESS_KIND = AudioJobKind(
    kind=JOB_KIND_LOUDNESS,
    label=LABEL,
    noun="loudness",
    written=WRITTEN,
    up_to_date=UP_TO_DATE,
    waiting=WAITING,
    not_in_library=NOT_IN_LIBRARY,
    skipped=SKIPPED,
    left_to_job=LEFT_TO_JOB,
    enabled=lambda server: server.type is ServerType.PLEX and load_server_loudness(server).enabled,
    enabled_anywhere=lambda configs: loudness_enabled_anywhere(configs),
    matches=lambda path, configs: loudness_matches(path, configs),
    libraries=lambda server: loudness_libraries(server),
    pick_ffmpeg=lambda configured: analyze.resolve_ffmpeg(configured),
    make_context=lambda **kwargs: LoudnessContext(**kwargs),
    check_item=lambda *args, **kwargs: check_item(*args, **kwargs),
    handlers=lambda *args, **kwargs: kind_handlers(*args, **kwargs),
    create=lambda *args, **kwargs: create_loudness_job(*args, **kwargs),
    start=lambda *args, **kwargs: start_loudness_job_async(*args, **kwargs),
    run=lambda job_id: run_loudness_job(job_id),
)
