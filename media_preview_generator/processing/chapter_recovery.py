"""Bounded seek-index checks and source-bound recovery for chapter thumbnails."""

from __future__ import annotations

import bisect
import io
import json
import subprocess
import sys
import threading
import time
from pathlib import Path
from typing import IO, TYPE_CHECKING, cast

from PIL import Image

from ..media import matroska
from ..output.bif_reader import read_checked_index
from ..output.journal import outputs_have_content
from ..output.plex_hash import (
    SourceFileChangedError,
    SourceFingerprint,
    calculate_plex_hash,
    get_source_fingerprint,
    same_source,
)

if TYPE_CHECKING:
    from collections.abc import Callable

    from ..servers.plex_chapters import Chapter
    from .chapters import ChapterPlan

# The width of every chapter image, seeked or recovered.
CHAPTER_IMAGE_WIDTH = 1280

# Clusters probed, one disk seek each.
_MAX_PROBED_CLUSTERS = 256
# The preview file may be damaged, so what is read from it is bounded. Over 20 days of frames at one a second is damage.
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


def _inspect_index(path: str, expected: SourceFingerprint, starts: list[int]) -> str | None:
    """Inspect only bounded headers/index bytes; uncertain formats are not corruption."""
    if not same_source(get_source_fingerprint(path), expected):
        raise SourceFileChangedError("Source changed during seek-index inspection")
    result = None
    with open(path, "rb") as source:
        try:
            index = matroska.read_video_index(source)
        except matroska.InvalidIndexError as exc:
            result = str(exc)
        else:
            if index is None:
                return None
            offsets = {
                index.cluster_offsets[max(0, bisect.bisect_right(index.times_ms, stamp) - 1)] for stamp in starts
            }
            if len(offsets) > _MAX_PROBED_CLUSTERS:
                return None
            if not all(matroska.is_cluster(source, offset) for offset in offsets):
                result = "Matroska seek index points to invalid video Cluster data"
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
    from .ffmpeg_exits import CancellationError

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
            frames = read_checked_index(stream, str(bif), before[2])
            count = len(frames.frame_offsets)
            if not 0 < count <= _MAX_FRAMES:
                return None
            index = bisect.bisect_left(frames.timestamps_ms, chapter.start_ms)
            if index >= count:
                return None
            timestamp = frames.timestamps_ms[index]
            # In an evenly spaced preview the next frame is at most one interval away; farther means a hole.
            if timestamp >= chapter.end_ms or timestamp - chapter.start_ms > frames.interval_ms:
                return None
            length = frames.frame_sizes[index]
            if length > _MAX_JPEG_BYTES:
                return None
            stream.seek(frames.frame_offsets[index])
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
