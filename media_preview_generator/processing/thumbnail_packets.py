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
from dataclasses import dataclass
from typing import Any

from loguru import logger

from ..media import matroska
from . import media_details
from .keyframes import container_format, video_duration_seconds

# Only Matroska, whose index lists the keyframes and whose times FFmpeg counts in whole milliseconds.
_CONTAINERS = frozenset({"Matroska", "WebM"})
# MediaInfo's names. In these three every frame shown after a keyframe can be decoded from that keyframe on.
_CODECS = frozenset({"AVC", "HEVC", "VP9"})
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

# Keyframes decoded on their own before a file is trusted, spread over the video, and the packets read at each: frames
# shown before their keyframe come right after it.
_CHECKED_KEYFRAMES = 12
_CHECKED_PACKETS = 4
_CHECK_TIMEOUT_S = 60

# What FFmpeg's H.264 and HEVC decoders print when a frame's reference is missing. The GPU decoders print them too:
# FFmpeg keeps the list of references for them.
_MISSING_REFERENCE_LINES = (
    "Could not find ref with POC",
    "Error constructing the frame RPS",
    "Missing reference picture",
    "reference picture missing during reorder",
    "mmco: unref short failure",
    "co located POCs unavailable",
)


@dataclass(frozen=True)
class PacketPlan:
    """The packets a video's thumbnails need.

    Attributes:
        packet_filter: The input bitstream filter that drops the others.
        share: How much of the video is still decoded, 0 to 1.
    """

    packet_filter: str
    share: float


def plan_packets(video_file: str, media_info: Any, *, fps_value: float, ffmpeg_path: str | None) -> PacketPlan | None:
    """Work out which packets the thumbnails of a file need.

    Args:
        video_file: The file.
        media_info: Its parsed MediaInfo. The caller knows its frame rate is steady (``has_steady_frame_rate``).
        fps_value: Thumbnails per second, exactly as the ``fps`` filter gets it: thumbnail *n* is at ``n / fps_value``.
        ffmpeg_path: The configured FFmpeg, whose ffprobe is used.

    Returns:
        The plan, or None when the whole video has to be decoded: another container or codec, no usable index, a
        keyframe that can't be decoded on its own, or little to leave out.
    """
    tracks = media_info.video_tracks
    duration_s = video_duration_seconds(media_info)
    if container_format(media_info) not in _CONTAINERS or len(tracks) != 1 or tracks[0].format not in _CODECS:
        return None
    if not duration_s:
        return None
    keyframes = _indexed_keyframes(video_file)
    if not keyframes:
        return None
    held_ms = math.ceil(_HELD_FRAMES * 1000 / float(tracks[0].frame_rate))
    duration_ms = math.ceil(duration_s * 1000)
    stretches = _needed_stretches(keyframes, fps_value, duration_ms, held_ms)
    # The last one runs to the end of the video.
    needed_ms = sum(end - start for start, end in stretches[:-1]) + max(0, duration_ms - stretches[-1][0])
    share = needed_ms / duration_ms
    if share > _MAX_SHARE:
        return None
    packet_filter = _drop_filter(stretches)
    if len(packet_filter) > _MAX_FILTER_CHARS:
        logger.debug("thumbnail-packets: {} stretches of '{}' are too many for one run", len(stretches), video_file)
        return None
    starts = [start for start, _ in stretches[1:]]
    if not _decode_alone(video_file, starts, may_lead=tracks[0].format != "AVC", ffmpeg_path=ffmpeg_path):
        return None
    return PacketPlan(packet_filter, share)


def missed_references(stderr_lines: list[str]) -> bool:
    """Whether a run's decoder missed a frame it needed, so some thumbnails may be damaged."""
    return any(said in line for line in stderr_lines for said in _MISSING_REFERENCE_LINES)


def _indexed_keyframes(video_file: str) -> list[int] | None:
    """When the file's index says its keyframes are shown, in milliseconds; None when it can't say."""
    try:
        with open(video_file, "rb") as source:
            index = matroska.read_video_index(source)
    except Exception as exc:
        # Whatever is wrong with the index, the full decode doesn't need it.
        logger.debug("thumbnail-packets: no index for '{}': {}: {}", video_file, type(exc).__name__, exc)
        return None
    return sorted({round(time_ms) for time_ms in index.times_ms}) if index else None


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


def _decode_alone(video_file: str, keyframes: list[int], *, may_lead: bool, ffmpeg_path: str | None) -> bool:
    """Whether a sample of ``keyframes`` can be decoded without the frames before them.

    An index entry needn't be a keyframe, and with intra refresh a frame marked as one is a predicted picture that only
    comes right over the next seconds: decoding from either would give damaged thumbnails. The times are compared too,
    which also covers a video that doesn't count in milliseconds or whose file doesn't start at 0.

    ``may_lead`` says whether frames shown before a keyframe may follow it in the file (an open GOP). They refer to
    frames before the keyframe, so after a skip they are dropped. FFmpeg's H.264 decoder then gives some of the later
    frames another one's time, and the thumbnail is a few frames off; HEVC's knows such frames and loses nothing.
    """
    checked = min(_CHECKED_KEYFRAMES, len(keyframes))
    sample = [keyframes[len(keyframes) * i // checked] for i in range(checked)]
    stdout = media_details.ffprobe_output(
        ["-skip_frame", "nokey", "-select_streams", "V:0"]
        + ["-read_intervals", ",".join(f"{time_ms / 1000:.3f}%+#{_CHECKED_PACKETS}" for time_ms in sample)]
        + ["-show_entries", "format=start_time:stream=time_base:packet=pts:frame=pts,key_frame,pict_type"]
        + ["-of", "json"],
        video_file,
        ffmpeg_path=ffmpeg_path,
        timeout_s=_CHECK_TIMEOUT_S,
        what_for="thumbnail-packets",
    )
    try:
        answer = json.loads(stdout or "{}")
        starts_at_zero = float(answer["format"]["start_time"]) == 0
        in_milliseconds = answer["streams"][0]["time_base"] == _MILLISECONDS
        # Packets and frames come in the order they were read and decoded.
        read = answer["packets_and_frames"]
        packets = [entry["pts"] for entry in read if entry["type"] == "packet"]
        decoded = {entry["pts"]: (entry["key_frame"], entry["pict_type"]) for entry in read if entry["type"] == "frame"}
    except (ValueError, KeyError, IndexError, TypeError) as exc:
        logger.debug("thumbnail-packets: no answer about '{}': {}: {}", video_file, type(exc).__name__, exc)
        return False
    alone = all(decoded.get(time_ms) == (1, "I") for time_ms in sample)
    leading, keyframe = False, 0
    for time_ms in packets:
        keyframe = time_ms if time_ms in sample else keyframe
        leading = leading or time_ms < keyframe
    if starts_at_zero and in_milliseconds and alone and (may_lead or not leading):
        return True
    logger.debug(
        "thumbnail-packets: '{}' can't be decoded from its keyframes alone (starts at 0: {}, milliseconds: {}, "
        "keyframes alone: {}, frames shown before their keyframe: {})",
        video_file,
        starts_at_zero,
        in_milliseconds,
        alone,
        leading,
    )
    return False
