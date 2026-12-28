"""A real video whose frame size changes part-way, which makes FFmpeg rebuild its filter chain there."""

import itertools
import shutil
import subprocess
from pathlib import Path


def make_video_that_changes_size(path: Path, *, cuts_s: tuple[int, ...], luma: str) -> None:
    """Write a video from the first to the last of ``cuts_s`` that changes size at each one between.

    Args:
        path: The file to write.
        cuts_s: Seconds at which a part begins; the last one is the end of the video.
        luma: Brightness as an FFmpeg expression of ``T``, the seconds since the start of the whole video.
    """
    joined = b""
    for (start_s, end_s), size in zip(itertools.pairwise(cuts_s), itertools.cycle(("64x36", "128x72")), strict=False):
        part_luma = luma.replace("T", f"(T+{start_s})")
        done = subprocess.run(
            [shutil.which("ffmpeg"), "-nostdin", "-loglevel", "error", "-f", "lavfi",
             "-i", f"nullsrc=s={size}:r=25:d={end_s - start_s},geq=lum='{part_luma}':cb=128:cr=128",
             "-c:v", "mpeg2video", "-q:v", "2", "-bf", "0", "-muxdelay", "0", "-output_ts_offset", str(start_s),
             "-f", "mpegts", "-"],
            check=True,
            capture_output=True,
            timeout=60,
        )  # fmt: skip
        joined += done.stdout
    path.write_bytes(joined)
