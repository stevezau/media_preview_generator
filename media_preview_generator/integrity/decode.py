"""Decode a whole video and its audio without keeping any frame, and count what the decoders complain about.

A read of the bytes (``scan``) finds data that never arrived, which a decoder can pass over in silence; only decoding
finds data that is there but wrong. A GPU notices more damage than FFmpeg's own decoders, HEVC above all, but FFmpeg
doesn't pass on what it noticed: ``nvdec`` asks an NVIDIA driver after every frame, and a preloaded library
(``docker/vacheck``) writes down what an Intel driver reports. Apple's decoder refuses a damaged frame, and every frame
after it until the next keyframe, which FFmpeg does report. What none of them can decode goes to the CPU.

A driver also reports frames of an undamaged file that its own GPU decodes wrong, so a file that only the driver complains
about is decoded again on the CPU, and the driver's word counts only where the CPU finds damage too. Frames the CPU
decodes clean are decoded once more on the GPU, around where it reported them, and are a notice only if it reports them
again.
"""

from __future__ import annotations

import collections
import contextlib
import os
import re
import signal
import subprocess
import sys
import threading
from collections.abc import Callable

from loguru import logger

from ..markers.freeze import Freeze
from ..markers.probe import kill_and_collect
from ..utils import dies_with_caller, niced
from .nvdec import CODECS as GPU_CODECS
from .nvdec import video_codec

POLL_S = 0.5
# No decoded second for this long: the read hangs.
STALL_S = 600.0
KEPT_LINES = 8
VACHECK = "/usr/local/lib/mpg-vacheck.so"
CPU = "cpu"
# What the wrapper that starts FFmpeg ends with when it can't.
NOT_STARTED = (126, 127)
# FFmpeg ended by a signal it caught: the container is stopping.
INTERRUPTED = 255
# Fewer errors than this, all in this many first seconds, are a stream that starts before its first keyframe.
START_MAX = 20
START_S = 3.0
# The window a GPU decodes again around the frames it reported. An error's time is the last second FFmpeg reported, once
# a second of the clock, so a fast decode stamps it up to a minute late; NVIDIA's stream copy also runs ahead of the
# decoder. The start of the window is a seek, and a seek to a keyframe can leave a frame without its references.
AGAIN_BEFORE_S = 120.0
AGAIN_AFTER_S = 300.0
AGAIN_SEEK_S = 10.0
_SERIOUS = re.compile(r"\[(error|fatal|panic)\]")
# Odd timestamps on the muxer side, an MP4 that names a chapter track it doesn't have, a GPU that can't take the
# codec, after which FFmpeg decodes on the CPU, and FFmpeg's TrueHD decoder on the Atmos layer of a sound track: it
# says this on about half of all UHD Blu-ray TrueHD tracks, keeps the packet and goes on. Nothing is wrong with the
# picture or the sound.
_HARMLESS = re.compile(
    r"non.monoton|Application provided invalid|Timestamps are unset|No support for codec|Failed setup for format"
    r"|Referenced QT chapter track not found|hwaccel initiali[sz]ation|does not support (the )?(requested )?(profile|format)"
    r"|quant_step_size larger than huff_lsbs",
    re.IGNORECASE,
)
# A progress report that landed between the two halves of a log line.
_PROGRESS = re.compile(r"\] frame=\s*\d+$")
# A GPU driver's own report on a frame.
_DRIVER = re.compile(r"\[(nvdec|vacheck)\] \[error\]|\[error\] hardware accelerator failed to decode picture")
# The share, or a demuxer that calls the end of a cut file by the same name. A share that times out on macOS shows only
# as the Matroska demuxer's "Read error at pos.", and the decoders then complain about the data that never came.
_SHARE = r"Stale file handle|Connection timed out|Host is down|Operation timed out|Read error at pos\."
_IO = re.compile(_SHARE + r"|Input/output error|Error opening input: End of file", re.IGNORECASE)
# What only a share says; a cut file can end in the others too.
_SHARE_ONLY = re.compile(_SHARE, re.IGNORECASE)
# The one warning that means a wrong picture: the decoder hid the damage and went on without an error.
_CORRUPT = re.compile(r"corrupt decoded frame|corrupt input packet", re.IGNORECASE)


def is_damage(line: str) -> bool:
    """Whether a line of FFmpeg's log (``-v repeat+level+warning``) says the file's data is wrong."""
    if "[warning]" in line:
        return _CORRUPT.search(line) is not None
    if _PROGRESS.search(line):
        return False
    return _SERIOUS.search(line) is not None and _HARMLESS.search(line) is None


class DecodeError(Exception):
    """The file couldn't be decoded for a reason that says nothing about the file."""


class DecodeCancelled(DecodeError):
    """The job was cancelled."""


class DecodeStalled(DecodeError):
    """FFmpeg stopped advancing; ``seen`` is what it had reported until then."""

    def __init__(self, message: str, seen: dict) -> None:
        super().__init__(message)
        self.seen = seen


class _Watch:
    """What FFmpeg has said so far: how far it got, and the error lines with the second each came at."""

    def __init__(self, on_progress: Callable[[float], None] | None) -> None:
        self.seconds = 0.0
        # The last time reported; a broken timestamp can send ``seconds`` far ahead, where it stays.
        self.at = 0.0
        self.errors = 0
        self.driver_errors = 0
        self.io_errors = 0
        self.share_errors = 0
        self.first_error_s: float | None = None
        self.last_error_s: float | None = None
        self.lines: list[str] = []
        self.tail: collections.deque[str] = collections.deque(maxlen=KEPT_LINES)
        self._on_progress = on_progress

    def found(self) -> dict:
        """The evidence so far, as ``decode_file`` returns it."""
        return {
            "errors": self.errors,
            "driver_errors": self.driver_errors,
            "io_errors": self.io_errors,
            "share_errors": self.share_errors,
            "first_error_s": self.first_error_s,
            "last_error_s": self.last_error_s,
            "lines": list(self.lines),
            "last_line": self.tail[-1] if self.tail else "",
            "seconds": round(self.seconds, 1),
        }

    def read_progress(self, stream) -> None:
        for raw in iter(stream.readline, b""):
            self._progress(raw.decode("ascii", "replace").strip())

    def _progress(self, line: str) -> None:
        key, _, value = line.partition("=")
        if key == "out_time_us" and value.lstrip("-").isdigit():
            self.at = int(value) / 1e6
            self.seconds = max(self.seconds, self.at)
            if self._on_progress:
                self._on_progress(self.seconds)

    def read_errors(self, stream) -> None:
        for raw in iter(stream.readline, b""):
            line = raw.decode("utf-8", "replace").strip()
            if line.startswith("out_time_us="):  # the GPU helper's FFmpeg has no other way out
                self._progress(line)
                continue
            if not is_damage(line):
                continue
            self.errors += 1
            self.driver_errors += _DRIVER.search(line) is not None
            self.io_errors += _IO.search(line) is not None
            self.share_errors += _SHARE_ONLY.search(line) is not None
            self.last_error_s = self.seconds
            if self.first_error_s is None:
                self.first_error_s = self.seconds
            if len(self.lines) < KEPT_LINES:
                self.lines.append(line[:300])
            self.tail.append(line[:300])


def cpu_threads() -> int:
    """How many threads a decode on the CPU gets: a third of the cores, so a small server stays usable meanwhile.

    4K AV1 always decodes there: NVIDIA decodes damaged AV1 without a word, so a GPU would pass a broken file.
    """
    return min(8, max(2, (os.cpu_count() or 2) // 3))


def command(ffmpeg: str, path: str, hwaccel: tuple[str, ...] = ()) -> list[str]:
    """The FFmpeg command: the first real video track and every audio track, decoded and thrown away.

    Args:
        ffmpeg: The FFmpeg to run.
        path: The video.
        hwaccel: The FFmpeg options that decode on a GPU and leave the frames there; none decodes on the CPU.
    """
    return [
        *(
            ffmpeg,
            "-nostdin",
            "-hide_banner",
            "-v",
            "repeat+level+warning",
            "-progress",
            "pipe:1",
            "-stats_period",
            "1",
        ),
        *(hwaccel or ("-threads", str(cpu_threads()))),
        *("-err_detect:a", "crccheck"),
        *("-i", path),
        # Video and audio go to separate outputs: one muxer interleaving both holds video frames until the audio
        # catches up, about 3 GB of GPU surfaces or RAM per file on some files.
        *("-map", "0:V:0?", "-fps_mode", "passthrough", "-f", "null", "-"),
        *("-map", "0:a?", "-f", "null", "-"),
    ]


def gpu_command(ffmpeg: str, path: str, gpu: str | None, device: str | None) -> tuple[list[str], dict | None] | None:
    """The command and environment that check ``path`` on this GPU, or None when only the CPU can."""
    if gpu == "NVIDIA":
        index = (device or "").partition("cuda:")[2] or "0"
        return [sys.executable, "-I", os.path.join(os.path.dirname(__file__), "nvdec.py"), ffmpeg, path, index], None
    if gpu == "INTEL" and device and device.startswith("/dev/dri/") and os.path.exists(VACHECK):
        hwaccel = ("-hwaccel", "vaapi", "-hwaccel_device", device, "-hwaccel_output_format", "vaapi")
        return command(ffmpeg, path, hwaccel), {**os.environ, "LD_PRELOAD": VACHECK}
    if gpu == "APPLE":
        return command(ffmpeg, path, ("-hwaccel", "videotoolbox", "-hwaccel_output_format", "videotoolbox_vld")), None
    return None


def _seconds(value: float) -> str:
    return f"{value:.3f}".rstrip("0").rstrip(".")


def windowed(args: list[str], start: float, length: float) -> list[str]:
    """``args`` decoding only ``length`` seconds from ``start``.

    FFmpeg takes the window before its input; the NVIDIA helper takes it as its last two arguments.
    """
    window = [_seconds(start), _seconds(length)]
    if "-i" not in args:
        return [*args, *window]
    at = args.index("-i")
    return [*args[:at], "-ss", window[0], "-t", window[1], *args[at:]]


def _video_codec(ffmpeg: str, path: str) -> str:
    """The codec of the file's first real video track, "" when FFmpeg can't tell."""
    try:
        listing = subprocess.run(
            [ffmpeg, "-nostdin", "-hide_banner", "-i", path],
            stdout=subprocess.DEVNULL,
            stderr=subprocess.PIPE,
            timeout=120,
        )
    except (OSError, subprocess.TimeoutExpired):
        return ""
    return video_codec(listing.stderr.decode("utf-8", "replace"))


def _run(
    args: list[str],
    env: dict | None,
    path: str,
    freeze: Freeze,
    cancel_check: Callable[[], bool] | None,
    on_progress: Callable[[float], None] | None,
    nice_level: int,
    on_start: Callable[[int], None] | None = None,
) -> dict:
    name = os.path.basename(path)
    freeze.hold(cancel_check=cancel_check, name=name)
    if cancel_check and cancel_check():
        raise DecodeCancelled(f"Check of {name} cancelled")
    args, preexec = dies_with_caller(niced(args, nice_level))
    try:
        proc = subprocess.Popen(
            args, stdout=subprocess.PIPE, stderr=subprocess.PIPE, start_new_session=True, preexec_fn=preexec, env=env
        )
    except OSError as exc:
        raise DecodeError(f"Couldn't start FFmpeg for {name}: {exc.strerror or exc}") from exc
    if on_start is not None:
        on_start(proc.pid)
    watch = _Watch(on_progress)
    readers = [
        threading.Thread(target=watch.read_progress, args=(proc.stdout,), daemon=True, name="integrity-progress"),
        threading.Thread(target=watch.read_errors, args=(proc.stderr,), daemon=True, name="integrity-errors"),
    ]
    for reader in readers:
        reader.start()
    moved_at, reached = freeze.clock(), (-1.0, 0)
    try:
        while True:
            try:
                proc.wait(timeout=POLL_S)
                break
            except subprocess.TimeoutExpired:
                freeze.hold(proc, cancel_check=cancel_check, name=name)
                if cancel_check and cancel_check():
                    raise DecodeCancelled(f"Check of {name} cancelled") from None
                now = (watch.at, watch.errors)
                if now != reached:
                    moved_at, reached = freeze.clock(), now
                elif freeze.clock() - moved_at > STALL_S:
                    raise DecodeStalled(f"FFmpeg stopped making progress on {name}", watch.found()) from None
    except BaseException:
        if os.name == "posix":
            # The GPU helper has an FFmpeg of its own, in the same session.
            with contextlib.suppress(OSError):
                os.killpg(proc.pid, signal.SIGKILL)
        kill_and_collect(proc, what=f"file check of {name}", reaper_name="integrity-reaper", wait_s=5.0)
        raise
    for reader in readers:
        reader.join(10)
    for stream in (proc.stdout, proc.stderr):
        if stream is not None:
            stream.close()
    if cancel_check and cancel_check():
        raise DecodeCancelled(f"Check of {name} cancelled")
    return {"returncode": proc.returncode, **watch.found()}


def _still_readable(path: str) -> None:
    """Raise DecodeError when the share is what failed; a file that reads fine is itself cut."""
    try:
        with open(path, "rb") as handle:
            handle.read(1 << 20)
            handle.seek(max(0, os.fstat(handle.fileno()).st_size - (1 << 20)))
            handle.read()
    except OSError as exc:
        raise DecodeError(f"Couldn't read {os.path.basename(path)}: {exc.strerror or exc}") from exc


def decode_file(
    ffmpeg: str,
    path: str,
    *,
    gpu: str | None = None,
    gpu_device_path: str | None = None,
    cancel_check: Callable[[], bool] | None = None,
    pause_check: Callable[[], bool] | Freeze | None = None,
    on_progress: Callable[[float], None] | None = None,
    nice_level: int = 10,
    on_start: Callable[[int], None] | None = None,
) -> dict:
    """Decode ``path`` from start to end.

    Args:
        ffmpeg: The FFmpeg to decode with.
        path: The video.
        gpu: The worker's GPU type, None on a CPU worker.
        gpu_device_path: ``cuda:<index>`` or a ``/dev/dri`` render node.
        cancel_check: True once the job is cancelled.
        pause_check: True while the decode must stop where it is.
        on_progress: Told the second of the video reached.
        nice_level: The decode's nice increment.
        on_start: Told the pid of each process that starts decoding; it leads a session of its own.

    Returns:
        ``errors`` (how many the decoders reported), ``first_error_s``/``last_error_s``, ``lines`` (the first few),
        ``last_line``, ``seconds`` decoded, ``returncode`` and ``device`` (``nvidia``, ``intel``, ``apple`` or
        ``cpu``), ``gpu_only`` (``frames``, ``first_s``, ``last_s``, ``gpu``) when the GPU decoded frames wrong, on
        two runs, that the CPU decodes without an error, and ``start_errors`` when the only errors were at the start
        of the stream.

    Raises:
        DecodeCancelled: The job was cancelled.
        DecodeError: FFmpeg couldn't start, was stopped, or hung, or the share failed.
    """
    freeze = Freeze.of(pause_check)
    name = os.path.basename(path)
    seen: dict = {"errors": 0, "driver_errors": 0}
    stalled = False
    on_gpu = gpu_command(ffmpeg, path, gpu, gpu_device_path)
    # The NVIDIA helper checks the codec itself. An Intel GPU handed a codec it has no decoder for (AV1 before
    # 11th gen) has FFmpeg decode in software into GPU surfaces: no progress, and memory grows until the host hangs.
    if on_gpu is not None and gpu != "NVIDIA" and (codec := _video_codec(ffmpeg, path)) not in GPU_CODECS:
        logger.debug("File check of {} goes to the CPU: no GPU decode for {}", path, codec or "its video")
        on_gpu = None
    if on_gpu is not None:
        try:
            seen = _run(*on_gpu, path, freeze, cancel_check, on_progress, nice_level, on_start)
            # A helper that ran to the end without saying where it got to played nothing that can be judged. Both
            # NVIDIA and Intel report frames of undamaged files that they themselves decode wrong, so what a driver
            # reports is decoded again on the CPU.
            finished = seen["returncode"] == 0 and not seen["io_errors"] and seen["seconds"] > 0
            if not finished or seen["driver_errors"]:
                logger.debug(
                    "File check of {} goes to the CPU: the GPU ended with {} after {} driver reports",
                    path,
                    seen["returncode"],
                    seen["driver_errors"],
                )
        except DecodeStalled as exc:
            seen, finished, stalled = exc.seen, False, True
            logger.debug("File check of {} goes to the CPU: the GPU stopped", path)
        if finished and not seen["driver_errors"]:
            found = {**seen, "device": str(gpu).lower()}
            return _without_start_errors(ffmpeg, path, found, freeze, cancel_check, nice_level, on_start)
    tries: list[dict] = []
    for _attempt in range(2):
        result = _run(command(ffmpeg, path), None, path, freeze, cancel_check, on_progress, nice_level, on_start)
        result["device"] = CPU
        if not result["io_errors"]:
            break
        _still_readable(path)
        tries.append(result)
    else:
        # Two tries that stop at the same place, with a demuxer's bare I/O error, are a cut file whose container the
        # read can't measure. What only a share says, or stops at different places, means the share failed.
        same = abs(tries[0]["seconds"] - tries[1]["seconds"]) < 1.0 and tries[0]["errors"] == tries[1]["errors"]
        if not same or any(t.get("share_errors") for t in tries):
            raise DecodeError(
                f"Couldn't read all of {name}: the read failed part way through on two tries, at different places. "
                "Check the share, then use Check again."
            )
    if result["returncode"] < 0 or result["returncode"] in (137, INTERRUPTED):
        raise DecodeError(f"FFmpeg was stopped while checking {name}")
    if result["returncode"] in NOT_STARTED and not result["seconds"]:
        raise DecodeError(f"Couldn't start FFmpeg for {name}: {result['last_line'] or ffmpeg}")
    result = _without_start_errors(ffmpeg, path, result, freeze, cancel_check, nice_level, on_start)
    # A GPU that played nothing (Apple's refuses every frame of a video it can't play at all) or was fed data the
    # share garbled says nothing about the frames.
    reported = seen["driver_errors"] if seen.get("seconds") and not seen.get("io_errors") else 0
    # The errors the GPU's own FFmpeg saw besides the driver's, which the CPU sees again.
    alongside = seen["errors"] - seen["driver_errors"]
    if not reported:
        return result
    if result["errors"] > alongside:
        if seen["errors"] > result["errors"]:
            # The CPU confirms damage and the GPU had counted more of it: the CPU passes over some in silence.
            keys = ("errors", "driver_errors", "first_error_s", "last_error_s", "lines", "last_line")
            result.update({key: seen[key] for key in keys})
    else:
        # Undamaged data this GPU decodes wrong. The same GPU transcoding for a media server may show it broken; a TV's
        # own decoder may not.
        wrong = {
            "frames": reported,
            "first_s": seen["first_error_s"],
            "last_s": seen["last_error_s"],
            "gpu": str(gpu).lower(),
        }
        assert on_gpu is not None
        # A GPU that hung would likely hang again: its reports stand as they are.
        if stalled or _reported_again(on_gpu, wrong, path, freeze, cancel_check, nice_level, on_start):
            result["gpu_only"] = wrong
    return result


def _reported_again(
    on_gpu: tuple[list[str], dict | None],
    wrong: dict,
    path: str,
    freeze: Freeze,
    cancel_check: Callable[[], bool] | None,
    nice_level: int,
    on_start: Callable[[int], None] | None,
) -> bool:
    """Whether the GPU reports frames again around where it did, or a second run can't tell.

    A driver also reports frames on one run that it decodes without a word on the next.
    """
    if wrong["first_s"] is None or wrong["last_s"] is None:
        return True
    start = max(0.0, wrong["first_s"] - AGAIN_BEFORE_S)
    args, env = on_gpu
    args = windowed(args, start, wrong["last_s"] + AGAIN_AFTER_S - start)
    try:
        again = _run(args, env, path, freeze, cancel_check, None, nice_level, on_start)
    except DecodeStalled:
        return True
    if again["returncode"] != 0 or again["io_errors"] or again["seconds"] <= 0:
        return True
    # Reports right after the seek belong to the seek; the frames reported before are further in.
    seek_only = start > 0 and (again["last_error_s"] or 0.0) < AGAIN_SEEK_S
    if again["driver_errors"] and not seek_only:
        return True
    logger.debug("File check of {}: the GPU's reports didn't come back on a second run", path)
    return False


def _without_start_errors(
    ffmpeg: str,
    path: str,
    result: dict,
    freeze: Freeze,
    cancel_check: Callable[[], bool] | None,
    nice_level: int,
    on_start: Callable[[int], None] | None,
) -> dict:
    """The result without the errors of a stream that starts before its first keyframe.

    Players skip the frames that lack their references. An error's time is only the last second FFmpeg reported, once a
    second of the clock, so a few errors that seem early are confirmed by decoding the first seconds alone.
    """
    errors, last = result["errors"], result["last_error_s"]
    if not 0 < errors < START_MAX or last is None or last >= START_S or result.get("io_errors"):
        return result
    args = command(ffmpeg, path)
    args[args.index("-i") : args.index("-i")] = ["-t", str(START_S)]
    start = _run(args, None, path, freeze, cancel_check, None, nice_level, on_start)
    stopped = start["returncode"] < 0 or start["returncode"] in (137, INTERRUPTED)
    if start["errors"] < errors or start["io_errors"] or stopped:
        return result
    return {**result, "errors": 0, "first_error_s": None, "last_error_s": None, "start_errors": errors}
