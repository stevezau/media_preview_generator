"""Plex's voice activity blob: gzip (level 6, no timestamp) of ASCII ``0``/``1``, 25 characters per second."""

from __future__ import annotations

import gzip
import zlib
from collections.abc import Sequence

CHARS_PER_SECOND = 25
BLOB_TYPE = 8
LINKED_TYPE = "media_part"


def encode(bits: Sequence[bool]) -> bytes:
    """The blob for a per-second speech map, byte for byte what Plex writes.

    Args:
        bits: One flag per second, true when there is speech.

    Returns:
        The gzip bytes.
    """
    text = "".join(("1" if bit else "0") * CHARS_PER_SECOND for bit in bits)
    return gzip.compress(text.encode("ascii"), compresslevel=6, mtime=0)


def decode(data: bytes) -> list[bool]:
    """The per-second speech map in a blob.

    Raises:
        ValueError: Not gzip, a length that isn't a whole number of seconds, or characters other than 0 and 1.
    """
    try:
        text = gzip.decompress(data)
    except (OSError, EOFError, zlib.error) as exc:
        raise ValueError(f"not a gzip blob: {exc}") from exc
    if len(text) % CHARS_PER_SECOND:
        raise ValueError(f"blob length {len(text)} is not a multiple of {CHARS_PER_SECOND}")
    if text.translate(None, b"01"):
        raise ValueError("blob holds characters other than 0 or 1")
    return [text[i] == ord("1") for i in range(0, len(text), CHARS_PER_SECOND)]


def seconds_for(duration_ms: int) -> int:
    """How many seconds Plex's blob covers for a media item of ``duration_ms``."""
    return duration_ms // 1000
