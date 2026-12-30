"""Chromaprint fingerprints of an episode's opening, cached per file identity in markers.db.

CPU only (there is no GPU chromaprint). As many run at once as workers run them: the worker pool is the cap, as it is
for previews. Each runs at ffmpeg's own thread count on any worker: a GPU worker's ``ffmpeg_threads`` caps its GPU
work, and chromaprint is CPU work. Pause all, quiet hours and a schedule's stop time stop a running one where it is
(:mod:`..freeze`). Only jellyfin-ffmpeg carries the chromaprint muxer in the image; the arm64 image has none, so season
audio is then unavailable rather than failing every episode.
"""

from __future__ import annotations

import math
import os
import shutil
import subprocess
import threading
import time
from collections.abc import Callable, Sequence
from datetime import timedelta
from enum import Enum
from typing import TYPE_CHECKING, Any, cast

import numpy as np
from loguru import logger

from ...config import JELLYFIN_FFMPEG_PATH
from ...filesystem import gone_from_disk
from ...media.ffprobe import (
    NO_DECODER_HINTS,
    ProbeError,
    ProbeStalledError,
    ProbeTimeoutError,
    StalledMountError,
    audio_streams,
    ffprobe_path_for,
    refuse_if_stalled,
    stuck_processes,
)
from ...subprocesses.freeze import Freeze
from ...subprocesses.supervise import watch
from ...utils import setpriv_could_not_start
from ..locks import KeyedLocks
from ..missing import sweep_missing_files
from ..progress import StepFactory, StepProgress, read_progress
from ..store import MarkerStore
from ..store_audio import SEASON_PAIR_WINDOW
from ..store_rows import FileRecord, FingerprintCheck, StoredFingerprint

if TYPE_CHECKING:
    from ...servers.base import ServerConfig

# One name for the window, defined beside the season-pair queries that read it (the store can't import this module).
WINDOW = SEASON_PAIR_WINDOW
ALGORITHM = 1
# A retimed fingerprint's audio is resampled to this rate and then declared to run at this rate times the retime factor,
# so it plays that much faster or slower, pitch with it: the exact inverse of a PAL speed-up (``markers.speed``). A
# pitch-keeping stretch (atempo) matched none of one season's 85 cross-speed pairs; this matched all 85.
RETIME_BASE_RATE = 48_000
# Retime factors outside this range are no PAL speed-up (a bug, not a file): ffmpeg is never started with one.
MIN_RETIME, MAX_RETIME = 0.5, 2.0
# The part of a file's start that is fingerprinted: the shorter of the two. The matcher's measured result (91 of 118
# episodes right) is with this window; a longer title sequence than it covers is missed.
MAX_WINDOW_S = 900.0
# The part of the file where an intro counts without a second proof (``decide_model.LATEST_INTRO_START_PERCENT``).
WINDOW_FRACTION = 0.35
# Fingerprinted files one cache sweep looks for on disk (about 28 KiB of markers.db each once gone): a 100k-episode
# library is gone through every 50 sweeps, at a few seconds of file stats each on a network mount.
MAX_SWEEP_CHECKS = 2_000
# Sweeps run on their own thread, one at a time and at most one start an hour. One still running after 10 minutes is
# waiting on a file system: a hard-mounted network share that stalls blocks os.stat without an error.
SWEEP_MIN_GAP_S = 3600.0
SWEEP_STUCK_S = 600.0
# A sweep checks no further file once this long has passed; the next one goes on from there.
SWEEP_BUDGET_S = 60.0
# A file marked missing this long loses its fingerprints whatever its folder says: a deleted season takes its folder
# with it, which the folder rule can't tell from an unmounted disk, so those fingerprints stayed for good. A month, so
# a disk that comes back sooner doesn't fingerprint its files again.
MISSING_KEEP = timedelta(days=30)
# How long an ffmpeg that didn't list its muxers (timed out, couldn't start, exited with an error) stays unknown before
# it is asked again.
CHROMAPRINT_RETRY_S = 600.0
# How long a killed ffmpeg may take to let go of its output before it is left to a reaper thread.
KILL_WAIT_S = 5.0
# The time limit of one fingerprint (a hung network mount must not hold a worker), shared by its ffmpeg runs when the
# first one had no decoder for the audio it picked.
FINGERPRINT_TIMEOUT_S = 300.0
# The longest a caller waits for another run of the same file's fingerprint: the most a running one takes (one time
# limit, however many ffmpegs and ffprobes it ran, and one kill) and its store write. Only a run frozen by its job's
# schedule's stop time holds the file longer, until that schedule's next start; time the waiter itself is paused doesn't
# count.
LOCK_WAIT_S = FINGERPRINT_TIMEOUT_S + KILL_WAIT_S + 10.0
_POLL_S = 0.5
# ffmpeg's wording when a file has no audio stream to fingerprint: a stored empty answer, not a retryable failure.
_NO_AUDIO_HINTS = ("does not contain any stream", "matches no streams", "Output file is empty")
# The ffprobe that lists a file's audio streams reads only its headers.
PROBE_TIMEOUT_S = 60.0
_FILE_LOCKS = KeyedLocks()
_monotonic = time.monotonic
# Per ffmpeg binary: what its muxer list said, and when to ask again (None: never).
_chromaprint_answers: dict[str, tuple[ChromaprintState, float | None]] = {}
_MUXER_LOCKS = KeyedLocks()
_SWEEP_LOCK = threading.Lock()
_sweep_started_at: float | None = None
_stuck_warned_at: float | None = None
# Killed ffmpegs that still held their output are counted under this reaper name (``bounded_process.stuck_processes``).
# They no longer hold a worker, so without the count every freed worker would start another one on the same mount.
REAPER = "fingerprint-reaper"


class ChromaprintState(str, Enum):
    """What checking the ffmpeg binaries for the chromaprint muxer found."""

    AVAILABLE = "available"
    # Every ffmpeg found listed its muxers, none with chromaprint (or there is no ffmpeg): kept for the process.
    ABSENT = "absent"
    # An ffmpeg didn't list its muxers (timed out, couldn't start, exited with an error): asked again later.
    UNKNOWN = "unknown"


class FingerprintError(Exception):
    """ffmpeg couldn't fingerprint the file. No fingerprint is stored; season audio records the failure, so other
    episodes' season steps skip the file for a day while it is unchanged, and only its own run and a forced re-detect
    try it again sooner."""


class NoAudioDecoderError(FingerprintError):
    """ffmpeg has no decoder for the audio stream it read; another stream of the file may have one."""


class FingerprintStartError(FingerprintError):
    """No ffmpeg could be started for the file on this machine (out of memory, processes or open files; its binary being
    replaced). Not the file's fault: nothing is recorded against it, and nothing else should be."""


class FingerprintStalledError(FingerprintStartError, StalledMountError):
    """``MAX_STUCK_PROCESSES`` earlier fingerprint ffmpegs are still stuck reading their files (a stalled mount), so no
    new
    one is started."""


class FingerprintBusyError(Exception):
    """Another job's run of the file's fingerprint held it for longer than a running one takes (that job is frozen by
    its schedule's stop time). Nothing about the file: nothing is recorded against it, and it is asked again later."""


class FingerprintHeldError(Exception):
    """Another caller holds the file's fingerprint and this one asked not to wait."""


class FingerprintSkippedError(Exception):
    """The caller's ``skip`` said not to run ffmpeg on the file (season audio: it failed on it lately)."""


def window_s(duration_ms: int) -> float:
    """Seconds fingerprinted from the start: 35% of the file, at most 900 s."""
    return min(MAX_WINDOW_S, WINDOW_FRACTION * duration_ms / 1000.0)


def muxer_state(ffmpeg: str) -> ChromaprintState:
    """Whether an ffmpeg binary has the chromaprint muxer, as far as its muxer list tells.

    The answer of an ffmpeg that listed its muxers is kept for the process. One that didn't (timed out, couldn't start,
    exited with an error) is UNKNOWN for ``CHROMAPRINT_RETRY_S`` and is then asked again.
    """
    cached = _cached_muxer_state(ffmpeg)
    if cached is not None:
        return cached
    # Jobs starting together share one check per binary (up to 20 s each) instead of each running its own.
    with _MUXER_LOCKS.hold(ffmpeg):
        cached = _cached_muxer_state(ffmpeg)
        if cached is not None:
            return cached
        try:
            proc = subprocess.run([ffmpeg, "-hide_banner", "-muxers"], capture_output=True, text=True, timeout=20)
        except (OSError, subprocess.TimeoutExpired) as exc:
            logger.debug("Couldn't list the muxers of {}: {}", ffmpeg, exc)
            proc = None
        if proc is not None and proc.returncode != 0:
            logger.debug("Couldn't list the muxers of {}: it exited with code {}", ffmpeg, proc.returncode)
        if proc is None or proc.returncode != 0:
            _chromaprint_answers[ffmpeg] = (ChromaprintState.UNKNOWN, _monotonic() + CHROMAPRINT_RETRY_S)
            return ChromaprintState.UNKNOWN
        found = any(line.split()[1:2] == ["chromaprint"] for line in proc.stdout.splitlines())
        state = ChromaprintState.AVAILABLE if found else ChromaprintState.ABSENT
        _chromaprint_answers[ffmpeg] = (state, None)
        return state


def _cached_muxer_state(ffmpeg: str) -> ChromaprintState | None:
    cached = _chromaprint_answers.get(ffmpeg)
    if cached is not None and (cached[1] is None or _monotonic() < cached[1]):
        return cached[0]
    return None


def has_chromaprint(ffmpeg: str) -> bool:
    """Whether an ffmpeg binary is known to have the chromaprint muxer (:func:`muxer_state`)."""
    return muxer_state(ffmpeg) is ChromaprintState.AVAILABLE


def forget_chromaprint_answers() -> None:
    """Forget every ffmpeg's cached muxer answer (tests)."""
    _chromaprint_answers.clear()


def _ffmpeg_candidates(configured: str | None) -> list[str]:
    return [
        candidate
        for candidate in dict.fromkeys(c for c in (configured, JELLYFIN_FFMPEG_PATH, shutil.which("ffmpeg")) if c)
        if os.path.isfile(candidate) and os.access(candidate, os.X_OK)
    ]


def chromaprint_ffmpeg(configured: str | None) -> str | None:
    """The first ffmpeg with chromaprint: the configured one, jellyfin-ffmpeg, then ``ffmpeg`` on PATH."""
    for candidate in _ffmpeg_candidates(configured):
        if has_chromaprint(candidate):
            return candidate
    return None


def chromaprint_state(configured: str | None) -> ChromaprintState:
    """AVAILABLE when an ffmpeg :func:`chromaprint_ffmpeg` looks at has chromaprint, else UNKNOWN when one of them
    didn't list its muxers, else ABSENT."""
    unknown = False
    for candidate in _ffmpeg_candidates(configured):
        state = muxer_state(candidate)
        if state is ChromaprintState.AVAILABLE:
            return state
        unknown = unknown or state is ChromaprintState.UNKNOWN
    return ChromaprintState.UNKNOWN if unknown else ChromaprintState.ABSENT


def chromaprint_status(configured: str | None) -> tuple[str | None, str]:
    """The ffmpeg season audio uses and a sentence for Settings.

    Returns:
        ``(path, "")`` when found; ``(None, reason)`` otherwise.
    """
    found = chromaprint_ffmpeg(configured)
    if found:
        return found, ""
    if chromaprint_state(configured) is ChromaprintState.UNKNOWN:
        minutes = round(CHROMAPRINT_RETRY_S / 60)
        return None, (
            f"ffmpeg didn't answer the check for the chromaprint muxer; it is checked again in {minutes} minutes"
        )
    return None, "Needs an ffmpeg with the chromaprint muxer (jellyfin-ffmpeg in the amd64 image); none was found"


def fingerprint_window(retime: float | None, span_s: tuple[float, float] | None = None) -> str:
    """The ``fingerprints`` window a fingerprint is cached under: ``WINDOW`` for the file's own audio, one per retime
    factor for its audio retimed to another speed (a file has one own speed, so the factor names the group's), and one
    per stretch (``span_s``: start and length in seconds, whole ones) read on its own."""
    if span_s is not None:
        return f"{WINDOW}:{span_s[0]:.0f}-{span_s[0] + span_s[1]:.0f}"
    return WINDOW if retime is None else f"{WINDOW}@{retime:.6f}"


def fingerprint_command(
    ffmpeg: str,
    path: str,
    length_s: float,
    retime: float | None = None,
    progress_fd: int | None = None,
    audio_stream: int | None = None,
    span_s: tuple[float, float] | None = None,
) -> list[str]:
    """The command: raw algorithm-1 chromaprint of the first ``length_s`` seconds, stereo.

    Args:
        ffmpeg: An ffmpeg with chromaprint.
        path: Media file.
        length_s: Seconds of the file fingerprinted from its start.
        retime: The file's own seconds per second of its season group's speed (``speed.retime_factor``), None for its
            own speed. The audio then plays at the group's speed, so a point ``i`` of the fingerprint is ``i * POINT_S
            * retime`` seconds into the file.
        progress_fd: A descriptor ffmpeg writes its ``-progress`` blocks to (the caller passes it to the child); None
            for no progress, which leaves the command as it always was.
        audio_stream: The absolute index of the audio stream to fingerprint; None lets ffmpeg pick, as it always did.
        span_s: The stretch to fingerprint instead, as its start and length in seconds; None for the first ``length_s``.

    Returns:
        The command.

    Raises:
        FingerprintError: ``retime`` isn't a speed change between half and double (the two it is made for are 4.3 %).
    """
    if retime is not None and not (math.isfinite(retime) and MIN_RETIME < retime < MAX_RETIME):
        raise FingerprintError(f"Not fingerprinting {os.path.basename(path)} with retime {retime}")
    speed = (
        [] if retime is None else ["-af", f"aresample={RETIME_BASE_RATE},asetrate={round(RETIME_BASE_RATE * retime)}"]
    )
    report = [] if progress_fd is None else ["-progress", f"pipe:{progress_fd}"]
    stream = [] if audio_stream is None else ["-map", f"0:{audio_stream}"]
    start = "0"
    if span_s is not None:
        start, length_s = f"{span_s[0]:.3f}", span_s[1]
    return [
        ffmpeg, "-nostdin", "-v", "error", *report,
        "-ss", start, "-t", f"{length_s:.3f}", "-i", path, *stream,
        "-vn", "-sn", "-dn", "-ac", "2", *speed,
        "-f", "chromaprint", "-algorithm", str(ALGORITHM), "-fp_format", "raw", "-",
    ]  # fmt: skip


def compute_fingerprint(
    path: str,
    duration_ms: int,
    *,
    ffmpeg: str,
    cancel_check: Callable[[], bool] | None = None,
    timeout_s: float = FINGERPRINT_TIMEOUT_S,
    retime: float | None = None,
    pause_check: Callable[[], bool] | Freeze | None = None,
    progress: StepFactory | None = None,
    span_s: tuple[float, float] | None = None,
) -> np.ndarray:
    """Run ffmpeg and return the fingerprint points.

    Args:
        path: Media file (read only).
        duration_ms: File duration, for the window.
        ffmpeg: An ffmpeg with chromaprint.
        cancel_check: True once the job is cancelled; ffmpeg is killed.
        timeout_s: Hard limit (a hung network mount must not hold a worker) for the whole call, every ffmpeg and
            ffprobe it runs: it returns within it plus ``KILL_WAIT_S`` and one poll, not counting time paused.
        retime: Fingerprint the audio retimed to another speed (:func:`fingerprint_command`); None for its own.
        pause_check: True while everything is paused (:class:`..freeze.Freeze`): ffmpeg doesn't start, or its process
            group is stopped where it is until the resume, and the time limit moves out by the time paused. A cancel
            still ends it.
        progress: Makes the step's :class:`StepProgress` from the window's length and the pause-aware clock; it is told
            how much of the window is done, from ffmpeg's ``-progress`` output on a pipe of its own (stdout keeps the
            fingerprint and stderr the errors).
        span_s: The stretch to fingerprint (:func:`fingerprint_command`) instead of the window from the start.

    Returns:
        uint32 points (little-endian); empty for a file without an audio stream.

    Raises:
        FingerprintError: ffmpeg failed, timed out or the job was cancelled.
        FingerprintStartError: This machine couldn't start ffmpeg.
        FingerprintStalledError: A pause before the start outlasted a mount stall (``MAX_STUCK_PROCESSES`` ffmpegs
        stuck), or
            a retry on another audio stream found the mount stalled (ffmpegs or ffprobes stuck).
    """
    name = os.path.basename(path)
    freeze = Freeze.of(pause_check)
    deadline = freeze.clock() + timeout_s

    def run(audio_stream: int | None) -> np.ndarray:
        return _run_fingerprint(
            path,
            duration_ms,
            ffmpeg=ffmpeg,
            cancel_check=cancel_check,
            freeze=freeze,
            deadline=deadline,
            timeout_s=timeout_s,
            retime=retime,
            progress=progress,
            audio_stream=audio_stream,
            span_s=span_s,
        )

    def before_the_next_run() -> None:
        freeze.hold(cancel_check=cancel_check, name=name)
        if cancel_check and cancel_check():
            raise FingerprintError(f"Fingerprinting {name} cancelled")
        _raise_if_stalled(name)
        if freeze.clock() > deadline:
            raise FingerprintError(f"Fingerprinting {name} timed out after {timeout_s:.0f} s")

    try:
        return run(None)
    except NoAudioDecoderError as exc:
        picked_error = exc
    # The audio stream ffmpeg picks itself can be one it has no decoder for (AV3A ahead of an EAC3 in some web
    # releases). Every audio stream is tried in ffmpeg's own order until one decodes; the one that just failed, listed
    # first, fails again at once.
    before_the_next_run()
    try:
        streams = audio_streams(
            path, ffprobe=ffprobe_path_for(ffmpeg), timeout_s=min(PROBE_TIMEOUT_S, deadline - freeze.clock())
        )
    except ProbeStalledError as exc:
        raise FingerprintStalledError(f"Not fingerprinting {name}: {exc}") from exc
    except ProbeTimeoutError as exc:
        raise FingerprintError(f"Listing the audio streams of {name} timed out: {exc}") from exc
    except ProbeError as exc:
        logger.debug("Couldn't list the audio streams of {}: {}", name, exc)
        streams = []
    for stream in streams:
        before_the_next_run()
        try:
            points = run(stream.index)
        except NoAudioDecoderError:
            continue
        logger.info(
            "{}: ffmpeg can't decode the audio track it picks itself; fingerprinted track {} ({}) instead",
            name,
            stream.index,
            stream.codec or "unknown codec",
        )
        return points
    raise picked_error


def _run_fingerprint(
    path: str,
    duration_ms: int,
    *,
    ffmpeg: str,
    cancel_check: Callable[[], bool] | None,
    freeze: Freeze,
    deadline: float,
    timeout_s: float,
    retime: float | None,
    progress: StepFactory | None,
    audio_stream: int | None,
    span_s: tuple[float, float] | None,
) -> np.ndarray:
    """One ffmpeg run of :func:`compute_fingerprint` on ``audio_stream`` (None: ffmpeg's own pick), killed past the
    call's ``deadline`` on ``freeze``'s clock (``timeout_s`` from its start).

    Raises:
        NoAudioDecoderError: ffmpeg has no decoder for the audio stream it read.
        FingerprintError: ffmpeg failed otherwise, timed out or the job was cancelled.
        FingerprintStartError: This machine couldn't start ffmpeg or open its progress pipe.
        FingerprintStalledError: A pause before the start outlasted a mount stall.
    """
    name = os.path.basename(path)
    length_s = window_s(duration_ms) if span_s is None else span_s[1]
    command = fingerprint_command(ffmpeg, path, length_s, retime, audio_stream=audio_stream, span_s=span_s)
    if freeze.hold(cancel_check=cancel_check, name=name):
        # Held before the start: what was checked before the pause may no longer hold.
        if cancel_check and cancel_check():
            raise FingerprintError(f"Fingerprinting {name} cancelled")
        _raise_if_stalled(name)
    step = progress(length_s, freeze.clock) if progress is not None else None
    progress_pipe: tuple[int, int] | None = None
    reader: threading.Thread | None = None
    running = False
    output: list[bytes] = []

    def read_the_progress(_proc: subprocess.Popen) -> list[threading.Thread]:
        nonlocal reader, running
        running = True
        if progress_pipe is not None and step is not None:
            os.close(progress_pipe[1])  # ffmpeg holds the only write end, so the reader sees EOF when it exits
            reader = _start_progress_reader(progress_pipe[0], step, retime)
        return []  # communicate() reads stdout and stderr

    def wait(proc: subprocess.Popen, seconds: float) -> None:
        output[:] = proc.communicate(timeout=seconds)

    try:
        if step is not None:
            try:
                progress_pipe = os.pipe()
            except OSError as exc:
                raise FingerprintStartError(f"Couldn't start ffmpeg to fingerprint {name}: {exc}") from exc
            command = fingerprint_command(
                ffmpeg, path, length_s, retime, progress_fd=progress_pipe[1], audio_stream=audio_stream, span_s=span_s
            )
        proc = watch(
            command,
            stdout=subprocess.PIPE,
            readers=read_the_progress,
            wait=wait,
            start_error=lambda exc: FingerprintStartError(f"Couldn't start ffmpeg to fingerprint {name}: {exc}"),
            cancelled=lambda: FingerprintError(f"Fingerprinting {name} cancelled"),
            timed_out=lambda: FingerprintError(f"Fingerprinting {name} timed out after {timeout_s:.0f} s"),
            what=f"ffmpeg fingerprinting {name}",
            reaper_name=REAPER,
            name=name,
            freeze=freeze,
            deadline=deadline,
            cancel_check=cancel_check,
            poll_s=_POLL_S,
            kill_wait_s=KILL_WAIT_S,
            pass_fds=() if progress_pipe is None else (progress_pipe[1],),
        )
    finally:
        if not running:
            _close_fds(progress_pipe)
        if reader is not None:
            # Daemon and bounded: a process the kill never reached can hold the pipe open, which must not hold a worker.
            reader.join(timeout=_POLL_S)
    out, err = output
    if proc.returncode != 0:
        text = (err or b"").decode("utf-8", errors="replace")
        unstarted = setpriv_could_not_start(proc.returncode, text.splitlines())
        if unstarted is not None:
            raise FingerprintStartError(f"Couldn't start ffmpeg to fingerprint {name}: {unstarted}")
        if any(hint in text for hint in _NO_AUDIO_HINTS):
            return np.zeros(0, dtype="<u4")
        if any(hint in text for hint in NO_DECODER_HINTS):
            raise NoAudioDecoderError(f"ffmpeg exited {proc.returncode} fingerprinting {name}: {text.strip()[-200:]}")
        raise FingerprintError(f"ffmpeg exited {proc.returncode} fingerprinting {name}: {text.strip()[-200:]}")
    usable = len(out) - len(out) % 4
    return np.frombuffer(out[:usable], dtype="<u4").copy()


def _close_fds(pipe: tuple[int, int] | None) -> None:
    for fd in pipe or ():
        try:
            os.close(fd)
        except OSError:
            pass


def _start_progress_reader(read_fd: int, progress: StepProgress, retime: float | None) -> threading.Thread | None:
    """Read ffmpeg's ``-progress`` blocks from ``read_fd`` on a daemon thread, which closes it at EOF.

    Returns None, with ``read_fd`` closed, when no thread can start: the fingerprint carries on without progress.

    A retimed run's output is ``retime`` times shorter than the window it covers (:func:`fingerprint_command`), so its
    seconds are scaled back to the window's.
    """
    scale = 1.0 if retime is None else retime

    def on_progress(out_seconds: float, _speed: float | None) -> None:
        progress.update(out_seconds * scale)

    def read() -> None:
        with os.fdopen(read_fd, "rb") as stream:
            read_progress(stream, on_progress)

    reader = threading.Thread(target=read, daemon=True, name="fingerprint-progress")
    try:
        reader.start()
    except RuntimeError as exc:
        os.close(read_fd)
        logger.warning("Could not start the fingerprint progress reader; carrying on without progress: {}", exc)
        return None
    return reader


def stalled_ffmpegs() -> int:
    """How many killed fingerprint ffmpegs are still stuck holding their output."""
    return stuck_processes(REAPER)


def _raise_if_stalled(name: str) -> None:
    refuse_if_stalled(stalled_ffmpegs(), f"Not fingerprinting {name}", "fingerprint ffmpegs", FingerprintStalledError)


def points_of(stored: StoredFingerprint) -> np.ndarray:
    """The points of a cached fingerprint."""
    return np.frombuffer(stored.points, dtype="<u4").copy()


def cached_fingerprint(
    store: MarkerStore, rec: FileRecord, retime: float | None = None, span_s: tuple[float, float] | None = None
) -> StoredFingerprint | None:
    """A file's cached fingerprint, when it was made the way this build makes it (algorithm and window length).

    Args:
        store: The markers store.
        rec: The file's record.
        retime: The retime factor of the fingerprint wanted (:func:`fingerprint_command`), None for the file's own.
        span_s: The stretch wanted (:func:`fingerprint_window`), None for the window from the start.

    Returns:
        The fingerprint, or None (never made, or made another way: it is computed again).
    """
    if not rec.duration_ms:
        return None
    return store.get_fingerprint(
        rec.id, fingerprint_window(retime, span_s), algorithm=ALGORITHM, length_s=_length_s(rec.duration_ms, span_s)
    )


def _length_s(duration_ms: int, span_s: tuple[float, float] | None) -> float:
    return window_s(duration_ms) if span_s is None else span_s[1]


def cached_stretches(store: MarkerStore, rec: FileRecord) -> list[StoredFingerprint]:
    """Every stretch of a file fingerprinted on its own (:func:`fingerprint_window`)."""
    return store.fingerprint_stretches(rec.id, algorithm=ALGORITHM)


def has_cached_fingerprint(
    store: MarkerStore, rec: FileRecord, retime: float | None = None, span_s: tuple[float, float] | None = None
) -> bool:
    """Whether :func:`cached_fingerprint` finds one, without reading its points."""
    return bool(rec.duration_ms) and store.has_fingerprint(
        rec.id,
        fingerprint_window(retime, span_s),
        algorithm=ALGORITHM,
        length_s=_length_s(cast(int, rec.duration_ms), span_s),
    )


def ensure_fingerprint(
    store: MarkerStore,
    rec: FileRecord,
    *,
    ffmpeg: str,
    cancel_check: Callable[[], bool] | None = None,
    skip: Callable[[], bool] | None = None,
    on_failure: Callable[[], None] | None = None,
    retime: float | None = None,
    pause_check: Callable[[], bool] | Freeze | None = None,
    progress: StepFactory | None = None,
    span_s: tuple[float, float] | None = None,
    wait: bool = True,
) -> np.ndarray | None:
    """A file's fingerprint from the cache, computing and storing it when missing.

    Two callers asking for one file share one ffmpeg run: the second waits for the first, at most ``LOCK_WAIT_S`` (not
    counting time it is paused itself), and a cancel ends its wait. There is no app-wide limit: each worker that needs
    one runs it, so the worker counts cap how many run at once, as they cap previews' FFmpeg.

    Args:
        store: The markers store.
        rec: The file's record; its identity must match the file on disk (callers check).
        ffmpeg: An ffmpeg with chromaprint.
        cancel_check: True once the job is cancelled.
        skip: Asked once the file's lock is held and nothing is cached: True means don't run ffmpeg. Callers that
            waited on the lock while another caller's ffmpeg failed see that failure here.
        on_failure: Called when ffmpeg fails (not when the job was cancelled, nor when no ffmpeg could be started),
            before the lock is released, so a ``skip`` of a caller waiting on the lock sees what it records.
        retime: The file's audio retimed to its season group's speed (:func:`fingerprint_command`), cached apart from
            its own; None for its own.
        pause_check: True while everything is paused (:func:`compute_fingerprint`).
        progress: Makes the step's :class:`StepProgress` (:func:`compute_fingerprint`); asked only when ffmpeg is about
            to run, so a cached fingerprint shows nothing.
        span_s: A stretch of the file to fingerprint (start and length in seconds) instead of the window from its
            start, cached under a window of its own.
        wait: False raises :class:`FingerprintHeldError` at once when another caller holds the file, instead of waiting.

    Returns:
        The points, or None when the file's row changed identity while ffmpeg ran (nothing stored).

    Raises:
        FingerprintStartError: This machine couldn't start ffmpeg.
        FingerprintStalledError: ``MAX_STUCK_PROCESSES`` earlier ffmpegs are still stuck reading their files; none is
        started. FingerprintBusyError: Another job's run of the file held it past ``LOCK_WAIT_S``. FingerprintError: The
        file has no known duration, ffmpeg failed, or the job was cancelled. FingerprintSkippedError: ``skip`` said not
        to run ffmpeg. FingerprintHeldError: ``wait`` is False and another caller holds the file.
    """
    name = os.path.basename(rec.canonical_path)
    freeze = Freeze.of(pause_check)
    give_up_at = freeze.clock() + LOCK_WAIT_S

    def while_waiting() -> None:
        freeze.hold(cancel_check=cancel_check, name=name)
        if cancel_check and cancel_check():
            raise FingerprintError(f"Fingerprinting {name} cancelled")
        if freeze.clock() > give_up_at:
            raise FingerprintBusyError(
                f"Not fingerprinting {name}: another job has held it for longer than a fingerprint takes (paused by "
                "its schedule's stop time)"
            )

    lock = _FILE_LOCKS.hold(rec.id, while_waiting=while_waiting) if wait else _FILE_LOCKS.try_hold(rec.id, 0)
    with lock as taken:
        if taken is False:  # hold() yields None
            raise FingerprintHeldError(f"Not waiting to fingerprint {name}")
        if not rec.duration_ms:
            raise FingerprintError(f"No known duration for {name}")
        stored = cached_fingerprint(store, rec, retime, span_s)
        if stored is not None:
            return points_of(stored)
        if skip is not None and skip():
            raise FingerprintSkippedError(f"Not fingerprinting {name} again yet")
        _raise_if_stalled(name)
        from ...nodes import remote_ops
        from ...nodes.executor import current_placement

        # A remote worker fingerprints on its node; the lock, the cache and the store stay here.
        compute = remote_ops.compute_fingerprint if current_placement() else compute_fingerprint
        stretch: dict[str, Any] = {} if span_s is None else {"span_s": span_s}
        try:
            points = compute(
                rec.canonical_path,
                rec.duration_ms,
                ffmpeg=ffmpeg,
                cancel_check=cancel_check,
                pause_check=pause_check,
                retime=retime,
                progress=progress,
                **stretch,
            )
        except FingerprintStartError:
            raise
        except FingerprintError:
            if on_failure is not None and not (cancel_check and cancel_check()):
                on_failure()
            raise
        saved = store.set_fingerprint(
            rec.id,
            size=rec.size,
            mtime_ns=rec.mtime_ns,
            window=fingerprint_window(retime, span_s),
            start_s=0.0 if span_s is None else span_s[0],
            length_s=_length_s(rec.duration_ms, span_s),
            algorithm=ALGORITHM,
            points=points.tobytes(),
        )
        if not saved:
            logger.debug("{} changed while it was fingerprinted; not cached", os.path.basename(rec.canonical_path))
            return None
        return points


def _nothing_at(path: str) -> bool:
    """Whether nothing is at the path, not even a symlink; a read that fails any other way (a stale handle) says no. A
    file back on disk can still carry its missing mark: the missing-file sweep clears them a batch at a time."""
    try:
        os.lstat(path)
    except FileNotFoundError:
        return True
    except OSError:
        return False
    return False


def sweep_fingerprint_cache(
    store: MarkerStore, *, limit: int = MAX_SWEEP_CHECKS, budget_s: float = SWEEP_BUDGET_S
) -> int:
    """Drop cached fingerprints of files gone from disk (a quality upgrade renames a file; a show is deleted).

    Checks the next ``limit`` fingerprinted files, those checked longest ago first, until ``budget_s`` has passed (a
    slow network mount); the next sweep goes on from the first file left unchecked. A file whose folder is missing is
    kept, until it has been marked missing for ``MISSING_KEEP`` and nothing is at its path. Its ``files`` row stays
    either way: the missing-file sweep that runs before this one on the same thread (``missing.sweep_missing_files``)
    marks it missing once the file's disk roots show it gone.

    Args:
        store: The markers store.
        limit: Most files to check.
        budget_s: Time after which no further file is checked.

    Returns:
        How many files' fingerprints were dropped.
    """
    deadline = _monotonic() + budget_s
    folders: dict[str, bool] = {}
    gone: list[FingerprintCheck] = []
    checked_up_to = None
    for check in store.fingerprint_checks(limit, missing_for=MISSING_KEEP):
        if _monotonic() >= deadline:
            break
        # A stalled hard-mounted share blocks these stats, which is why start_fingerprint_sweep runs this on its own
        # thread.
        if gone_from_disk([check.canonical_path], folders) or (
            check.missing_long and _nothing_at(check.canonical_path)
        ):
            gone.append(check)
        checked_up_to = check.file_id
    if checked_up_to is None:
        return 0
    return store.finish_fingerprint_checks(checked_up_to, gone)


def start_fingerprint_sweep(store: MarkerStore, configs: Sequence[ServerConfig] | None = None) -> bool:
    """Start :func:`sweep_fingerprint_cache` on a background thread, after marking the files missing from disk
    (``missing.sweep_missing_files``) when the servers' configs are given; the caller never waits for it.

    Nothing starts while a sweep is running, or within ``SWEEP_MIN_GAP_S`` of the last start. A sweep still running
    after ``SWEEP_STUCK_S`` is logged as a warning when another is skipped for it, at most once per ``SWEEP_STUCK_S``.
    Never raises.

    Args:
        store: The markers store.
        configs: The servers' configs, for the disk roots the missing-file sweep checks first; None skips it.

    Returns:
        True when a sweep was started.
    """
    global _sweep_started_at, _stuck_warned_at
    now = _monotonic()
    if not _SWEEP_LOCK.acquire(blocking=False):
        started = _sweep_started_at
        stuck = started is not None and now - started > SWEEP_STUCK_S
        if stuck and (_stuck_warned_at is None or now - _stuck_warned_at >= SWEEP_STUCK_S):
            _stuck_warned_at = now
            logger.warning(
                "Skipped clearing old audio fingerprints: the fingerprint cleanup is still waiting on the file system "
                "(started {} min ago)",
                int((now - cast(float, started)) // 60),
            )
        return False
    if _sweep_started_at is not None and now - _sweep_started_at < SWEEP_MIN_GAP_S:
        _SWEEP_LOCK.release()
        return False
    _sweep_started_at = now
    try:
        threading.Thread(
            target=_sweep_in_background, args=(store, configs), name="fingerprint-sweep", daemon=True
        ).start()
    except Exception as exc:
        _SWEEP_LOCK.release()
        logger.warning("Couldn't start clearing old audio fingerprints: {}", exc)
        return False
    return True


def _sweep_in_background(store: MarkerStore, configs: Sequence[ServerConfig] | None) -> None:
    try:
        if configs is not None:
            try:
                sweep_missing_files(store, configs)  # logs how many it marked
            except Exception as exc:
                logger.warning("Couldn't check markers.db for files missing from disk: {}", exc)
        dropped = sweep_fingerprint_cache(store)
        if dropped:
            logger.info("Cleared the cached audio fingerprints of {} file(s) no longer on disk", dropped)
    except Exception as exc:
        logger.warning("Couldn't clear old audio fingerprints from markers.db: {}", exc)
    finally:
        _SWEEP_LOCK.release()
