"""ffprobe wrapper for duration, chapters, the container's and first audio stream's first timestamps, the audio streams,
the main video stream's codec, first packet headers and last readable timestamp, and the bounded kill it shares with the
fingerprint ffmpeg.

A process stuck in an uninterruptible read on a stalled network mount can't die until that read returns, and it holds
its pipes until then. Collecting it with a plain ``wait()`` or ``communicate()`` -- what ``subprocess.run`` does after
its own timeout -- blocks the caller, and whatever worker slot or lock it holds, for as long as the stall lasts. Such a
process goes to a reaper thread instead, and counts as stuck until the reaper collects it, so callers can stop
starting more on what is most likely the same stalled mount.
"""

from __future__ import annotations

import contextlib
import json
import math
import os
import shutil
import subprocess
import threading
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from loguru import logger

from ..display_rotation import display_matrix, rotation_filter

KILL_WAIT_S = 5.0
FFPROBE_REAPER = "ffprobe-reaper"
# ffmpeg's wording when it has no decoder for the audio stream it read (ffmpeg 7+, then older builds).
NO_DECODER_HINTS = ("no decoder found for", "not found for input stream")
# Killed processes of one kind (ffprobe, fingerprint ffmpeg, audio analysis) left stuck on their files before no new one
# of that kind is started.
MAX_STUCK_PROCESSES = 2
# A container length over this is taken as wrong (a subtitle track left with a garbage length: 23 h, 27 h, 49 days),
# and the video's own end stands in for it. Real files run to about 10 h, and below this a length is the file's: a
# truncated film looks exactly like a polluted one except that its container length is still the film's real runtime
# (Iron Man 2 stops at 51 min of 2 h 5 min), and replacing that would hide the cut.
IMPLAUSIBLE_LENGTH_S = 12 * 3600
IMPLAUSIBLE_LENGTH_MS = IMPLAUSIBLE_LENGTH_S * 1000
# Where the end read starts before the stated length: enough to reach the last keyframe of any sane GOP.
_END_READ_BACK_S = 10.0
# The end read stops this many seconds past where it starts: ffprobe has no bound on both seconds and packets at once.
_END_READ_SPAN_S = 60.0
_stuck: dict[str, int] = {}
_stuck_lock = threading.Lock()


class ProbeError(Exception):
    """ffprobe could not read the file."""


class ProbeTimeoutError(ProbeError):
    """ffprobe didn't finish within its time limit (most likely a stalled mount)."""


class StalledMountError(Exception):
    """A process wasn't started because ``MAX_STUCK_PROCESSES`` earlier ones are still stuck reading their files, on
    what is most likely the same stalled mount. Every such error is also one of its step's own errors."""


class ProbeStalledError(ProbeError, StalledMountError):
    """``MAX_STUCK_PROCESSES`` earlier ffprobes are still stuck reading their files, so none is started: not this
    file's fault, and nothing should be recorded against it."""


@dataclass(frozen=True)
class Chapter:
    """A container chapter (times in ms)."""

    start_ms: int
    end_ms: int | None
    title: str


@dataclass(frozen=True)
class MediaProbe:
    """What the marker pipeline needs from ffprobe.

    Attributes:
        duration_ms: Container duration, None when ffprobe reports none.
        chapters: Chapters in container order.
        start_time_ms: The container's first timestamp. Recorded-TV ``.ts`` files carry a PCR base (30000 s measured),
            and frame timestamps read with ``-copyts`` are that much later than the file's own seconds.
        frame_rate: The first video stream's frame rate (cover art left out), None when there is none or ffprobe
            reports none (``markers.speed``: a 25 fps release of a film-rate show plays 4.3 % fast).
    """

    duration_ms: int | None
    chapters: tuple[Chapter, ...]
    start_time_ms: int | None = None
    frame_rate: float | None = None


def stuck_processes(reaper_name: str) -> int:
    """How many killed processes handed to this reaper are still stuck holding their output."""
    with _stuck_lock:
        return _stuck.get(reaper_name, 0)


def _count_stuck(reaper_name: str, step: int) -> None:
    with _stuck_lock:
        _stuck[reaper_name] = _stuck.get(reaper_name, 0) + step


def refuse_if_stalled(stuck: int, refusal: str, processes: str, error: type[Exception]) -> None:
    """Refuse to start another process while too many earlier ones are still stuck.

    Args:
        stuck: ``stuck_processes`` of the process's reaper.
        refusal: What is not being done, for the message (``Not reading /media/a.mkv``).
        processes: What the stuck ones are, in the plural.
        error: The step's ``StalledMountError`` subclass to raise.

    Raises:
        StalledMountError: ``error``, when ``stuck`` has reached ``MAX_STUCK_PROCESSES``.
    """
    if stuck >= MAX_STUCK_PROCESSES:
        raise error(f"{refusal}: {stuck} earlier {processes} are still stuck reading their files")


def kill_and_collect(
    proc: subprocess.Popen,
    *,
    what: str,
    reaper_name: str,
    wait_s: float | None = None,
) -> bool:
    """Kill a process and collect it, waiting at most ``wait_s``.

    One that still holds its output then goes to a daemon reaper thread, and counts in
    ``stuck_processes(reaper_name)`` until the reaper collects it. The count is app-wide, not per mount: telling mounts
    apart needs a stat of the file, which itself blocks on the stalled mount (as the pipeline's own stat already does).

    Args:
        proc: The process, started with pipes.
        what: What it was doing, for the warning (``ffprobe reading x.mkv``).
        reaper_name: The reaper thread's name, which its stuck processes are counted under.
        wait_s: How long it may take to exit and let go of its pipes (``KILL_WAIT_S`` when None).

    Returns:
        True when it was collected here; False when it still held its output.
    """
    proc.kill()
    try:
        proc.communicate(timeout=KILL_WAIT_S if wait_s is None else wait_s)
        return True
    except subprocess.TimeoutExpired:
        pass
    reap_in_background(proc, what=what, reaper_name=reaper_name, collect=proc.communicate)
    return False


def reap_in_background(proc: subprocess.Popen, *, what: str, reaper_name: str, collect: Callable[[], object]) -> None:
    """Leave a killed process that still holds its output to a daemon thread, counted in
    ``stuck_processes(reaper_name)`` until ``collect`` returns.

    Args:
        proc: The killed process.
        what: What it was doing, for the warning.
        reaper_name: The reaper thread's name.
        collect: Collects the process: ``proc.communicate``, or ``proc.wait`` when other threads read its pipes.
    """
    logger.warning("{} still holds its output after being stopped; leaving it to finish on its own", what)
    _count_stuck(reaper_name, 1)  # before the reaper starts, so its count-down can never come first
    try:
        threading.Thread(target=_reap, args=(collect, reaper_name), daemon=True, name=reaper_name).start()
    except RuntimeError as exc:
        # Nothing will ever collect it, so nothing could ever count it down: counted, it would stop that kind of
        # process for the rest of the app's run.
        _count_stuck(reaper_name, -1)
        logger.warning("Couldn't start a thread to collect {}: {}", what, exc)


def _reap(collect: Callable[[], object], reaper_name: str) -> None:
    try:
        with contextlib.suppress(OSError, ValueError):
            collect()
    finally:
        _count_stuck(reaper_name, -1)


def ffprobe_path_for(ffmpeg_path: str | None) -> str:
    """Prefer the ffprobe shipped next to the configured ffmpeg (jellyfin-ffmpeg in the image)."""
    if ffmpeg_path:
        sibling = os.path.join(os.path.dirname(ffmpeg_path), "ffprobe")
        if os.path.isfile(sibling) and os.access(sibling, os.X_OK):
            return sibling
    return shutil.which("ffprobe") or "ffprobe"


def _ms(value: Any) -> int | None:
    try:
        return int(round(float(value) * 1000))
    except (TypeError, ValueError, OverflowError):
        # Defensive: non-finite values can't become ms (nan raises ValueError, inf raises
        # OverflowError on round()); not a claim that ffprobe actually emits either.
        return None


def _seconds(value: Any) -> float | None:
    try:
        seconds = float(value)
    except (TypeError, ValueError):
        return None  # "N/A", or absent
    return seconds if math.isfinite(seconds) else None


def _is_cover_art(stream: dict[str, Any]) -> bool:
    """Whether a stream is an attached picture (cover art), which is neither the file's picture nor its length."""
    return bool((stream.get("disposition") or {}).get("attached_pic"))


def _stream_length_s(stream: dict[str, Any]) -> float | None:
    """The length a stream states: its own ``duration`` (MP4), else its ``DURATION`` tag (Matroska; older mkvmerge
    names it ``DURATION-eng``); None when it states neither."""
    tagged = next(
        (value for key, value in (stream.get("tags") or {}).items() if str(key).upper().split("-")[0] == "DURATION"),
        None,
    )
    return _seconds(stream.get("duration")) or _clock_s(tagged)


def probe_media(path: str, *, ffprobe: str, timeout_s: float = 60.0) -> MediaProbe:
    """Read duration, chapters and the container's first timestamp.

    Args:
        path: Media file.
        ffprobe: ffprobe binary.
        timeout_s: Hard timeout (hung mounts must not hold a check thread forever): the call returns within it plus
            the bounded wait for the killed ffprobe (``KILL_WAIT_S``). ``subprocess.run`` would wait for it
            without a limit, and an ffprobe stuck in a read on a stalled mount can't exit until the read returns.

    Returns:
        Duration (None if unknown), chapters in container order, and the container's first timestamp (None if the file
        reports none; recordings carry a large one, which credits frame times are read against).

    Raises:
        ProbeStalledError: ``MAX_STUCK_PROCESSES`` earlier ffprobes are still stuck; none is started.
        ProbeTimeoutError: ffprobe ran past ``timeout_s``.
        ProbeError: ffprobe missing, failed or returned invalid JSON.
    """
    entries = "stream=codec_type,duration,avg_frame_rate,r_frame_rate:stream_disposition=attached_pic:stream_tags"
    cmd = [ffprobe, "-v", "error", "-print_format", "json", "-show_format", "-show_chapters",
           "-show_entries", entries, path]  # fmt: skip
    data = _ffprobe_json(cmd, path, timeout_s)
    chapters = []
    for raw in data.get("chapters") or []:
        tags = {str(k).lower(): v for k, v in (raw.get("tags") or {}).items()}
        start = _ms(raw.get("start_time"))
        if start is None:
            continue
        chapters.append(Chapter(start, _ms(raw.get("end_time")), str(tags.get("title") or "")))
    fmt = data.get("format") or {}
    streams = data.get("streams")
    container_ms = _ms(fmt.get("duration"))
    picture_and_sound_ms = _picture_and_sound_ms(streams)
    duration_ms = _file_ms(picture_and_sound_ms, container_ms)
    if picture_and_sound_ms is None and container_ms is not None:
        start_s = _seconds(fmt.get("start_time")) or 0.0
        duration_ms = (
            _video_end_under_a_stream_length(path, ffprobe, timeout_s, streams, container_ms, start_s) or duration_ms
        )
    return MediaProbe(
        duration_ms=duration_ms,
        chapters=tuple(chapters),
        start_time_ms=_ms(fmt.get("start_time")),
        frame_rate=_video_frame_rate(data.get("streams")),
    )


def _video_end_under_a_stream_length(
    path: str, ffprobe: str, timeout_s: float, streams: object, container_ms: int, start_s: float
) -> int | None:
    """Where the picture ends when the container's length is a non-picture stream's and the picture's own length is
    unstated, so the container says nothing of it (a subtitle track left with a wrong length, or one running past the
    picture, sets the container's). One read of the packets from just before that length, never the whole file.

    Returns:
        The picture's end in ms when the container's length is over ``IMPLAUSIBLE_LENGTH_S`` and the picture ends
        before half of it; None when not, no stream shares the container's length, or ffprobe has no answer (the
        container's length stands, so a truncated file is still found cut short).
    """
    if container_ms <= IMPLAUSIBLE_LENGTH_MS:
        return None
    other_ms = _non_picture_ms(streams)
    if other_ms is None or other_ms < container_ms - 1000:
        return None
    try:
        end_s = last_video_time_s(
            path,
            ffprobe=ffprobe,
            from_s=start_s + container_ms / 1000.0 - _END_READ_BACK_S,
            timeout_s=timeout_s,
            max_span_s=_END_READ_SPAN_S,
        )
    except ProbeError as exc:
        logger.debug("Couldn't read where the video of {} ends: {}", os.path.basename(path), exc)
        return None
    if end_s is None or end_s >= container_ms / 2000.0:
        return None
    return _ms(end_s)


def _non_picture_ms(streams: object) -> int | None:
    """The longest length a stream other than video (a subtitle or audio track) states; None when none does."""
    ends_s = []
    for stream in streams if isinstance(streams, list) else []:
        if not isinstance(stream, dict) or stream.get("codec_type") == "video":
            continue
        seconds = _stream_length_s(stream)
        if seconds and seconds > 0:
            ends_s.append(seconds)
    return _ms(max(ends_s)) if ends_s else None


def _rate(value: object) -> float | None:
    """An ffprobe rate such as ``24000/1001`` as a number; None for ``0/0``, ``N/A`` or anything unreadable."""
    try:
        numerator, denominator = (float(part) for part in str(value).split("/"))
    except ValueError:
        return None
    if denominator <= 0 or numerator <= 0 or not math.isfinite(numerator / denominator):
        return None
    return numerator / denominator


def _file_ms(streams_ms: int | None, container_ms: int | None) -> int | None:
    """The file's length: where its video and audio end, never past the container's own length (a stale tag carried
    over from an earlier mux can't lengthen the file); the container's when the streams don't all say."""
    if streams_ms is None or container_ms is None:
        return streams_ms or container_ms
    return min(streams_ms, container_ms)


def _picture_and_sound_ms(streams: object) -> int | None:
    """Where the file's video and audio end: the longest of its video and audio streams, cover art aside; None when
    any of them states no length (the longest of the rest could end well before the picture).

    The container's duration is its longest track's, and a subtitle track can run far past the picture (#434: a
    Blu-ray carrying the broadcast's subtitles, 7 min longer than its video and audio).
    """
    ends_s = []
    for stream in streams if isinstance(streams, list) else []:
        if not isinstance(stream, dict) or stream.get("codec_type") not in ("video", "audio"):
            continue
        if _is_cover_art(stream):
            continue
        seconds = _stream_length_s(stream)
        if not seconds or seconds <= 0:
            return None
        ends_s.append(seconds)
    return _ms(max(ends_s)) if ends_s else None


def _clock_s(value: object) -> float | None:
    """A Matroska ``DURATION`` tag (``h:mm:ss.fffffffff``) in seconds; None when it isn't one."""
    try:
        hours, minutes, seconds = (float(part) for part in str(value).split(":"))
    except ValueError:
        return None
    total = hours * 3600 + minutes * 60 + seconds
    return total if math.isfinite(total) else None


def _video_frame_rate(streams: object) -> float | None:
    """The first video stream's average frame rate, or its base rate when it reports no average; cover art (an
    attached picture) doesn't count."""
    for stream in streams if isinstance(streams, list) else []:
        if not isinstance(stream, dict) or stream.get("codec_type") != "video":
            continue
        if _is_cover_art(stream):
            continue
        return _rate(stream.get("avg_frame_rate")) or _rate(stream.get("r_frame_rate"))
    return None


@dataclass(frozen=True)
class StreamStarts:
    """Where the container and its first audio stream start, whether it has a picture to decode, and that picture's
    pixel format and turn.

    Attributes:
        container_s: The container's first timestamp (0.0 when it reports none).
        audio_s: The first audio stream's first timestamp, None when the file has no audio stream or reports none.
        has_video: Whether it has a video stream that isn't cover art.
        pix_fmt: ffprobe's ``pix_fmt`` for the first video stream that isn't cover art (``yuv420p``,
            ``yuv420p10le``), None when there is none or ffprobe names none.
        turned: Whether FFmpeg shows that picture turned or mirrored from how it is stored (:func:`shown_turned`).
    """

    container_s: float
    audio_s: float | None
    has_video: bool = True
    pix_fmt: str | None = None
    turned: bool = False

    @property
    def audio_offset_s(self) -> float:
        """How far into the file the first audio sample plays: a fingerprint's point 0 is that sample, since ffmpeg
        doesn't pad the late start of an audio stream (measured on an mkv whose audio starts 2 s after its video)."""
        return 0.0 if self.audio_s is None else max(0.0, self.audio_s - self.container_s)


@dataclass(frozen=True)
class AudioStream:
    """One audio stream of a file, as ffprobe lists it."""

    index: int
    codec: str | None
    channels: int
    language: str | None = None


def audio_streams(path: str, *, ffprobe: str, timeout_s: float = 60.0) -> list[AudioStream]:
    """The file's audio streams in the order ffmpeg prefers them when it picks one itself: default-flagged first, then
    most channels, then file order. Reads only the headers.

    Args:
        path: Media file.
        ffprobe: ffprobe binary.
        timeout_s: Hard timeout, as for :func:`probe_media`.

    Returns:
        The audio streams; empty for a file without one.

    Raises:
        ProbeStalledError: ``MAX_STUCK_PROCESSES`` earlier ffprobes are still stuck; none is started.
        ProbeTimeoutError: ffprobe ran past ``timeout_s``.
        ProbeError: ffprobe missing, failed or returned something other than its JSON.
    """
    cmd = [ffprobe, "-v", "error", "-select_streams", "a", "-show_entries",
           "stream=index,codec_name,channels:stream_disposition=default:stream_tags=language", "-of", "json", path]  # fmt: skip
    data = _ffprobe_json(cmd, path, timeout_s)
    streams = data.get("streams")
    if not isinstance(streams, list):
        raise ProbeError(f"ffprobe returned an unexpected stream list for {path}")
    ranked: list[tuple[bool, int, AudioStream]] = []
    for stream in streams:
        if not isinstance(stream, dict) or type(stream.get("index")) is not int:
            continue
        channels = stream.get("channels")
        codec = stream.get("codec_name")
        language = (stream.get("tags") or {}).get("language")
        found = AudioStream(
            stream["index"],
            codec if isinstance(codec, str) and codec else None,
            channels if type(channels) is int and channels > 0 else 0,
            language if isinstance(language, str) and language else None,
        )
        ranked.append((bool((stream.get("disposition") or {}).get("default")), found.channels, found))
    ranked.sort(key=lambda entry: (not entry[0], -entry[1], entry[2].index))
    return [entry[2] for entry in ranked]


def stream_starts(path: str, *, ffprobe: str, timeout_s: float = 60.0) -> StreamStarts:
    """The container's and the first audio stream's start times, and whether there is a video stream and its pixel
    format and turn, from one ffprobe that reads only the headers.

    Args:
        path: Media file.
        ffprobe: ffprobe binary.
        timeout_s: Hard timeout, as for :func:`probe_media`.

    Returns:
        Both start times, and the picture.

    Raises:
        ProbeStalledError: ``MAX_STUCK_PROCESSES`` earlier ffprobes are still stuck; none is started.
        ProbeTimeoutError: ffprobe ran past ``timeout_s``.
        ProbeError: ffprobe missing, failed or returned something other than its JSON.
    """
    cmd = [ffprobe, "-v", "error", "-show_entries",
           "format=start_time:stream=codec_type,start_time,pix_fmt:stream_disposition=attached_pic"
           ":stream_side_data=displaymatrix", "-of", "json",
           path]  # fmt: skip
    data = _ffprobe_json(cmd, path, timeout_s)
    streams = data.get("streams") or []
    if not isinstance(streams, list):
        raise ProbeError(f"ffprobe returned an unexpected stream list for {path}")
    streams = [stream for stream in streams if isinstance(stream, dict)]
    fmt = data.get("format") or {}
    audio: dict[str, Any] = next((stream for stream in streams if stream.get("codec_type") == "audio"), {})
    picture = next(
        (stream for stream in streams if stream.get("codec_type") == "video" and not _is_cover_art(stream)),
        None,
    )
    pix_fmt = picture.get("pix_fmt") if picture is not None else None
    container = _seconds(fmt.get("start_time") if isinstance(fmt, dict) else None)
    return StreamStarts(
        container or 0.0,
        _seconds(audio.get("start_time")),
        picture is not None,
        pix_fmt if isinstance(pix_fmt, str) and pix_fmt else None,
        picture is not None and shown_turned(picture),
    )


def shown_turned(stream: dict[str, Any]) -> bool:
    """Whether FFmpeg shows a video stream turned or mirrored from how it is stored, by its display matrix.

    FFmpeg turns only frames in memory, never GPU surfaces, so a GPU's frames of such a stream are read the way the
    CPU's are: downloaded by ffmpeg itself (``frames.surface_format``).

    Args:
        stream: One entry of ffprobe's ``streams``, read with ``stream_side_data=displaymatrix``.

    Returns:
        True for a stream FFmpeg turns or mirrors on the CPU.
    """
    return rotation_filter(display_matrix(stream)) is not None


@dataclass(frozen=True)
class VideoPacket:
    """One video packet's header.

    Attributes:
        pts_s: Its presentation time in seconds, None when the container gives none.
        keyframe: Whether it decodes on its own.
    """

    pts_s: float | None
    keyframe: bool


@dataclass(frozen=True)
class VideoPackets:
    """The main video stream's codec, pixel format, turn and first packet headers.

    Attributes:
        codec: ffprobe's ``codec_name`` for the stream (``h264``, ``vp9``), None when the file has no video stream or
            ffprobe names none.
        packets: The packets in the file's order.
        pix_fmt: ffprobe's ``pix_fmt`` for the stream (``yuv420p``, ``yuv420p10le``), None when it names none.
        turned: Whether FFmpeg shows the stream turned or mirrored from how it is stored (:func:`shown_turned`).
    """

    codec: str | None
    packets: tuple[VideoPacket, ...]
    pix_fmt: str | None = None
    turned: bool = False


def video_packets(path: str, *, ffprobe: str, packets: int, timeout_s: float = 60.0) -> VideoPackets:
    """The codec, pixel format, turn and first ``packets`` packet headers of the file's main video stream, from one
    ffprobe.

    Read from the start of the file up to those packets (not the whole file), and nothing is decoded. ``V`` leaves out
    cover art and thumbnails, which are single-picture streams.

    Args:
        path: Media file.
        ffprobe: ffprobe binary.
        packets: How many video packets to read.
        timeout_s: Hard timeout, as for :func:`probe_media`.

    Returns:
        The stream's codec and pixel format, and its packets: fewer when the stream is shorter, none when the file
        has no video.

    Raises:
        ProbeStalledError: ``MAX_STUCK_PROCESSES`` earlier ffprobes are still stuck; none is started.
        ProbeTimeoutError: ffprobe ran past ``timeout_s``.
        ProbeError: ffprobe missing, failed or returned something other than its JSON packet and stream lists.
    """
    cmd = [ffprobe, "-v", "error", "-select_streams", "V:0", "-read_intervals", f"%+#{packets}",
           "-show_entries", "packet=pts_time,flags:stream=codec_name,pix_fmt:stream_side_data=displaymatrix", "-of", "json",
           path]  # fmt: skip
    data = _ffprobe_json(cmd, path, timeout_s)
    raw = data.get("packets", [])
    if not isinstance(raw, list) or not all(isinstance(packet, dict) for packet in raw):
        raise ProbeError(f"ffprobe returned an unexpected packet list for {path}")
    streams = data.get("streams", [])
    if not isinstance(streams, list) or not all(isinstance(stream, dict) for stream in streams):
        raise ProbeError(f"ffprobe returned an unexpected stream list for {path}")
    codec = streams[0].get("codec_name") if streams else None
    pix_fmt = streams[0].get("pix_fmt") if streams else None
    return VideoPackets(
        codec if isinstance(codec, str) and codec else None,
        tuple(VideoPacket(_seconds(packet.get("pts_time")), "K" in str(packet.get("flags", ""))) for packet in raw),
        pix_fmt if isinstance(pix_fmt, str) and pix_fmt else None,
        bool(streams) and shown_turned(streams[0]),
    )


def last_video_time_s(
    path: str, *, ffprobe: str, from_s: float | None, timeout_s: float = 60.0, max_span_s: float | None = None
) -> float | None:
    """How far into the file its main video stream can be read: the latest timestamp among its packets from ``from_s``
    to the end of the file (from the start when None), with the container's own start time taken off.

    A file cut short keeps the duration its header states, so only its packets show where it really ends. Nothing is
    decoded, but every packet from ``from_s`` on is read. A seek past the end of a Matroska file that lost its index
    lands on its last keyframe; one into an MP4 whose index points past the end reads nothing (read it from the start).

    Args:
        path: Media file.
        ffprobe: ffprobe binary.
        from_s: Where to start reading, in the stream's own times; None reads the whole file.
        timeout_s: Hard timeout, as for :func:`probe_media`.
        max_span_s: With ``from_s``, stop reading this many seconds after it, for a caller that
            only needs the packets near ``from_s``; None reads to the end of the file.

    Returns:
        Seconds from the start of the file; None when no packet with a time was read.

    Raises:
        ProbeStalledError: ``MAX_STUCK_PROCESSES`` earlier ffprobes are still stuck; none is started.
        ProbeTimeoutError: ffprobe ran past ``timeout_s``.
        ProbeError: ffprobe missing, failed or returned something other than its JSON packet list.
    """
    cmd = [ffprobe, "-v", "error", "-select_streams", "V:0"]
    if from_s is not None:
        bound = f"+{max_span_s:.3f}" if max_span_s is not None else ""
        cmd += ["-read_intervals", f"{from_s:.3f}%{bound}"]
    cmd += ["-show_entries", "packet=pts_time:format=start_time", "-of", "json=compact=1", path]
    data = _ffprobe_json(cmd, path, timeout_s)
    raw = data.get("packets", [])
    if not isinstance(raw, list) or not all(isinstance(packet, dict) for packet in raw):
        raise ProbeError(f"ffprobe returned an unexpected packet list for {path}")
    times = [seconds for packet in raw if (seconds := _seconds(packet.get("pts_time"))) is not None]
    if not times:
        return None
    container = data.get("format")
    start_s = _seconds(container.get("start_time")) if isinstance(container, dict) else None
    return max(times) - (start_s or 0.0)


def _ffprobe_json(cmd: list[str], path: str, timeout_s: float) -> dict[str, Any]:
    """Run ffprobe (:func:`_run_ffprobe`) and read its JSON object.

    Raises:
        ProbeStalledError: ``MAX_STUCK_PROCESSES`` earlier ffprobes are still stuck; none is started.
        ProbeTimeoutError: ffprobe ran past ``timeout_s``.
        ProbeError: ffprobe missing, failed or returned something other than a JSON object.
    """
    stdout = _run_ffprobe(cmd, path, timeout_s)
    try:
        data = json.loads(stdout or "")
    except ValueError as exc:
        raise ProbeError(f"ffprobe returned invalid JSON for {path}") from exc
    if not isinstance(data, dict):
        raise ProbeError(f"ffprobe returned unexpected JSON for {path}: top level was {type(data).__name__}")
    return data


def _run_ffprobe(cmd: list[str], path: str, timeout_s: float) -> str:
    """Run ffprobe with a hard timeout and a bounded kill; its stdout.

    Raises:
        ProbeStalledError: ``MAX_STUCK_PROCESSES`` earlier ffprobes are still stuck; none is started.
        ProbeTimeoutError: ffprobe ran past ``timeout_s``.
        ProbeError: ffprobe missing or exited non-zero.
    """
    refuse_if_stalled(stuck_processes(FFPROBE_REAPER), f"Not reading {path}", "ffprobes", ProbeStalledError)
    try:
        # ffprobe's messages quote names and tags as the file has them, which needn't be UTF-8.
        proc = subprocess.Popen(cmd, stdout=subprocess.PIPE, stderr=subprocess.PIPE, encoding="utf-8", errors="replace")
    except OSError as exc:
        raise ProbeError(f"ffprobe failed for {path}: {type(exc).__name__}: {exc}") from exc
    try:
        stdout, stderr = proc.communicate(timeout=timeout_s)
    except subprocess.TimeoutExpired as exc:
        kill_and_collect(proc, what=f"ffprobe reading {os.path.basename(path)}", reaper_name=FFPROBE_REAPER)
        # Shown to the user, who is told the file by whoever reports it; the exception's text is the command line.
        raise ProbeTimeoutError(
            f"ffprobe didn't answer within {timeout_s:.0f} s (the disk or network share may be stalled)"
        ) from exc
    if proc.returncode != 0:
        raise ProbeError(f"ffprobe exited {proc.returncode} for {path}: {(stderr or '').strip()[:300]}")
    return stdout
