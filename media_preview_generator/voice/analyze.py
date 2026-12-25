"""Run the voice activity helper on one audio track under the job's cancel and time limit."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
from collections.abc import Callable

from loguru import logger

from ..markers.freeze import Freeze
from ..markers.probe import NO_DECODER_HINTS, kill_and_collect, stuck_processes
from ..utils import dies_with_caller, niced

MIN_TIMEOUT_S = 600.0
MAX_TIMEOUT_S = 4 * 3600.0
_POLL_S = 0.5
KILL_WAIT_S = 5.0
REAPER = "voice-reaper"
# Killed helpers still stuck reading (a stalled mount) before no new one is started, as for ffprobe.
MAX_STUCK_HELPERS = 2
_ERROR_TAIL = 300
# What ffmpeg says when no decoder opens the chosen track. The filter graph binds the track before any audio decodes,
# so a track with no decoder (AV3A) fails there with the binding error as well as, on some builds, the no-decoder line.
_UNDECODABLE_HINTS = (*NO_DECODER_HINTS, "Error binding filtergraph inputs/outputs")


class VoiceError(Exception):
    """The audio couldn't be analysed."""


class VoiceNoDecoder(VoiceError):
    """ffmpeg has no decoder for the track; another track of the file may have one."""


class VoiceCancelled(VoiceError):
    """The job was cancelled."""


class VoiceTimeout(VoiceError):
    """The helper ran past its time limit, or wasn't started because earlier ones are still stuck."""


def timeout_for(duration_ms: int | None) -> float:
    """Three times the file's length, kept between ``MIN_TIMEOUT_S`` and ``MAX_TIMEOUT_S``."""
    return min(MAX_TIMEOUT_S, max(MIN_TIMEOUT_S, 3 * (duration_ms or 0) / 1000))


def _helper_command(ffmpeg: str, path: str, stream_index: int, n_seconds: int, start_s: float) -> list[str]:
    command = [
        sys.executable,
        "-m",
        "media_preview_generator.voice.helper",
        "--ffmpeg",
        ffmpeg,
        "--path",
        path,
        "--index",
        str(stream_index),
        "--seconds",
        str(n_seconds),
    ]
    return [*command, "--start", f"{start_s:.3f}"] if start_s > 0 else command


def _read_progress(stream, on_progress: Callable[[float], None] | None, tail: list[str]) -> None:
    """Pass ``progress <seconds>`` lines on and keep the last other lines, for the error message."""
    for raw in iter(stream.readline, b""):
        line = raw.decode("utf-8", errors="replace").strip()
        if line.startswith("progress "):
            try:
                seconds = float(line.split()[1])
            except (IndexError, ValueError):
                continue
            if on_progress:
                on_progress(seconds)
        elif line:
            tail.append(line)
            del tail[:-5]


def run(
    ffmpeg: str,
    path: str,
    stream_index: int,
    n_seconds: int,
    *,
    start_s: float = 0.0,
    cancel_check: Callable[[], bool] | None = None,
    pause_check: Callable[[], bool] | Freeze | None = None,
    on_progress: Callable[[float], None] | None = None,
    nice_level: int = 10,
    timeout_s: float = MIN_TIMEOUT_S,
) -> list[bool]:
    """The per-second speech map of one audio track.

    Args:
        ffmpeg: The app's main ffmpeg.
        path: The media file.
        stream_index: The track's absolute stream index in the file.
        n_seconds: How many seconds the result has (the file's duration in whole seconds).
        start_s: Where in the file the first of them is; only those seconds are read.
        cancel_check: Returns True when the job was cancelled.
        pause_check: Holds the helper where it is while paused; the paused time doesn't count toward ``timeout_s``.
        on_progress: Called with the seconds of audio read so far.
        nice_level: The ``nice`` increment the helper (and its ffmpeg) runs at (0 for none).
        timeout_s: Seconds allowed before the helper is killed.

    Returns:
        One flag per second.

    Raises:
        VoiceCancelled: The job was cancelled.
        VoiceTimeout: The helper exceeded ``timeout_s``, or ``MAX_STUCK_HELPERS`` earlier ones are still stuck.
        VoiceError: The helper couldn't start, ffmpeg failed, the model is unusable, or the output was unreadable.
    """
    name = os.path.basename(path)
    if cancel_check and cancel_check():
        raise VoiceCancelled(f"Voice activity analysis of {name} cancelled")
    command = _helper_command(ffmpeg, path, stream_index, n_seconds, start_s)
    return _run_helper(command, name, cancel_check, pause_check, on_progress, nice_level, timeout_s)


def _run_helper(
    command: list[str],
    name: str,
    cancel_check: Callable[[], bool] | None,
    pause_check: Callable[[], bool] | Freeze | None,
    on_progress: Callable[[float], None] | None,
    nice_level: int,
    timeout_s: float,
) -> list[bool]:
    freeze = Freeze.of(pause_check)
    # No new helper starts during a pause; a cancel that arrives meanwhile ends the file before it starts.
    freeze.hold(cancel_check=cancel_check, name=name)
    if cancel_check and cancel_check():
        raise VoiceCancelled(f"Voice activity analysis of {name} cancelled")
    stuck = stuck_processes(REAPER)
    if stuck >= MAX_STUCK_HELPERS:
        # A timeout, so it isn't recorded against the file, and a node relays it as the same error.
        raise VoiceTimeout(f"Not analyzing {name}: {stuck} earlier helpers are still stuck reading their files")
    run_args, preexec = dies_with_caller(niced(command, nice_level))
    # The result goes to a file, so only stderr needs a reader thread.
    out = tempfile.TemporaryFile()
    try:
        # Its own session, so one kill takes the helper's ffmpeg too.
        proc = subprocess.Popen(
            run_args, stdout=out, stderr=subprocess.PIPE, start_new_session=True, preexec_fn=preexec
        )
    except OSError as exc:
        out.close()
        raise VoiceError(f"Couldn't start the voice activity helper for {name}: {exc.strerror or exc}") from exc
    tail: list[str] = []
    assert proc.stderr is not None
    reader = threading.Thread(
        target=_read_progress, args=(proc.stderr, on_progress, tail), daemon=True, name="voice-stderr"
    )
    reader.start()
    deadline = freeze.clock() + timeout_s
    try:
        while True:
            try:
                proc.wait(timeout=_POLL_S)
                break
            except subprocess.TimeoutExpired:
                freeze.hold(proc, cancel_check=cancel_check, name=name)
                if cancel_check and cancel_check():
                    raise VoiceCancelled(f"Voice activity analysis of {name} cancelled") from None
                if freeze.clock() > deadline:
                    raise VoiceTimeout(f"Voice activity analysis of {name} timed out after {timeout_s:.0f} s") from None
    except BaseException:
        _kill_group(proc)
        kill_and_collect(proc, what=f"voice activity helper for {name}", reaper_name=REAPER, wait_s=KILL_WAIT_S)
        reader.join(1)
        out.close()
        raise
    if proc.returncode != 0:
        # A helper that died (the OOM killer, or a kill while paused) can leave its ffmpeg behind, maybe stopped.
        _kill_group(proc)
    reader.join(5)
    proc.stderr.close()
    try:
        if cancel_check and cancel_check():
            raise VoiceCancelled(f"Voice activity analysis of {name} cancelled")
        if proc.returncode != 0:
            detail = tail[-1] if tail else f"exit {proc.returncode}"
            if any(hint in "\n".join(tail) for hint in _UNDECODABLE_HINTS):
                raise VoiceNoDecoder(f"Voice activity analysis of {name} failed: {detail[-_ERROR_TAIL:]}")
            raise VoiceError(f"Voice activity analysis of {name} failed: {detail[-_ERROR_TAIL:]}")
        out.seek(0)
        try:
            return [c == "1" for c in json.loads(out.read().decode("utf-8"))["bits"]]
        except (ValueError, KeyError, TypeError) as exc:
            raise VoiceError(f"Voice activity analysis of {name} gave an unreadable result") from exc
    finally:
        out.close()


def _kill_group(proc: subprocess.Popen) -> None:
    """Kill the helper's whole session, so its ffmpeg dies with it."""
    try:
        os.killpg(proc.pid, 9)
    except (OSError, AttributeError) as exc:
        logger.debug("Couldn't kill the voice helper's process group: {}", exc)
