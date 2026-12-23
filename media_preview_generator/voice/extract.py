"""One audio track as 8 kHz mono PCM, the way Plex's transcoder extracts it for its own voice activity detection."""

from __future__ import annotations

import numpy as np

# Plex's filter. The stream is mapped by its index in the file (Plex's media_streams.index).
FILTER = "aresample=async=1:ochl='mono':rematrix_maxval=0.000000dB:first_pts=0:min_hard_comp=0.01:osr=8000"
BYTES_PER_SAMPLE = 3


def command(
    ffmpeg: str, path: str, stream_index: int, *, start_s: float = 0.0, length_s: float | None = None
) -> list[str]:
    """The ffmpeg command that writes one stream's 8 kHz mono audio to stdout as signed 24-bit little-endian PCM.

    Args:
        ffmpeg: The ffmpeg binary.
        path: The media file.
        stream_index: The stream's absolute index in the file.
        start_s: Where in the file the audio starts (0 for its beginning, as Plex reads it).
        length_s: How many seconds are read; None for the rest of the file.

    Raises:
        ValueError: ``stream_index`` isn't a non-negative integer.
    """
    if isinstance(stream_index, bool) or not isinstance(stream_index, int) or stream_index < 0:
        raise ValueError(f"stream index must be a non-negative integer, not {stream_index!r}")
    window = [] if start_s <= 0 else ["-ss", f"{start_s:.3f}"]
    if length_s is not None:
        window += ["-t", f"{length_s:.3f}"]
    return [
        ffmpeg,
        "-hide_banner",
        "-nostdin",
        "-v",
        "error",
        "-analyzeduration",
        "20000000",
        "-probesize",
        "20000000",
        # Plex decodes only the core of a DTS-HD track; the full decode differs on some seconds. Other codecs ignore it.
        "-core_only",
        "1",
        *window,
        "-i",
        path,
        "-filter_complex",
        f"[0:{stream_index}] {FILTER}[0]",
        "-map",
        "[0]",
        "-c:a",
        "pcm_s24le",
        "-f",
        "s24le",
        "pipe:1",
    ]


def s24le_to_float32(raw: bytes) -> np.ndarray:
    """Float samples (-1 to just under 1) from signed 24-bit little-endian PCM.

    It is the value a 24-bit FLAC decodes to, which is what Plex's detector reads.

    Args:
        raw: A whole number of 3-byte samples.

    Raises:
        ValueError: ``raw`` isn't a whole number of samples.
    """
    if len(raw) % BYTES_PER_SAMPLE:
        raise ValueError("s24le data must be a whole number of 3-byte samples")
    b = np.frombuffer(raw, dtype=np.uint8).reshape(-1, BYTES_PER_SAMPLE).astype(np.int32)
    value = b[:, 0] | (b[:, 1] << 8) | (b[:, 2] << 16)
    value = np.where(value >= 1 << 23, value - (1 << 24), value)
    return (value / float(1 << 23)).astype(np.float32)
