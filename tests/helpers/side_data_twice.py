"""A video FFmpeg refuses as it is: its 3D layout is in the container and in the stream (``side_data_twice_fix``)."""

import shutil
import subprocess
from pathlib import Path

import pytest


def make_3d_h264_mkv(path: Path, *, seconds: int = 60) -> None:
    """5 frames a second, a keyframe every 2 s, open GOP. Skips the test without libx264."""
    made = subprocess.run(
        [shutil.which("ffmpeg"), "-nostdin", "-loglevel", "error",
         "-f", "lavfi", "-i", f"testsrc=d={seconds}:s=64x36:r=5",
         "-c:v", "libx264", "-x264-params", "keyint=10:open-gop=1:frame-packing=3",
         "-metadata:s:v:0", "stereo_mode=left_right", str(path)],
        capture_output=True,
        timeout=60,
    )  # fmt: skip
    if made.returncode != 0:
        pytest.skip("needs ffmpeg with libx264")
