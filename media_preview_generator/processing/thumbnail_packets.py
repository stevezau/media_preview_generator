"""Leave out of a full decode what no thumbnail needs.

A thumbnail shows the last frame at or before its time, and decoding that frame takes the packets from the keyframe
before it. With a keyframe every 10 s and a thumbnail every 6 s that is about half the video; the rest was decoded for
nothing. :func:`plan_packets` works out which packets those are and writes them down as an FFmpeg bitstream filter,
which drops the others between the demuxer and the decoder: one FFmpeg run and one read of the file, as before, and the
same thumbnails.

Any doubt about a file gives no plan, and the whole video is decoded.
"""

from __future__ import annotations

import bisect
import json
import math
import os
import subprocess
import sys
from dataclasses import asdict, dataclass
from typing import Any, BinaryIO

from loguru import logger

from ..media import matroska
from ..media.ffprobe import FFPROBE_REAPER
from ..subprocesses import bounded_process
from . import media_details
from .keyframes import container_format, video_duration_seconds

# Only Matroska, whose index lists the keyframes and whose times FFmpeg counts in whole milliseconds.
_CONTAINERS = frozenset({"Matroska", "WebM"})
# MediaInfo's names.
_CODECS = frozenset({"AVC", "HEVC", "VP9"})
# The same three as Matroska names them.
_AVC, _HEVC, _VP9 = "V_MPEG4/ISO/AVC", "V_MPEGH/ISO/HEVC", "V_VP9"
# FFmpeg's time base for such a file, as ffprobe prints it.
_MILLISECONDS = "1/1000"

# A decoder hands a frame on once it has seen a few later ones, and H.264 and HEVC let it hold back 16 at most. A held
# frame comes out after the next keyframe, or never, so this many more are decoded after each thumbnail's.
_HELD_FRAMES = 16
# Added to each thumbnail's time for rounding: the wrong side of a millisecond would lose its frame.
_ROUNDING_MS = 2
# Over this share of the video there is nothing to gain.
_MAX_SHARE = 0.9
# The filter is one command-line argument. Linux caps one at 128 KiB, Windows the whole command at 32,767 characters.
_MAX_FILTER_CHARS = 24_000 if os.name == "nt" else 100_000

# More thumbnails than any video has, so a file with a damaged duration isn't worked on for hours.
_MAX_THUMBNAILS = 50_000

# Keyframes looked at before a file is trusted, spread over the video. All of them would take half a minute on a disk;
# this many find the one kind of real file that mixes clean starts with others, about 7% of its keyframes, 99 times in
# 100.
_CHECKED_KEYFRAMES = 60
# A busy disk takes up to 12 s. On a share slower than this the whole video is decoded.
_CHECK_TIMEOUT_S = 30
# The units of a frame looked at to find its picture: its headers and messages come first.
_MAX_UNITS = 64


@dataclass(frozen=True)
class PacketPlan:
    """The packets a video's thumbnails need.

    Attributes:
        packet_filter: The input bitstream filter that drops the others.
        share: How much of the video is still decoded, 0 to 1.
    """

    packet_filter: str
    share: float


class _DecodeWholeError(ValueError):
    """Why a file's whole video has to be decoded."""


def plan_packets(video_file: str, media_info: Any, *, fps_value: float, ffmpeg_path: str | None) -> PacketPlan | None:
    """Work out which packets the thumbnails of a file need.

    Args:
        video_file: The file.
        media_info: Its parsed MediaInfo.
        fps_value: Thumbnails per second, exactly as the ``fps`` filter gets it: thumbnail *n* is at ``n / fps_value``.
        ffmpeg_path: The configured FFmpeg, whose ffprobe is used.

    Returns:
        The plan, or None when the whole video has to be decoded: another container or codec, no steady frame rate, no
        usable index, a keyframe decoding can't start at, or little to leave out.
    """
    tracks = media_info.video_tracks
    duration_s = video_duration_seconds(media_info)
    if container_format(media_info) not in _CONTAINERS or len(tracks) != 1 or tracks[0].format not in _CODECS:
        return None
    if not duration_s or not media_details.has_steady_frame_rate(media_info):
        return None
    duration_ms = math.ceil(duration_s * 1000)
    if duration_ms * fps_value / 1000 > _MAX_THUMBNAILS:
        return None
    held_ms = math.ceil(_HELD_FRAMES * 1000 / float(tracks[0].frame_rate))
    try:
        _check_times(video_file, ffmpeg_path)
        return _plan_in_child(video_file, fps_value, duration_ms, held_ms)
    except (_DecodeWholeError, subprocess.TimeoutExpired, OSError) as exc:
        logger.debug("Decoding the whole of '{}': {}", video_file, exc)
        return None


def _plan_in_child(video_file: str, fps_value: float, duration_ms: int, held_ms: int) -> PacketPlan:
    """Read the file in a process of its own: a read stuck on a dead mount can't be stopped in this one."""
    result = bounded_process.run_bounded(
        [sys.executable, "-m", __name__, json.dumps([video_file, fps_value, duration_ms, held_ms])],
        timeout=_CHECK_TIMEOUT_S,
        reaper_name=FFPROBE_REAPER,
        what=f"the keyframe check of {os.path.basename(video_file)}",
    )
    try:
        answer = json.loads(result.stdout)
        if "reason" not in answer:
            return PacketPlan(**answer)
    except (ValueError, TypeError) as exc:
        raise _DecodeWholeError(f"its keyframe check gave no answer (exit code {result.returncode})") from exc
    raise _DecodeWholeError(answer["reason"])


def _plan_from_file(video_file: str, fps_value: float, duration_ms: int, held_ms: int) -> PacketPlan:
    """Work the plan out from the file's index, and check the keyframes it starts at.

    Raises:
        Exception: Whatever was wrong with the file; the whole video is decoded then.
    """
    with open(video_file, "rb") as source:
        index = matroska.read_video_index(source)
        if index is None:
            raise _DecodeWholeError("it has no usable seek index")
        entries = {round(time_ms): entry for entry, time_ms in enumerate(index.times_ms)}
        stretches = _needed_stretches(sorted(entries), fps_value, duration_ms, held_ms)
        # The last one runs to the end of the video.
        needed_ms = sum(end - start for start, end in stretches[:-1]) + max(0, duration_ms - stretches[-1][0])
        share = needed_ms / duration_ms
        if share > _MAX_SHARE:
            raise _DecodeWholeError(f"the thumbnails need {share:.0%} of it")
        packet_filter = _drop_filter(stretches)
        if len(packet_filter) > _MAX_FILTER_CHARS:
            raise _DecodeWholeError(f"{len(stretches)} stretches are too many for one run")
        _check_starts(source, index, [entries[start] for start, _ in stretches[1:]])
    return PacketPlan(packet_filter, share)


def _needed_stretches(keyframes: list[int], fps_value: float, duration_ms: int, held_ms: int) -> list[tuple[int, int]]:
    """The stretches of the video to decode, each from a keyframe to the last moment needed, in milliseconds.

    An index can leave a keyframe out: its stretch then starts at an earlier one. The first stretch starts at 0,
    whether the index has an entry for the first keyframe or not.
    """
    stretches: list[tuple[int, int]] = []
    for n in range(math.floor(duration_ms * fps_value / 1000) + 1):
        shown_ms = n * 1000 / fps_value
        before = bisect.bisect_right(keyframes, shown_ms - _ROUNDING_MS) - 1
        start = keyframes[before] if before > 0 else 0
        end = math.ceil(shown_ms) + _ROUNDING_MS + held_ms
        if stretches and start <= stretches[-1][1]:
            stretches[-1] = (stretches[-1][0], end)
        else:
            stretches.append((start, end))
    return stretches


def _drop_filter(stretches: list[tuple[int, int]]) -> str:
    """The bitstream filter that keeps only the packets of ``stretches``, plus every keyframe.

    A packet is kept up to its stretch's end by decode time: a frame's references are decoded before it, so they are
    kept too. After a skipped part, the frames shown before the stretch's keyframe are dropped: they refer to frames
    that were. ``noise`` drops a packet whose expression isn't zero, and with only ``drop`` set it leaves the bytes of
    every other packet alone. The last stretch has no end, so the video ends where it does in a full decode. A packet
    without a decode time counts as before everything and is kept.
    """

    def drops(first: int, last: int) -> str:
        if first == last:
            return f"lt(pts,{stretches[first][0]})" if first else "0"
        # Halved each time, so a film of a thousand stretches takes ten comparisons a packet.
        middle = (first + last) // 2
        return f"if(lte(dts,{stretches[middle][1]}),{drops(first, middle)},{drops(middle + 1, last)})"

    return f"noise=drop='not(key)*{drops(0, len(stretches) - 1)}'"


def _check_starts(source: BinaryIO, index: matroska.VideoIndex, entries: list[int]) -> None:
    """Make sure decoding can start at a sample of the index's ``entries``, whatever was skipped before them.

    An index entry needn't be a keyframe, and one that is needn't be a clean start: H.264 also marks pictures after
    which frames still refer to ones before them, or only come right over the next seconds.
    """
    if index.track.encoded:
        raise _DecodeWholeError("its video is stored compressed or encrypted")
    checked = min(_CHECKED_KEYFRAMES, len(entries))
    for i in range(checked):
        entry = entries[len(entries) * i // checked]
        frame = matroska.find_keyframe(source, index, entry)
        if frame is None or not _is_clean_start(source, *frame, index.track):
            raise _DecodeWholeError(f"decoding can't start at its keyframe at {index.times_ms[entry]:.0f} ms")


def _is_clean_start(source: BinaryIO, at: int, length: int, track: matroska.VideoTrack) -> bool:
    """Whether every frame shown after the one at ``at`` can be decoded from it on.

    In H.264 only an IDR picture promises that. FFmpeg's decoder isn't told of a skip, and from any other picture on it
    can give a frame another one's time, or an older picture, without a word. HEVC promises it for all its random
    access pictures: the frames that refer to earlier ones are shown before the keyframe, and the filter drops them.
    In the open kind (CRA) the pictures' numbers run on, though, and after a skip a new one can have the number of a
    frame still held. The decoder says so (``ffmpeg_exits.missed_references``), and the whole video is decoded.
    """
    source.seek(at)
    if track.codec == _VP9:
        first = source.read(1)[0]
        # Two marker bits, two of the profile (3 shifts the rest), "shows an earlier frame", "isn't a keyframe".
        return first & 0b1100_1100 == 0b1000_0000 and first & 0b0011_0000 != 0b0011_0000
    if track.codec not in (_AVC, _HEVC):
        return False
    size_bytes = (track.private[4 if track.codec == _AVC else 21] & 3) + 1
    end = at + length
    for _ in range(_MAX_UNITS):
        if at + size_bytes >= end:
            return False
        source.seek(at)
        head = source.read(size_bytes + 1)
        kind = head[size_bytes] & 0x1F if track.codec == _AVC else head[size_bytes] >> 1 & 0x3F
        if track.codec == _AVC and 1 <= kind <= 5:
            return kind == 5
        if track.codec == _HEVC and kind < 32:
            return 16 <= kind <= 21
        at += size_bytes + int.from_bytes(head[:size_bytes], "big")
    return False


def _check_times(video_file: str, ffmpeg_path: str | None) -> None:
    """Make sure FFmpeg gives the packets the times the index has: in milliseconds, in a file that starts at 0."""
    stdout = media_details.ffprobe_output(
        ["-select_streams", "V:0", "-show_entries", "format=start_time:stream=time_base", "-of", "json"],
        video_file,
        ffmpeg_path=ffmpeg_path,
        timeout_s=_CHECK_TIMEOUT_S,
        what_for="thumbnail-packets",
    )
    try:
        answer = json.loads(stdout or "{}")
        start_time, time_base = float(answer["format"]["start_time"]), answer["streams"][0]["time_base"]
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        raise _DecodeWholeError("ffprobe couldn't say when it starts") from exc
    if start_time != 0 or time_base != _MILLISECONDS:
        raise _DecodeWholeError(f"it starts at {start_time} s and counts in {time_base} s")


if __name__ == "__main__":
    try:
        _answer = asdict(_plan_from_file(*json.loads(sys.argv[1])))
    except Exception as exc:
        # Whatever is wrong with the index or a keyframe, the full decode doesn't need them.
        _answer = {"reason": str(exc) or type(exc).__name__}
    print(json.dumps(_answer))
