"""The voice activity helper process: ffmpeg's audio in, one speech bit per second out.

    python -m media_preview_generator.voice.helper --ffmpeg F --path P --index N --seconds S [--start T]
    python -m media_preview_generator.voice.helper --check

A process of its own so ONNX Runtime never loads into the web app and a kill (cancel, timeout) takes ffmpeg with it.
It writes ``progress <audio seconds>`` lines to stderr and, last, one JSON line to stdout:
``{"bits": "0101...", "audio_s": 123.4}``. With ``--start`` only the ``--seconds`` from there are read. Exit 0 on
success, 2 when ffmpeg failed on the file or the audio is much shorter than the file's video and audio run, 3 when the
model can't be used, 4 when ffmpeg was killed or couldn't be run, which says nothing about the file.
"""

from __future__ import annotations

import argparse
import json
import subprocess
import sys
import tempfile

import numpy as np

from .. import utils
from . import detector, extract

EXIT_FFMPEG = 2
EXIT_MODEL = 3
EXIT_FFMPEG_NOT_RUN = 4
# What a shell or a wrapper such as nice or setpriv exits with when the program can't be executed or isn't found.
_NOT_RUNNABLE_CODES = (126, 127)
CHUNK_BYTES = 3 * 64 * 1024
PROGRESS_EVERY_S = 10.0
# The audio must cover this share of the length the file's video and audio run, less a few seconds of slack.
MIN_AUDIO_SHARE = 0.95
MIN_AUDIO_SLACK_S = 2.0
# A stalled mount must not hold the helper long: a probe that fails leaves Plex's listed length to decide.
PROBE_TIMEOUT_S = 30.0


def _stream(args: argparse.Namespace, windows: detector.WindowProbabilities) -> tuple[float, int | None]:
    """Run ffmpeg and feed its audio to ``windows``; returns the seconds of audio and ffmpeg's exit code.

    A trailing partial window, and a partial trailing sample, are dropped.
    """
    # ffmpeg's errors go to a file, so a long message can never fill a pipe nobody is reading while stdout is read.
    errors = tempfile.TemporaryFile()
    # Dies with this helper: one killed while a pause holds them both would leave ffmpeg stopped for good.
    proc = subprocess.Popen(
        utils.dies_with_parent(
            extract.command(
                args.ffmpeg,
                args.path,
                args.index,
                start_s=args.start,
                length_s=args.seconds if args.start else None,
            )
        ),
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=errors,
    )
    assert proc.stdout is not None
    samples = 0
    reported = 0.0
    leftover = b""
    try:
        while chunk := proc.stdout.read(CHUNK_BYTES):
            data = leftover + chunk
            whole = len(data) // extract.BYTES_PER_SAMPLE * extract.BYTES_PER_SAMPLE
            leftover = data[whole:]
            if whole:
                windows.feed(extract.s24le_to_float32(data[:whole]))
                samples += whole // extract.BYTES_PER_SAMPLE
            audio_s = samples / detector.SAMPLE_RATE
            if audio_s - reported >= PROGRESS_EVERY_S:
                reported = audio_s
                print(f"progress {audio_s:.1f}", file=sys.stderr, flush=True)
        code = proc.wait()
        errors.seek(0)
        error = errors.read().decode("utf-8", errors="replace").strip()
    finally:
        if proc.poll() is None:
            proc.kill()
            proc.wait()
        errors.close()
    if code != 0:
        print(f"ffmpeg exited {code}: {error[-300:]}", file=sys.stderr, flush=True)
        return samples / detector.SAMPLE_RATE, code
    return samples / detector.SAMPLE_RATE, None


def _expected_audio_s(args: argparse.Namespace) -> float:
    """Seconds the file's video and audio run: ``--seconds``, or less when ffprobe finds the file shorter.

    Plex lists the container's length, which a subtitle track or muxer slack can stretch far past the picture and sound
    (and a stacked item lists its parts' sum). Probing is only for audio already short of ``--seconds``.
    Known limit: a cut-short file with no full-length stamp (container header or stream DURATION tags, e.g. MPEG-TS)
    reports its short real end, so it is judged against that end.

    Args:
        args: The parsed helper arguments (``ffmpeg``, ``path``, ``seconds``, ``start``).

    Returns:
        What the probed length leaves after ``--start`` when that is below ``--seconds``; otherwise ``--seconds`` (also
        when ffprobe fails or finds no length).
    """
    from ..markers.probe import ProbeError, ffprobe_path_for, probe_media

    try:
        found = probe_media(args.path, ffprobe=ffprobe_path_for(args.ffmpeg), timeout_s=PROBE_TIMEOUT_S)
    except ProbeError:
        return float(args.seconds)
    if found.duration_ms is None or found.duration_ms <= 0:
        return float(args.seconds)
    return min(float(args.seconds), max(0.0, found.duration_ms / 1000 - args.start))


def check() -> int:
    """Load the model and run it on one second of silence; 0 when it finds no speech."""
    try:
        bits = detector.detect(np.zeros(detector.SAMPLE_RATE, dtype=np.float32), 1)
    except detector.ModelError as exc:
        print(str(exc), file=sys.stderr)
        return EXIT_MODEL
    if any(bits):
        print("the voice activity model found speech in silence", file=sys.stderr)
        return EXIT_MODEL
    print("voice activity model ok")
    return 0


def main(argv: list[str] | None = None) -> int:
    """Run the helper; returns the exit code."""
    parser = argparse.ArgumentParser()
    parser.add_argument("--check", action="store_true")
    parser.add_argument("--ffmpeg")
    parser.add_argument("--path")
    parser.add_argument("--index", type=int)
    parser.add_argument("--seconds", type=int)
    parser.add_argument("--start", type=float, default=0.0)
    args = parser.parse_args(argv)
    if args.check:
        return check()
    if args.ffmpeg is None or args.path is None or args.index is None or args.seconds is None:
        parser.error("--ffmpeg, --path, --index and --seconds are required")
    try:
        session = detector.load_session()
    except detector.ModelError as exc:
        print(str(exc), file=sys.stderr)
        return EXIT_MODEL
    windows = detector.WindowProbabilities(session)
    audio_s, failed = _stream(args, windows)
    if failed is not None:
        # A negative code is the signal that killed ffmpeg.
        return EXIT_FFMPEG_NOT_RUN if failed < 0 or failed in _NOT_RUNNABLE_CODES else EXIT_FFMPEG
    # ffmpeg can decode a truncated file to its end with exit 0: a map of mostly silence would be written as done.
    if audio_s < args.seconds * MIN_AUDIO_SHARE - MIN_AUDIO_SLACK_S:
        expected_s = _expected_audio_s(args)
        if audio_s < expected_s * MIN_AUDIO_SHARE - MIN_AUDIO_SLACK_S:
            print(
                f"the audio has only {audio_s:.1f} s of the {expected_s:.0f} s the file should run; "
                "the file may be truncated, so replace it if it stops early",
                file=sys.stderr,
                flush=True,
            )
            return EXIT_FFMPEG
    bits = detector.speech_seconds(detector.speech_segments(windows.probs().tolist()), args.seconds)
    print(json.dumps({"bits": "".join("1" if b else "0" for b in bits), "audio_s": audio_s}), flush=True)
    return 0


if __name__ == "__main__":
    sys.exit(main())
