"""Read a Matroska file's seek index: when its video's keyframes are shown, and where each one is in the file.

Only the headers and the index itself are read, a few small reads whatever the file's size; :func:`find_keyframe` reads
a few more for one entry. The file may be damaged, so every read is bounded.
"""

from __future__ import annotations

import os
from collections.abc import Iterator
from dataclasses import dataclass
from typing import BinaryIO

# Most bytes of a Cues element (the seek index of a long video is well under this) read into memory.
_MAX_INDEX_BYTES = 4 * 1024 * 1024
# The other elements read (SeekHead, Info, Tracks) are a few KiB; SeekHead is also expected this close to the start.
_MAX_HEADER_BYTES = 64 * 1024
# Top-level elements walked while looking for the SeekHead.
_MAX_TOP_LEVEL_ELEMENTS = 64
# Elements walked in one cluster while looking for a frame; a cluster is a few seconds of video, sound and subtitles.
_MAX_CLUSTER_ELEMENTS = 2000
# Most index entries held: over 20 days of video at one a second is damage, not a long film.
_MAX_ENTRIES = 200_000

# Matroska (EBML) element ids, marker bits included.
_EBML_HEADER = 0x1A45DFA3
_SEGMENT = 0x18538067
_SEEK_HEAD = 0x114D9B74
_SEEK = 0x4DBB
_SEEK_ID = 0x53AB
_SEEK_POSITION = 0x53AC
_INFO = 0x1549A966
_TIMESTAMP_SCALE = 0x2AD7B1
_TRACKS = 0x1654AE6B
_TRACK_ENTRY = 0xAE
_TRACK_TYPE = 0x83
_TRACK_NUMBER = 0xD7
_CODEC_ID = 0x86
_CODEC_PRIVATE = 0x63A2
_CONTENT_ENCODINGS = 0x6D80
_CLUSTER = 0x1F43B675
_CUES = 0x1C53BB6B
_CUE_POINT = 0xBB
_CUE_TIME = 0xB3
_CUE_TRACK_POSITIONS = 0xB7
_CUE_TRACK = 0xF7
_CUE_CLUSTER_POSITION = 0xF1
_CUE_RELATIVE_POSITION = 0xF0
_CLUSTER_TIMESTAMP = 0xE7
_SIMPLE_BLOCK = 0xA3
_BLOCK_GROUP = 0xA0
_BLOCK = 0xA1
_REFERENCE_BLOCK = 0xFB

# Bits of a block's flags: the frame needs no other one (a SimpleBlock only), and several frames share the block.
_KEYFRAME_FLAG = 0x80
_LACING_FLAGS = 0x06

_VIDEO_TRACK_TYPE = 1
# Matroska's TimestampScale default: cue times count in milliseconds.
_DEFAULT_TIMESTAMP_SCALE_NS = 1_000_000


class InvalidIndexError(Exception):
    """The file names a place for its seek index, and something else is there."""


@dataclass(frozen=True)
class VideoTrack:
    """The first video track.

    Attributes:
        number: What the file's blocks and index call it.
        codec: Its Matroska codec id (``V_MPEGH/ISO/HEVC``).
        private: The codec's set-up data.
        encoded: Its frames are stored compressed or encrypted on top of the codec.
    """

    number: int
    codec: str
    private: bytes
    encoded: bool


@dataclass(frozen=True)
class VideoIndex:
    """The seek index's entries for the first video track, in time order.

    Attributes:
        times_ms: When each entry's frame is shown.
        cluster_offsets: Where in the file the cluster holding it starts.
        block_offsets: Where in the cluster's content the frame's block starts; None where the index doesn't say.
        track: The track.
        scale_ns: The file's unit of time.
    """

    times_ms: list[float]
    cluster_offsets: list[int]
    block_offsets: list[int | None]
    track: VideoTrack
    scale_ns: int


def _id_bytes(element_id: int) -> bytes:
    return element_id.to_bytes(4, "big")


def _vint(data: bytes, at: int, *, element_id: bool = False) -> tuple[int, int]:
    first = data[at]
    length = 1
    while length <= 8 and not first & (1 << (8 - length)):
        length += 1
    if length > 8 or at + length > len(data):
        raise ValueError("Invalid EBML integer")
    value = int.from_bytes(data[at : at + length], "big")
    if not element_id:
        value &= (1 << (7 * length)) - 1
        if value == (1 << (7 * length)) - 1:
            raise ValueError("Unknown EBML size")
    return value, at + length


def _elements(data: bytes) -> Iterator[tuple[int, bytes]]:
    at = 0
    while at < len(data):
        element, start = _vint(data, at, element_id=True)
        size, start = _vint(data, start)
        end = start + size
        if end > len(data):
            raise ValueError("Incomplete EBML element")
        yield element, data[start:end]
        at = end


def _header(source: BinaryIO, offset: int) -> tuple[int, int, int]:
    """The element at ``offset``: its id, where its content starts and how long that is."""
    source.seek(offset)
    # An element's id is at most 4 bytes and its size at most 8.
    data = source.read(12)
    element, at = _vint(data, 0, element_id=True)
    length, at = _vint(data, at)
    return element, offset + at, length


def _payload(source: BinaryIO, offset: int, expected_id: int, limit: int) -> bytes:
    element, at, length = _header(source, offset)
    if element != expected_id or length > limit or at + length > os.fstat(source.fileno()).st_size:
        raise ValueError("Unsupported or incomplete index")
    source.seek(at)
    return source.read(length)


def _seek_head(source: BinaryIO, segment: int) -> dict[int, int]:
    """Where the file says its top-level elements are, by element id."""
    size = os.fstat(source.fileno()).st_size
    seeks: dict[int, int] = {}
    offset = segment
    for _ in range(_MAX_TOP_LEVEL_ELEMENTS):
        element, at, length = _header(source, offset)
        if element == _SEEK_HEAD:
            for eid, entry in _elements(_payload(source, offset, element, _MAX_HEADER_BYTES)):
                if eid == _SEEK:
                    fields = dict(_elements(entry))
                    position = int.from_bytes(fields[_SEEK_POSITION], "big")
                    seeks[int.from_bytes(fields[_SEEK_ID], "big")] = segment + position
        if element == _CLUSTER:
            break
        offset = at + length
        if offset >= size or offset - segment > _MAX_HEADER_BYTES:
            break
    return seeks


def _first_video_track(source: BinaryIO, tracks_at: int) -> VideoTrack | None:
    for eid, entry in _elements(_payload(source, tracks_at, _TRACKS, _MAX_HEADER_BYTES)):
        if eid == _TRACK_ENTRY:
            fields = dict(_elements(entry))
            if int.from_bytes(fields.get(_TRACK_TYPE, b""), "big") == _VIDEO_TRACK_TYPE:
                return VideoTrack(
                    number=int.from_bytes(fields[_TRACK_NUMBER], "big"),
                    codec=fields.get(_CODEC_ID, b"").rstrip(b"\0").decode("ascii", "replace"),
                    private=fields.get(_CODEC_PRIVATE, b""),
                    encoded=_CONTENT_ENCODINGS in fields,
                )
    return None


def is_cluster(source: BinaryIO, offset: int) -> bool:
    """Whether a cluster starts at ``offset``."""
    source.seek(offset)
    return source.read(4) == _id_bytes(_CLUSTER)


def read_video_index(source: BinaryIO) -> VideoIndex | None:
    """Read the seek index of an open Matroska or WebM file.

    Args:
        source: The file, just opened in binary.

    Returns:
        The first video track's entries, or None for another container, a file that names no index, or an index this
        can't use (no entry for the video, or entries out of order).

    Raises:
        InvalidIndexError: The file names a place for its index and something else is there.
        OSError: The file couldn't be read.
        ValueError, IndexError, KeyError, StopIteration: The headers or the index are damaged or too large.
    """
    if source.read(4) != _id_bytes(_EBML_HEADER):
        return None
    _, start, length = _header(source, 0)
    element, segment, _ = _header(source, start + length)
    if element != _SEGMENT:
        return None
    seeks = _seek_head(source, segment)
    cues_at = seeks.get(_CUES)
    if cues_at is None:
        return None
    source.seek(cues_at)
    if source.read(4) != _id_bytes(_CUES):
        raise InvalidIndexError("Matroska seek index points to invalid Cues data")
    scale = _DEFAULT_TIMESTAMP_SCALE_NS
    info_at = seeks.get(_INFO)
    if info_at is not None:
        info = dict(_elements(_payload(source, info_at, _INFO, _MAX_HEADER_BYTES)))
        if _TIMESTAMP_SCALE in info:
            scale = int.from_bytes(info[_TIMESTAMP_SCALE], "big")
    tracks_at = seeks.get(_TRACKS)
    if tracks_at is None or not scale:
        return None
    track = _first_video_track(source, tracks_at)
    if track is None:
        return None
    times: list[float] = []
    offsets: list[int] = []
    block_offsets: list[int | None] = []
    for eid, entry in _elements(_payload(source, cues_at, _CUES, _MAX_INDEX_BYTES)):
        if eid != _CUE_POINT:
            continue
        cue_fields = list(_elements(entry))
        time_ms = next(
            int.from_bytes(value, "big") * scale / 1_000_000 for key, value in cue_fields if key == _CUE_TIME
        )
        for key, value in cue_fields:
            if key == _CUE_TRACK_POSITIONS:
                position = dict(_elements(value))
                if int.from_bytes(position.get(_CUE_TRACK, b""), "big") == track.number:
                    times.append(time_ms)
                    offsets.append(segment + int.from_bytes(position[_CUE_CLUSTER_POSITION], "big"))
                    in_cluster = position.get(_CUE_RELATIVE_POSITION)
                    block_offsets.append(None if in_cluster is None else int.from_bytes(in_cluster, "big"))
        if len(times) > _MAX_ENTRIES:
            return None
    if not times or any(later < earlier for earlier, later in zip(times, times[1:], strict=False)):
        return None
    return VideoIndex(times, offsets, block_offsets, track, scale)


def find_keyframe(source: BinaryIO, index: VideoIndex, entry: int) -> tuple[int, int] | None:
    """Find the frame an index entry stands for.

    Args:
        source: The file, opened in binary.
        index: What :func:`read_video_index` read from it.
        entry: Which entry.

    Returns:
        Where the frame's bytes start in the file and how many there are. None when the entry's place holds no frame of
        the track shown at the entry's time, or one the file doesn't mark as a keyframe.

    Raises:
        OSError: The file couldn't be read.
        ValueError, IndexError: The cluster is damaged.
    """
    element, content, length = _header(source, index.cluster_offsets[entry])
    if element != _CLUSTER:
        return None
    end = content + length
    offset, cluster_time = content, None
    for _ in range(_MAX_CLUSTER_ELEMENTS):
        if offset >= end:
            return None
        element, at, length = _header(source, offset)
        offset = at + length
        if element == _CLUSTER_TIMESTAMP:
            source.seek(at)
            cluster_time = int.from_bytes(source.read(min(length, 8)), "big")
            in_cluster = index.block_offsets[entry]
            if in_cluster is not None:
                offset = content + in_cluster
        elif element in (_SIMPLE_BLOCK, _BLOCK_GROUP) and cluster_time is not None:
            block = (at, length, None) if element == _SIMPLE_BLOCK else _grouped_block(source, at, length)
            if block is None:
                continue
            frame = _read_block(source, *block)
            time_ms = (cluster_time + frame.time) * index.scale_ns / 1_000_000
            if frame.track == index.track.number and time_ms == index.times_ms[entry]:
                return (frame.at, frame.length) if frame.keyframe and not frame.laced else None
    return None


@dataclass(frozen=True)
class _Block:
    track: int
    time: int
    keyframe: bool
    laced: bool
    at: int
    length: int


def _grouped_block(source: BinaryIO, at: int, length: int) -> tuple[int, int, bool] | None:
    """The block of a BlockGroup: its place, its length and whether its frame needs no other one."""
    block, needs_others, end = None, False, at + length
    while at < end:
        element, content, size = _header(source, at)
        if element == _BLOCK:
            block = (content, size)
        needs_others = needs_others or element == _REFERENCE_BLOCK
        at = content + size
    return None if block is None else (*block, not needs_others)


def _read_block(source: BinaryIO, at: int, length: int, keyframe: bool | None) -> _Block:
    """Read a block's header; a SimpleBlock's flags say whether it is a keyframe (``keyframe`` is None)."""
    source.seek(at)
    data = source.read(min(length, 12))
    track, used = _vint(data, 0)
    time, flags = int.from_bytes(data[used : used + 2], "big", signed=True), data[used + 2]
    return _Block(
        track=track,
        time=time,
        keyframe=bool(flags & _KEYFRAME_FLAG) if keyframe is None else keyframe,
        laced=bool(flags & _LACING_FLAGS),
        at=at + used + 3,
        length=length - used - 3,
    )
