"""BIF (Base Index Frame) file reader.

Provides random-access reading of Roku BIF files used by Plex and Emby for video
preview thumbnails.  The write side lives in processing.bif_writer.generate_bif().

Layout:

    Header (64 bytes): magic (8) + version uint32 + image count uint32 + frame interval ms uint32 + reserved (44)
    Index: 8 bytes per image (timestamp uint32 + offset uint32), then an 8-byte terminator (0xffffffff + final offset)
    Image data: the JPEG files, concatenated

Plex reads ``{plex_config}/Media/localhost/{hash}/Indexes/index-sd.bif`` inside the item's ``.bundle`` folder
(see ``output/plex_bundle.py``).
"""

import os
import statistics
import struct
from dataclasses import dataclass, field
from typing import BinaryIO

BIF_MAGIC = bytes([0x89, 0x42, 0x49, 0x46, 0x0D, 0x0A, 0x1A, 0x0A])
_HEADER_SIZE = 64
_SENTINEL_TIMESTAMP = 0xFFFFFFFF
# Roku's spec: a timestamp multiplier of 0 in the header means 1000 ms.
_DEFAULT_MULTIPLIER_MS = 1000


@dataclass(frozen=True)
class BifMetadata:
    """Parsed BIF file header and index information.

    ``frame_interval_ms`` is the time between frames: the header's timestamp multiplier times the step between the
    index's timestamps (:func:`interval_from_index`). ``header_interval_ms`` is the header's own field as written:
    the frame-reuse check compares that, because a BIF this app wrote states its interval there, and one another
    writer made (width and quality unknown) must never pass for ours.
    """

    path: str
    version: int
    frame_count: int
    frame_interval_ms: int
    file_size: int
    created_at: float
    frame_offsets: list[int] = field(repr=False)
    frame_sizes: list[int] = field(repr=False)
    header_interval_ms: int = 0


@dataclass(frozen=True)
class BifIndex:
    """A BIF index that passed :func:`read_checked_index`."""

    interval_ms: int
    timestamps_ms: list[int]
    frame_offsets: list[int]
    frame_sizes: list[int]


def interval_from_index(multiplier_ms: int, timestamps: list[int]) -> int:
    """The time between a BIF's frames, from its header multiplier and index timestamps.

    Each index entry's timestamp counts in units of the header's multiplier (Roku's BIF spec), and a multiplier of 0
    means 1000 ms. This app writes the interval as the multiplier and 0, 1, 2… as timestamps; other writers leave the
    multiplier at 0 and count seconds (0, 2, 4…). Reading the header field alone made the second kind "0 s apart".

    Args:
        multiplier_ms: The header's timestamp multiplier (bytes 16-19).
        timestamps: The index table's timestamps, in order.

    Returns:
        Milliseconds between frames (the median step, so one odd entry doesn't skew it). With no two timestamps apart
        (a one-frame file) there is no step to read and the header's own field is the answer, 0 included.
    """
    unit = multiplier_ms or _DEFAULT_MULTIPLIER_MS
    steps = [b - a for a, b in zip(timestamps, timestamps[1:], strict=False) if b > a]
    if not steps:
        return multiplier_ms
    return int(round(statistics.median(steps) * unit))


def _read_uint32(f: BinaryIO, path: str) -> int:
    """Read one little-endian uint32, raising ValueError on a file that ends first."""
    data = f.read(4)
    if len(data) != 4:
        raise ValueError(f"Not a valid BIF file (truncated): {path}")
    return struct.unpack("<I", data)[0]


def _read_frame(f: BinaryIO, path: str, index: int, offset: int, size: int) -> bytes:
    """Read one frame's JPEG, raising ValueError when the file ends before it or the index gives it no bytes."""
    f.seek(offset)
    # read(-1) would return the rest of the file, so a size the index can't mean is never passed on.
    jpeg = f.read(size) if size > 0 else b""
    if not jpeg or len(jpeg) != size:
        raise ValueError(f"Not a valid BIF file (frame {index} is cut short): {path}")
    return jpeg


def read_checked_index(f: BinaryIO, path: str, file_size: int) -> BifIndex:
    """Parse a BIF's header and index, refusing any table its frames can't be trusted from.

    For code that copies frames out of a file. :func:`read_bif_metadata` stays tolerant, for showing and deleting
    previews other programs made.

    Args:
        f: The open file, at its start.
        path: Named in the error.
        file_size: The file's size.

    Returns:
        Each frame's time, offset and size.

    Raises:
        ValueError: Not a version 0 BIF, or the timestamps and offsets don't both rise, or a frame doesn't lie
            between the index and the end of the file, or the last one doesn't end there.
    """
    header = f.read(_HEADER_SIZE)
    if len(header) != _HEADER_SIZE or header[:8] != BIF_MAGIC:
        raise ValueError(f"Not a valid BIF file (bad magic): {path}")
    version, count, multiplier_ms = struct.unpack_from("<III", header, 8)
    table_size = (count + 1) * 8
    table_end = _HEADER_SIZE + table_size
    table = f.read(table_size) if version == 0 and table_end <= file_size else b""
    entries = list(struct.iter_unpack("<II", table)) if len(table) == table_size else []
    if (
        not entries
        or entries[-1] != (_SENTINEL_TIMESTAMP, file_size)
        or any(
            not table_end <= a[1] < b[1] <= file_size or (i < count - 1 and a[0] >= b[0])
            for i, (a, b) in enumerate(zip(entries, entries[1:], strict=False))
        )
    ):
        raise ValueError(f"Not a valid BIF file (bad index table): {path}")
    stamps = [stamp for stamp, _offset in entries[:-1]]
    return BifIndex(
        interval_ms=interval_from_index(multiplier_ms, stamps),
        timestamps_ms=[stamp * (multiplier_ms or _DEFAULT_MULTIPLIER_MS) for stamp in stamps],
        frame_offsets=[offset for _stamp, offset in entries[:-1]],
        frame_sizes=[b[1] - a[1] for a, b in zip(entries, entries[1:], strict=False)],
    )


def read_bif_metadata(path: str) -> BifMetadata:
    """Parse BIF header and index table without loading image data.

    Checks the header and the index only: a file cut short in its image data still reads here, so a damaged preview
    can be told apart and deleted. Reading one of its missing frames raises.

    Args:
        path: Absolute path to a .bif file.

    Returns:
        BifMetadata with frame count, interval, offsets, and sizes.

    Raises:
        FileNotFoundError: If the file does not exist.
        ValueError: If the header or index is not a valid BIF's, a truncated one included.

    """
    file_size = os.path.getsize(path)
    created_at = os.path.getmtime(path)

    with open(path, "rb") as f:
        magic = f.read(8)
        if magic != BIF_MAGIC:
            raise ValueError(f"Not a valid BIF file (bad magic): {path}")

        version = _read_uint32(f, path)
        frame_count = _read_uint32(f, path)
        multiplier_ms = _read_uint32(f, path)

        f.seek(_HEADER_SIZE)

        offsets: list[int] = []
        timestamps: list[int] = []
        for _ in range(frame_count):
            timestamps.append(_read_uint32(f, path))
            offsets.append(_read_uint32(f, path))

        sentinel_ts = _read_uint32(f, path)
        end_offset = _read_uint32(f, path)
        if sentinel_ts != _SENTINEL_TIMESTAMP:
            raise ValueError(f"Missing sentinel in BIF index table: {path}")

    all_offsets = offsets + [end_offset]
    sizes = [all_offsets[i + 1] - all_offsets[i] for i in range(len(offsets))]

    return BifMetadata(
        path=path,
        version=version,
        frame_count=frame_count,
        frame_interval_ms=interval_from_index(multiplier_ms, timestamps),
        file_size=file_size,
        created_at=created_at,
        frame_offsets=offsets,
        frame_sizes=sizes,
        header_interval_ms=multiplier_ms,
    )


def unpack_bif_to_jpegs(bif_path: str, out_dir: str) -> int:
    """Write every frame of ``bif_path`` as a numbered ``.jpg`` in ``out_dir``.

    Used by the multi-server dispatcher to reuse an existing fresh BIF from
    one publisher (typically Plex) when feeding a sibling publisher
    (typically Jellyfin trickplay) — instead of running FFmpeg again to
    re-extract the same frames, we round-trip the JPEGs that are already
    packed inside the BIF. The output filename pattern matches what
    ``generate_images`` would have produced (``00001.jpg``, ``00002.jpg``,
    …) so downstream code that walks ``out_dir`` doesn't need to know
    where the frames came from.

    Args:
        bif_path: Absolute path to a .bif file.
        out_dir: Destination directory. Must exist; caller's responsibility.

    Returns:
        Number of frames written. Zero when the BIF was empty (treated by
        the caller as a cache miss).

    Raises:
        FileNotFoundError: If the file does not exist.
        ValueError: If :func:`read_checked_index` refuses the file (nothing is written then), one cut short in its
            image data included.
    """
    file_size = os.path.getsize(bif_path)
    with open(bif_path, "rb") as f:
        index = read_checked_index(f, bif_path, file_size)
        for idx, (offset, size) in enumerate(zip(index.frame_offsets, index.frame_sizes, strict=True)):
            jpeg = _read_frame(f, bif_path, idx, offset, size)
            out_path = os.path.join(out_dir, f"{idx + 1:05d}.jpg")
            with open(out_path, "wb") as out:
                out.write(jpeg)

    return len(index.frame_offsets)


def read_bif_frame(path: str, index: int, metadata: BifMetadata | None = None) -> bytes:
    """Extract a single JPEG frame from a BIF file.

    Args:
        path: Absolute path to a .bif file.
        index: Zero-based frame index.
        metadata: Pre-parsed metadata (avoids re-reading the index table).

    Returns:
        Raw JPEG bytes for the requested frame.

    Raises:
        IndexError: If index is out of range.
        ValueError: If the file is not a valid BIF file, or ends before the end of this frame.

    """
    if metadata is None:
        metadata = read_bif_metadata(path)

    if index < 0 or index >= metadata.frame_count:
        raise IndexError(f"Frame index {index} out of range (0..{metadata.frame_count - 1})")

    with open(path, "rb") as f:
        return _read_frame(f, path, index, metadata.frame_offsets[index], metadata.frame_sizes[index])
