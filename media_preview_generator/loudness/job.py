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
from ..audio_jobs.runner import (
    audio_handlers,
    create_kind_job,
    run_kind_job,
    start_kind_job_async,
)
from ..job_kinds import JOB_KIND_LOUDNESS, ItemOutcome, KindHandlers
from ..jobs.worker import JOB_LOG_SKIP
from ..library_health.failures import clear_failure, record_failure
from ..library_health.models import Feature
from ..markers.external_ids import is_extra
from ..markers.job_log import display_name, write_line
from ..markers.ownership import owning_servers
from ..markers.publishers.base import Capability, DatabaseBusyError, PublishError, cancellable_waits
from ..markers.publishers.plex_db import BUSY_TIMEOUT_S, LocalPlexDb
from ..markers.publishers.plex_remote import saved_server_node_id
from ..nodes import remote_ops
from ..nodes.executor import current_placement
from ..output.plex_hash import calculate_plex_hash
from ..processing.types import ProcessableItem
from ..results_versions import registry as results_registry
from ..servers.base import ServerConfig, ServerType
from ..servers.ownership import apply_inverse_path_mappings
from ..web.settings_manager import get_settings_manager
from . import analyze, measured, silent, undecodable
from .guard import GuardedLoudnessDb, RemoteLoudnessDb, create_loudness_db
from .plex_db import (
    PLEX_TYPE_EXTRA,
    AudioStream,
    NotAnalysedError,
    SourceChangedError,
    SourceFingerprint,
    decode_extra_data,
    has_silent_loudness,
    mark_item,
    needs_analysis,
    read_item_snapshot,
    read_streams,
    write_stream,
)
from .resume import CompletionLedger
from .settings import library_chosen, load_server_loudness, loudness_libraries

LABEL = "Plex loudness"
WRITTEN = "loudness_written"
UP_TO_DATE = "loudness_up_to_date"
NO_OWNERS = "loudness_no_owners"
NOT_IN_LIBRARY = "loudness_not_in_library"
# Plex's database couldn't be written just then (Plex restarting, its lock busy): tried again later, like NOT_IN_LIBRARY.
WAITING = "loudness_waiting"
# A trailer or other extra, as Plex lists it (``plex_db.PLEX_TYPE_EXTRA``), or by its path (``external_ids.is_extra``)
# when Plex doesn't list the file: Plex reads no loudness for one, as markers check none.
SKIPPED = "loudness_skipped"
EXTRAS_NOT_ANALYSED = "Extras aren't analysed for loudness"
OUTCOME_KEYS = (
    WRITTEN,
    UP_TO_DATE,
    NO_OWNERS,
    NOT_IN_LIBRARY,
    WAITING,
    SKIPPED,
    FILE_NOT_FOUND,
    SOURCE_GONE,
    FAILED,
)
# A batch uses one decoder and loudnorm filter per track concurrently; keep its peak CPU and memory bounded.
MAX_AUDIO_BATCH = 3
DEFAULT_NICE_LEVEL = 10
MAX_NICE_LEVEL = 19


@dataclass
class LoudnessContext(PlexAudioContext):
    """What every item of one loudness job shares."""

    # What this ffmpeg can't decode, read from loudness.db on first use and kept current as this job records more.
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
        """The ``(part hash, stream index, codec)`` keys this job's ffmpeg can't decode, read once per job."""
        with self._undecodable_lock:
            return self._load_undecodable()

    def note_undecodable(self, streams: list[AudioStream]) -> None:
        """Add streams this job just recorded as undecodable."""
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
            if measured.record(cfg.id, *key, results_registry.LOUDNESS_VERSION, fingerprint=measured.NEVER_MATCHES):
                self.note_measured(cfg, stream, measured.NEVER_MATCHES)
            return
        measured.forget(cfg.id, [key])
        with self._measured_lock:
            if self._measured is not None:
                self._measured = {k: v for k, v in self._measured.items() if k != (cfg.id, *key)}

    def _create_db(self, cfg: ServerConfig) -> LocalPlexDb | RemoteLoudnessDb:
        # Kept for the job: the saved server's node is read per request, so a re-pointed server stops it.
        return create_loudness_db(cfg, self.registry.get(cfg.id), live_node_id=partial(saved_server_node_id, cfg.id))


def loudness_nice_level() -> int:
    """The saved ``loudness_nice_level``, read per analysis so a change applies to the next file.

    Returns:
        The level clamped to 0..19; 10 when it is missing or isn't a number (settings.json can be hand-edited).
    """
    try:
        level = int(get_settings_manager().get("loudness_nice_level", DEFAULT_NICE_LEVEL))
    except (TypeError, ValueError, OverflowError):
        return DEFAULT_NICE_LEVEL
    return max(0, min(MAX_NICE_LEVEL, level))


def owners(canonical_path: str, registry, server_id: str | None = None) -> list[ServerConfig]:
    """The enabled Plex servers with loudness on for a library holding the file (exclude rules applied), only
    ``server_id`` when given."""
    found = []
    for cfg, _server, matches in owning_servers(canonical_path, registry):
        if not cfg.enabled or cfg.type is not ServerType.PLEX or server_id not in (None, cfg.id):
            continue
        settings = load_server_loudness(cfg)
        if not settings.enabled:
            continue
        kinds = {lib.id: lib.kind for lib in cfg.libraries}
        if any(library_chosen(settings, library_id=m.library_id, kind=kinds.get(m.library_id)) for m in matches):
            found.append(cfg)
    return found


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
            if any(not s.part_hash or s.part_size is None for s in streams):
                raise SourceChangedError("Plex has not fully indexed the audio source; retry after its scan")
            current_hash = None if trust_server_hash else calculate_plex_hash(path, fingerprint=source[1:])
            source.verify()
            if any(
                (current_hash is not None and s.part_hash != current_hash) or s.part_size != source.size
                for s in streams
            ):
                raise SourceChangedError("Plex's indexed source differs from the file; retry after its scan")
        skipped = ctx.undecodable_keys()
        needed = [
            s
            for s in streams
            if not undecodable.is_skipped(s, skipped)
            and (needs_analysis(s) or _remeasure_silent(ctx, db, s) or _redo_older_stream(ctx, cfg, db, s))
        ]
        if (
            streams
            and not needed
            and all(s.item_marked for s in streams)
            and isinstance(db, GuardedLoudnessDb | RemoteLoudnessDb)
        ):
            # verify_streams requires complete loudness on every stream it is given, which undecodable ones never have.
            db.verify_streams([s for s in streams if not undecodable.is_skipped(s, skipped)])
            cast(SourceFingerprint, source).verify()
    except (DatabaseBusyError, SourceChangedError, OSError) as exc:
        return server_row(cfg, WAITING, str(exc)), [], []
    except NotAnalysedError as exc:
        if exc.plex_type == PLEX_TYPE_EXTRA:
            return server_row(cfg, SKIPPED, EXTRAS_NOT_ANALYSED), [], []
        return server_row(cfg, FAILED, f"Couldn't read the file's audio streams in Plex: {exc}"), [], []
    except PublishError as exc:
        status = WAITING if exc.state is Capability.UNREACHABLE else FAILED
        return server_row(cfg, status, f"Couldn't read the file's audio streams in Plex: {exc}"), [], []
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


def _redo_older_stream(
    ctx: LoudnessContext, cfg: ServerConfig, db: LocalPlexDb | RemoteLoudnessDb, stream: AudioStream
) -> bool:
    """Whether a ``redo_older`` job measures a stream again: this app measured it with an earlier results version
    (by the server's own record, else the legacy one) and Plex's row still holds what the app wrote. A row Plex
    measured again since is Plex's: this server's record is settled (``forget_measured``) and a legacy record is left
    for the other servers. A stream with no record (Plex's own, or this app's before versions were recorded) is never
    redone, and neither is one on a Plex database node, which can't replace stored loudness."""
    if not ctx.redo_older or isinstance(db, RemoteLoudnessDb) or not stream.part_hash:
        return False
    recorded = measured.lookup(ctx.measured_records(), cfg.id, stream.part_hash, stream.index, stream.codec)
    if recorded is None:
        return False
    version, written, _is_legacy = recorded
    if written == measured.NEVER_MATCHES:
        return False  # a refusal's sentinel: no values of the app's to compare
    if written is None or written != measured.fingerprint(decode_extra_data(stream.extra_data)[0]):
        ctx.forget_measured(cfg, stream)
        return False
    return version < results_registry.LOUDNESS_VERSION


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
        write_line(f"{display_name(path)}: extras aren't analyzed for loudness")
    return outcome


def _stream_progress_reporter(
    progress_callback: Callable[[float, float, float, str | None, float | None], None] | None,
    *,
    n: int,
    streams: int,
    durations_s: list[float],
) -> Callable[[float, float | None], None] | None:
    """The ``analyze.run`` progress hook for stream ``n`` (1-based) of ``streams``, in the worker callback's terms.

    The percent spans the whole file: finished streams plus this one's fraction, each stream counting equally. The ETA
    is this stream's remainder plus the later streams' full lengths, at the current speed.
    """
    if progress_callback is None:
        return None
    total_s = durations_s[n - 1]
    later_s = sum(durations_s[n:])

    def report(processed_s: float, speed_x: float | None) -> None:
        fraction = min(1.0, processed_s / total_s) if total_s > 0 else 0.0
        percent = max(0.0, min(100.0, (n - 1 + fraction) / streams * 100))
        remaining = (max(0.0, total_s - processed_s) + later_s) / speed_x if speed_x and total_s > 0 else None
        progress_callback(percent, processed_s, total_s, f"{speed_x:.1f}x" if speed_x else None, remaining)

    return report


def _batch_progress_reporter(
    progress_callback: Callable[[float, float, float, str | None, float | None], None] | None,
    *,
    first: int,
    count: int,
    streams: int,
    duration_s: float,
    later_s: float,
) -> Callable[[float, float | None], None] | None:
    """Report parallel audio tracks as one file-time span covering ``count`` stream slots."""
    if progress_callback is None:
        return None

    def report(processed_s: float, speed_x: float | None) -> None:
        fraction = min(1.0, processed_s / duration_s) if duration_s > 0 else 0.0
        percent = max(0.0, min(100.0, (first - 1 + count * fraction) / streams * 100))
        remaining = (max(0.0, duration_s - processed_s) + later_s) / speed_x if speed_x and duration_s > 0 else None
        progress_callback(percent, processed_s, duration_s, f"{speed_x:.1f}x" if speed_x else None, remaining)

    return report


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
    A GPU worker runs this audio work on the CPU too.
    """
    if cancel_check and cancel_check():
        return ItemOutcome(FAILED, "Loudness analysis cancelled")
    path = item.canonical_path
    rows = []
    unmeasurable = False
    for cfg in owners(path, ctx.registry, ctx.server_id):
        row, streams, needed = _lookup(ctx, cfg, path)
        if row is not None:
            rows.append(row)
            continue
        # Plex can list one file under several parts (duplicate items): the same stream of the same file is analysed
        # once and written to each.
        todo: dict[int, list[AudioStream]] = {}
        for stream in needed:
            todo.setdefault(stream.index, []).append(stream)
        written, errors = 0, []
        measure_failed = False
        skipped: list[str] = []
        waiting = []
        db, _ = ctx.db(cfg)
        try:
            source = SourceFingerprint.read(path)
            snapshots = {
                item_id: read_item_snapshot(db, item_id, deadline=time.monotonic() + BUSY_TIMEOUT_S)
                for item_id in {s.metadata_item_id for s in streams}
            }
            if any(s.part_size is not None and s.part_size != source.size for s in streams):
                raise SourceChangedError("Plex's indexed file size differs from the source; retry after Plex scans it")
            if any(s.part_hash != calculate_plex_hash(path) for s in streams):
                raise SourceChangedError("Plex's indexed source differs from the file; retry after Plex scans it")
            source.verify()
        except (DatabaseBusyError, SourceChangedError, OSError) as exc:
            rows.append(server_row(cfg, WAITING, str(exc)))
            continue
        except PublishError as exc:
            rows.append(server_row(cfg, WAITING if exc.state is Capability.UNREACHABLE else FAILED, str(exc)))
            continue
        ordered = sorted(todo.items())
        for index, same in ordered:
            if has_silent_loudness(same[0].extra_data):
                write_line(
                    f"{display_name(path)}: audio track {index} ({same[0].codec}) was stored as silent; "
                    "measuring it again over the whole track"
                )
        durations_s = [(same[0].duration_ms or 0) / 1000 for _index, same in ordered]
        stop_analysis = False
        for start in range(0, len(ordered), MAX_AUDIO_BATCH):
            group = ordered[start : start + MAX_AUDIO_BATCH]
            batch_fields: dict[int, dict[str, str] | analyze.LoudnessError] = {}
            if len(group) > 1:
                if cancel_check and cancel_check():
                    errors.append(f"cancelled before stream {group[0][0]}")
                    break
                if phase_callback:
                    phase_callback(f"Loudness {start + 1}-{start + len(group)}/{len(ordered)}")
                # A remote worker measures on its node; the writes below stay here.
                run_many = remote_ops.loudness_run_many if current_placement() else analyze.run_many
                try:
                    batch_fields = run_many(
                        ctx.ffmpeg,
                        path,
                        [(index, same[0].codec, same[0].duration_ms) for index, same in group],
                        cancel_check=cancel_check,
                        pause_check=ctx.freeze_check or pause_check,
                        nice_level=loudness_nice_level(),
                        on_progress=_batch_progress_reporter(
                            progress_callback,
                            first=start + 1,
                            count=len(group),
                            streams=len(ordered),
                            duration_s=max(durations_s[start : start + len(group)]),
                            later_s=sum(
                                max(durations_s[next_start : next_start + MAX_AUDIO_BATCH])
                                for next_start in range(start + len(group), len(ordered), MAX_AUDIO_BATCH)
                            ),
                        ),
                    )
                except (analyze.LoudnessCancelled, analyze.LoudnessTimeout) as exc:
                    errors.append(f"streams {[index for index, _same in group]}: {exc}")
                    break
                except analyze.LoudnessError as exc:
                    if cancel_check and cancel_check():
                        errors.append(f"cancelled before retrying streams {[index for index, _same in group]}")
                        break
                    try:
                        source.verify()
                    except (SourceChangedError, OSError) as changed:
                        waiting.append(str(changed))
                        break
                    logger.warning(
                        "Loudness batch failed for {}: {}; retrying its streams separately", os.path.basename(path), exc
                    )
            for offset, (index, same) in enumerate(group):
                n = start + offset + 1
                if cancel_check and cancel_check():
                    errors.append(f"cancelled before stream {index}")
                    stop_analysis = True
                    break
                if phase_callback and not batch_fields:
                    phase_callback(f"Loudness {n}/{len(todo)}")
                try:
                    fields = batch_fields.get(index)
                    if isinstance(fields, analyze.LoudnessError):
                        # A single-track run would hit the same deterministic failure.
                        errors.append(f"stream {index} ({same[0].codec}): {fields}")
                        measure_failed = measure_failed or _cant_measure(fields)
                        continue
                    if fields is None:
                        run_one = remote_ops.loudness_run if current_placement() else analyze.run
                        fields = run_one(
                            ctx.ffmpeg,
                            path,
                            index,
                            duration_ms=same[0].duration_ms,
                            codec=same[0].codec,
                            cancel_check=cancel_check,
                            pause_check=ctx.freeze_check or pause_check,
                            nice_level=loudness_nice_level(),
                            on_progress=_stream_progress_reporter(
                                progress_callback, n=n, streams=len(todo), durations_s=durations_s
                            ),
                        )
                    with cancellable_waits(cancel_check):
                        for stream in same:
                            did_write = write_stream(
                                db,
                                stream.id,
                                fields,
                                deadline=time.monotonic() + BUSY_TIMEOUT_S,
                                expected=stream,
                                source=source,
                                cancel_check=cancel_check,
                                replace_silent=has_silent_loudness(stream.extra_data),
                                replace_stored=_redo_older_stream(ctx, cfg, db, stream),
                            )
                            written += did_write
                            if did_write and not isinstance(db, RemoteLoudnessDb):
                                stored_fingerprint = measured.fingerprint(fields)
                                if measured.record(
                                    cfg.id,
                                    stream.part_hash,
                                    stream.index,
                                    stream.codec,
                                    results_registry.LOUDNESS_VERSION,
                                    fingerprint=stored_fingerprint,
                                ):
                                    ctx.note_measured(cfg, stream, stored_fingerprint)
                    if fields["ln:loudness"] == "-inf" and all(
                        silent.record(s.part_hash, s.index, s.codec) for s in same
                    ):
                        ctx.note_silent(same)
                    if progress_callback and (not batch_fields or offset == len(group) - 1):
                        try:
                            progress_callback(n / len(todo) * 100, durations_s[n - 1], durations_s[n - 1], None, 0.0)
                        except Exception as exc:  # a display error must not lose a finished measurement
                            logger.warning("Loudness progress callback failed: {}", exc)
                except (DatabaseBusyError, SourceChangedError) as exc:
                    waiting.append(f"stream {index} ({same[0].codec}): {exc}")
                    stop_analysis = True
                    break
                except analyze.LoudnessCantMeasure as exc:
                    remembered, text = _skip_undecodable(path, index, same, exc, ctx.ffmpeg)
                    if remembered:
                        ctx.note_undecodable(same)
                        for undecodable_stream in same:
                            ctx.forget_measured(cfg, undecodable_stream)
                    (skipped if remembered else errors).append(text)
                except (analyze.LoudnessError, PublishError) as exc:
                    if isinstance(exc, PublishError) and exc.state is Capability.UNREACHABLE:
                        waiting.append(f"stream {index} ({same[0].codec}): {exc}")
                        stop_analysis = True
                        break
                    errors.append(f"stream {index} ({same[0].codec}): {exc}")
                    measure_failed = measure_failed or _cant_measure(exc)
            if stop_analysis:
                break
        marked = 0
        if not errors and not waiting:
            # Plex analyses an item again unless it's marked; marked once all its streams (all versions) are measured or recorded undecodable.
            for item_id in sorted({s.metadata_item_id for s in streams if not s.item_marked}):
                try:
                    with cancellable_waits(cancel_check):
                        marked += mark_item(
                            db,
                            item_id,
                            deadline=time.monotonic() + BUSY_TIMEOUT_S,
                            expected=snapshots[item_id],
                            source=source,
                            cancel_check=cancel_check,
                            skipped=undecodable.skipped_keys(undecodable.ffmpeg_identity(ctx.ffmpeg)),
                        )
                except (DatabaseBusyError, SourceChangedError) as exc:
                    waiting.append(f"marking item {item_id}: {exc}")
                except PublishError as exc:
                    target = waiting if exc.state is Capability.UNREACHABLE else errors
                    target.append(f"marking item {item_id}: {exc}")
        if not errors and not waiting and isinstance(db, GuardedLoudnessDb | RemoteLoudnessDb):
            try:
                current, _ = read_streams(
                    db,
                    apply_inverse_path_mappings(path, cfg.path_mappings or []),
                    deadline=time.monotonic() + BUSY_TIMEOUT_S,
                )
                if {s.identity() for s in current} != {s.identity() for s in streams}:
                    raise SourceChangedError("Plex's audio sources changed before playback verification")
                skipped_keys = undecodable.skipped_keys(undecodable.ffmpeg_identity(ctx.ffmpeg))
                db.verify_streams([s for s in current if not undecodable.is_skipped(s, skipped_keys)])
                source.verify()
            except (DatabaseBusyError, SourceChangedError) as exc:
                waiting.append(str(exc))
            except PublishError as exc:
                target = waiting if exc.state is Capability.UNREACHABLE else errors
                target.append(str(exc))
        if errors:
            rows.append(server_row(cfg, FAILED, "; ".join([*errors, *waiting]), retryable=bool(waiting)))
            unmeasurable = unmeasurable or (measure_failed and not waiting)
        elif waiting:
            rows.append(server_row(cfg, WAITING, "; ".join(waiting)))
        elif written:
            done = [f"{written} stream(s)"] + (["item marked analyzed"] if marked else []) + skipped
            rows.append(server_row(cfg, WRITTEN, ", ".join(done)))
        elif marked:
            done = ["Item marked analyzed" if skipped else "Existing loudness reused; item marked analyzed", *skipped]
            rows.append(server_row(cfg, UP_TO_DATE, ", ".join(done)))
        else:
            rows.append(server_row(cfg, UP_TO_DATE, ", ".join(skipped)))
    if not rows:
        return ItemOutcome(NO_OWNERS, "No Plex server has loudness on for its library")
    outcome = settle(rows, LOUDNESS_KIND)
    if outcome.outcome_key == FAILED and unmeasurable:
        record_failure((Feature.LOUDNESS,), path, outcome.message)
    elif outcome.outcome_key in (WRITTEN, UP_TO_DATE):
        clear_failure((Feature.LOUDNESS,), path)
    return outcome


def _cant_measure(exc: Exception) -> bool:
    """Whether ffmpeg failed on the file itself, so the next run fails the same way (not a cancel or a timeout)."""
    return isinstance(exc, analyze.LoudnessError) and not isinstance(
        exc, analyze.LoudnessCancelled | analyze.LoudnessTimeout
    )


def kind_handlers(
    ctx: LoudnessContext,
    *,
    active_files_callback: Callable[[str, bool], None] | None = None,
    completion_ledger: CompletionLedger | None = None,
) -> KindHandlers:
    """The loudness kind's handlers for one job."""
    return audio_handlers(
        ctx,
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
    enabled=lambda server: server.type is ServerType.PLEX and load_server_loudness(server).enabled,
    libraries=lambda server: loudness_libraries(server),
    pick_ffmpeg=lambda configured: analyze.resolve_ffmpeg(configured),
    make_context=lambda **kwargs: LoudnessContext(**kwargs),
    check_item=lambda *args, **kwargs: check_item(*args, **kwargs),
    handlers=lambda *args, **kwargs: kind_handlers(*args, **kwargs),
    create=lambda *args, **kwargs: create_loudness_job(*args, **kwargs),
    start=lambda *args, **kwargs: start_loudness_job_async(*args, **kwargs),
    run=lambda job_id: run_loudness_job(job_id),
)
