"""Run the voice activity helper on one audio track under the job's cancel and time limit."""

from __future__ import annotations

import json
import os
import subprocess
import sys
import tempfile
import threading
from collections.abc import Callable

from ..audio_jobs.file_fault import HELPER_EXIT_FILE_FAULT
from ..media.ffprobe import NO_DECODER_HINTS, StalledMountError
from ..subprocesses import supervise
from ..subprocesses.freeze import Freeze
from ..subprocesses.supervise import KILL_WAIT_S
from ..subprocesses.supervise import MAX_TIMEOUT_S as MAX_TIMEOUT_S
from ..subprocesses.supervise import MIN_TIMEOUT_S as MIN_TIMEOUT_S
from ..subprocesses.supervise import POLL_S as _POLL_S
from ..subprocesses.supervise import timeout_for as timeout_for

REAPER = "voice-reaper"
_ERROR_TAIL = 300
# What ffmpeg says when no decoder opens the chosen track. The filter graph binds the track before any audio decodes,
# so a track with no decoder (AV3A) fails there with the binding error as well as, on some builds, the no-decoder line.
_UNDECODABLE_HINTS = (*NO_DECODER_HINTS, "Error binding filtergraph inputs/outputs")


class VoiceError(Exception):
    """The audio couldn't be analysed."""


class VoiceUnanalysable(VoiceError):
    """ffmpeg failed on the file, or its audio stops far short of it: the next run fails the same way."""


class VoiceNoDecoder(VoiceUnanalysable):
    """ffmpeg has no decoder for the track; another track of the file may have one."""


class VoiceCancelled(VoiceError):
    """The job was cancelled."""


class VoiceTimeout(VoiceError):
    """The helper ran past its time limit, or wasn't started (``VoiceStalled``)."""


class VoiceStalled(VoiceTimeout, StalledMountError):
    """No helper was started: earlier ones are still stuck reading their files."""


_ANALYSIS = supervise.Analysis(
    label="Voice activity analysis",
    process="voice activity helper for",
    plural="helpers",
    start_failure="Couldn't start the voice activity helper for",
    reaper=REAPER,
    failed=VoiceError,
    cancelled=VoiceCancelled,
    timed_out=VoiceTimeout,
    stalled=VoiceStalled,
)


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
        VoiceTimeout: The helper exceeded ``timeout_s``.
        VoiceStalled: Earlier helpers are still stuck reading their files.
        VoiceUnanalysable: ffmpeg failed on the file, or its audio stops far short of it.
        VoiceError: The helper or ffmpeg couldn't run, the model is unusable, or the output was unreadable.
    """
    name = os.path.basename(path)
    command = _helper_command(ffmpeg, path, stream_index, n_seconds, start_s)
    tail: list[str] = []

    def readers(proc: subprocess.Popen) -> list[threading.Thread]:
        return [
            threading.Thread(
                target=_read_progress, args=(proc.stderr, on_progress, tail), daemon=True, name="voice-stderr"
            )
        ]

    # The result goes to a file, so only stderr needs a reader thread.
    with tempfile.TemporaryFile() as out:
        returncode, _ = supervise.run(
            command,
            analysis=_ANALYSIS,
            name=name,
            stdout=out,
            readers=readers,
            timeout_s=timeout_s,
            cancel_check=cancel_check,
            pause_check=pause_check,
            nice_level=nice_level,
            poll_s=_POLL_S,
            kill_wait_s=KILL_WAIT_S,
            # A helper that died (the OOM killer, or a kill while paused) can leave its ffmpeg behind, maybe stopped.
            kill_group_on_failure=True,
        )
        if returncode != 0:
            detail = tail[-1] if tail else f"exit {returncode}"
            if any(hint in "\n".join(tail) for hint in _UNDECODABLE_HINTS):
                raise VoiceNoDecoder(f"Voice activity analysis of {name} failed: {detail[-_ERROR_TAIL:]}")
            error = VoiceUnanalysable if returncode == HELPER_EXIT_FILE_FAULT else VoiceError
            raise error(f"Voice activity analysis of {name} failed: {detail[-_ERROR_TAIL:]}")
        out.seek(0)
        try:
            return [c == "1" for c in json.loads(out.read().decode("utf-8"))["bits"]]
        except (ValueError, KeyError, TypeError) as exc:
            raise VoiceError(f"Voice activity analysis of {name} gave an unreadable result") from exc
