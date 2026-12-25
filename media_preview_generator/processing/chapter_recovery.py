"""Bounded seek-index checks and source-bound recovery for chapter thumbnails."""

from __future__ import annotations

import bisect
import io
import json
import os
import struct
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import IO, TYPE_CHECKING, cast

from PIL import Image

from ..bif_reader import BIF_MAGIC, interval_from_index
from ..output.journal import outputs_have_content
from ..output.plex_hash import (
    SourceFileChangedError,
    SourceFingerprint,
    calculate_plex_hash,
    get_source_fingerprint,
    same_source,
)

if TYPE_CHECKING:
    from collections.abc import Callable, Iterator

    from ..servers.plex_chapters import Chapter
    from .chapters import ChapterPlan

# The width of every chapter image, seeked or recovered.
CHAPTER_IMAGE_WIDTH = 1280

# The source file and the preview file may be damaged, so everything read from either is bounded.
# Most bytes of a Cues element (the seek index of a long video is well under this) read into memory.
_MAX_INDEX_BYTES = 4 * 1024 * 1024
# The other elements read (SeekHead, Info, Tracks) are a few KiB; SeekHead is also expected this close to the start.
_MAX_HEADER_BYTES = 64 * 1024
# Top-level elements walked while looking for the SeekHead.
_MAX_TOP_LEVEL_ELEMENTS = 64
# Clusters probed, one disk seek each.
_MAX_PROBED_CLUSTERS = 256
# Most seek points or preview frames held: over 20 days of video at one a second is damage, not a long film.
_MAX_FRAMES = 200_000
_MAX_JPEG_BYTES = 8 * 1024 * 1024
# A frame or its upscaled copy above these would cost far more memory than any video frame.
_MAX_IMAGE_PIXELS = 16_000_000
_MAX_IMAGE_HEIGHT = 8192

# The inspection runs in a child process so that a read stuck on a dead mount can be given up on.
_INSPECT_TIMEOUT_S = 5.0
_INSPECT_POLL_S = 0.02
# The request travels as one command-line argument, which Linux caps at 128 KiB.
_MAX_REQUEST_STARTS = 4096
_MAX_REQUEST_BYTES = 100_000
# The child prints one short sentence or ``null``.
_MAX_REPLY_BYTES = 4096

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
_CLUSTER = 0x1F43B675
_CUES = 0x1C53BB6B
_CUE_POINT = 0xBB
_CUE_TIME = 0xB3
_CUE_TRACK_POSITIONS = 0xB7
_CUE_TRACK = 0xF7
_CUE_CLUSTER_POSITION = 0xF1

_VIDEO_TRACK_TYPE = 1
# Matroska's TimestampScale default: cue times count in milliseconds.
_DEFAULT_TIMESTAMP_SCALE_NS = 1_000_000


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


def _inspect_index(path: str, expected: SourceFingerprint, starts: list[int]) -> str | None:
    """Inspect only bounded headers/index bytes; uncertain formats are not corruption."""
    if not same_source(get_source_fingerprint(path), expected):
        raise SourceFileChangedError("Source changed during seek-index inspection")
    result = None
    with open(path, "rb") as source:
        size = os.fstat(source.fileno()).st_size

        def header(offset: int) -> tuple[int, int, int]:
            source.seek(offset)
            # An element's id is at most 4 bytes and its size at most 8.
            data = source.read(12)
            element, at = _vint(data, 0, element_id=True)
            length, at = _vint(data, at)
            return element, offset + at, length

        def payload(offset: int, expected_id: int, limit: int) -> bytes:
            element, at, length = header(offset)
            if element != expected_id or length > limit or at + length > size:
                raise ValueError("Unsupported or incomplete index")
            source.seek(at)
            return source.read(length)

        first, start, length = header(0)
        if first != _EBML_HEADER:
            return None
        element, segment, _ = header(start + length)
        if element != _SEGMENT:
            return None
        offset = segment
        seeks: dict[int, int] = {}
        for _ in range(_MAX_TOP_LEVEL_ELEMENTS):
            element, at, length = header(offset)
            if element == _SEEK_HEAD:
                for eid, entry in _elements(payload(offset, element, _MAX_HEADER_BYTES)):
                    if eid == _SEEK:
                        fields = dict(_elements(entry))
                        seeks[int.from_bytes(fields[_SEEK_ID], "big")] = segment + int.from_bytes(
                            fields[_SEEK_POSITION], "big"
                        )
            if element == _CLUSTER:
                break
            offset = at + length
            if offset >= size or offset - segment > _MAX_HEADER_BYTES:
                break
        cues_at = seeks.get(_CUES)
        if cues_at is None:
            return None
        source.seek(cues_at)
        if source.read(4) != _id_bytes(_CUES):
            result = "Matroska seek index points to invalid Cues data"
        else:
            scale = _DEFAULT_TIMESTAMP_SCALE_NS
            info_at = seeks.get(_INFO)
            if info_at is not None:
                info = dict(_elements(payload(info_at, _INFO, _MAX_HEADER_BYTES)))
                if _TIMESTAMP_SCALE in info:
                    scale = int.from_bytes(info[_TIMESTAMP_SCALE], "big")
            tracks_at = seeks.get(_TRACKS)
            if tracks_at is None or not scale:
                return None
            video_track = None
            for eid, entry in _elements(payload(tracks_at, _TRACKS, _MAX_HEADER_BYTES)):
                if eid == _TRACK_ENTRY:
                    fields = dict(_elements(entry))
                    if int.from_bytes(fields.get(_TRACK_TYPE, b""), "big") == _VIDEO_TRACK_TYPE:
                        video_track = int.from_bytes(fields[_TRACK_NUMBER], "big")
                        break
            points = []
            for eid, entry in _elements(payload(cues_at, _CUES, _MAX_INDEX_BYTES)):
                if eid != _CUE_POINT:
                    continue
                cue_fields = list(_elements(entry))
                timestamp = next(
                    int.from_bytes(value, "big") * scale / 1_000_000 for key, value in cue_fields if key == _CUE_TIME
                )
                for key, value in cue_fields:
                    if key == _CUE_TRACK_POSITIONS:
                        position = dict(_elements(value))
                        if int.from_bytes(position.get(_CUE_TRACK, b""), "big") == video_track:
                            points.append((timestamp, segment + int.from_bytes(position[_CUE_CLUSTER_POSITION], "big")))
                if len(points) > _MAX_FRAMES:
                    return None
            if not points or any(b[0] < a[0] for a, b in zip(points, points[1:], strict=False)):
                return None
            timestamps = [point[0] for point in points]
            offsets = {points[max(0, bisect.bisect_right(timestamps, stamp) - 1)][1] for stamp in starts}
            if len(offsets) > _MAX_PROBED_CLUSTERS:
                return None
            for offset in offsets:
                source.seek(offset)
                if source.read(4) != _id_bytes(_CLUSTER):
                    result = "Matroska seek index points to invalid video Cluster data"
                    break
    if not same_source(get_source_fingerprint(path), expected):
        raise SourceFileChangedError("Source changed during seek-index inspection")
    return result


def inspect_seek_index(
    path: str,
    expected_fingerprint: SourceFingerprint,
    chapter_starts_ms: list[int],
    *,
    cancel_check: Callable[[], bool] | None = None,
    pause_check: Callable[[], bool] | None = None,
) -> str | None:
    """Check an index in a disposable process; a timeout proves nothing.

    Args:
        path: Current local source.
        expected_fingerprint: Source identity captured by chapter planning.
        chapter_starts_ms: Missing chapter timestamps whose seek targets matter.
        cancel_check: Cooperative job cancellation callback.
        pause_check: Cooperative job pause callback.

    Returns:
        A proven structural defect, or None for a valid or unclassified index.
    """
    from .generator import CancellationError

    if not same_source(get_source_fingerprint(path), expected_fingerprint):
        raise SourceFileChangedError("Source changed during seek-index inspection")
    if cancel_check and cancel_check():
        raise CancellationError("Chapter inspection cancelled")
    request = json.dumps([path, expected_fingerprint, chapter_starts_ms[:_MAX_REQUEST_STARTS]])
    if len(request.encode()) > _MAX_REQUEST_BYTES:
        return None
    proc = subprocess.Popen(
        [sys.executable, "-m", __name__, request],
        stdin=subprocess.DEVNULL,
        stdout=subprocess.PIPE,
        stderr=subprocess.DEVNULL,
    )
    try:
        deadline = time.monotonic() + _INSPECT_TIMEOUT_S
        while proc.poll() is None:
            if cancel_check and cancel_check():
                raise CancellationError("Chapter inspection cancelled")
            if pause_check and pause_check():
                return None
            if time.monotonic() >= deadline:
                return None
            time.sleep(_INSPECT_POLL_S)
        result = json.loads(cast(IO[bytes], proc.stdout).read(_MAX_REPLY_BYTES)) if proc.returncode == 0 else None
        if not same_source(get_source_fingerprint(path), expected_fingerprint):
            raise SourceFileChangedError("Source changed during seek-index inspection")
        return result if isinstance(result, str) else None
    except SourceFileChangedError:
        raise
    except (OSError, ValueError):
        return None
    finally:
        if proc.poll() is None:
            proc.kill()
        try:
            proc.wait(timeout=1)
        except subprocess.TimeoutExpired:
            threading.Thread(target=proc.wait, name=f"chapter-inspect-reap-{proc.pid}", daemon=True).start()
        if proc.stdout:
            proc.stdout.close()


def recover_bif_frame(plan: ChapterPlan, chapter: Chapter, output: Path) -> dict | None:
    """Recover only an in-chapter JPEG from a bundle BIF named by this exact source's content hash.

    Returns:
        Explicit original resolution/timestamp provenance, or None if no safe frame exists.
    """
    bif = plan.folder.parent / "Indexes" / "index-sd.bif"
    if not same_source(get_source_fingerprint(plan.canonical_path), plan.source_fingerprint):
        raise SourceFileChangedError("Source changed during chapter recovery")
    if plan.target is None or not outputs_have_content([bif]):
        return None
    try:
        # The bundle path is a hash of the content; Plex's stored hash can be stale after a same-size replacement.
        if calculate_plex_hash(plan.canonical_path, fingerprint=plan.source_fingerprint) != plan.target.bundle_hash:
            return None
        before = get_source_fingerprint(bif)
        with bif.open("rb") as stream:
            header = stream.read(64)
            if len(header) != 64 or header[:8] != BIF_MAGIC:
                return None
            version, count, multiplier = struct.unpack_from("<III", header, 8)
            table_end = 64 + (count + 1) * 8
            if version != 0 or not 0 < count <= _MAX_FRAMES or table_end > before[2]:
                return None
            table = stream.read((count + 1) * 8)
            if len(table) != (count + 1) * 8:
                return None
            entries = list(struct.iter_unpack("<II", table))
            if entries[-1][0] != 0xFFFFFFFF or entries[-1][1] != before[2]:
                return None
            if any(
                not table_end <= a[1] < b[1] <= before[2] or (i < count - 1 and a[0] >= b[0])
                for i, (a, b) in enumerate(zip(entries, entries[1:], strict=False))
            ):
                return None
            stamps = [entry[0] for entry in entries[:-1]]
            # The multiplier of 0 means 1000 ms (Roku's BIF spec).
            timestamps = [stamp * (multiplier or 1000) for stamp in stamps]
            interval_ms = interval_from_index(multiplier, stamps)
            index = bisect.bisect_left(timestamps, chapter.start_ms)
            if index >= count:
                return None
            timestamp = timestamps[index]
            # In an evenly spaced preview the next frame is at most one interval away; farther means a hole.
            if timestamp >= chapter.end_ms or timestamp - chapter.start_ms > interval_ms:
                return None
            offset = entries[index][1]
            length = entries[index + 1][1] - offset
            if length > _MAX_JPEG_BYTES:
                return None
            stream.seek(offset)
            data = stream.read(length)
            with Image.open(io.BytesIO(data)) as image:
                if image.format != "JPEG" or image.width * image.height > _MAX_IMAGE_PIXELS:
                    return None
                image.load()
                dimensions = [image.width, image.height]
                height = max(2, round(image.height * CHAPTER_IMAGE_WIDTH / image.width / 2) * 2)
                if height > _MAX_IMAGE_HEIGHT or CHAPTER_IMAGE_WIDTH * height > _MAX_IMAGE_PIXELS:
                    return None
                image.convert("RGB").resize((CHAPTER_IMAGE_WIDTH, height), Image.Resampling.LANCZOS).save(
                    output, "JPEG", quality=90
                )
        if get_source_fingerprint(bif) != before:
            output.unlink(missing_ok=True)
            return None
        if not same_source(get_source_fingerprint(plan.canonical_path), plan.source_fingerprint):
            raise SourceFileChangedError("Source changed during chapter recovery")
        return {"source": "bif", "timestamp_ms": timestamp, "original_dimensions": dimensions}
    except SourceFileChangedError:
        raise
    except (OSError, ValueError, Image.DecompressionBombError):
        return None


if __name__ == "__main__":
    try:
        _path, _expected, _starts = json.loads(sys.argv[1])
        _result = _inspect_index(_path, tuple(_expected), _starts)
    except (OSError, ValueError, KeyError, IndexError, StopIteration):
        _result = None
    print(json.dumps(_result))
