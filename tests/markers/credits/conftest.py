"""What the real-ffmpeg and GPU tests of this folder need from their host, skipping once where it isn't there.

The device fixtures are session-scoped, so pytest sets them up before a module's clips: a host without the GPU skips
before it encodes anything.
"""

from __future__ import annotations

import pathlib
import shutil
import subprocess

import pytest

from tests.markers.credits.helpers import vaapi_node

FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"


@pytest.fixture(scope="session")
def ffmpeg() -> str:
    found = shutil.which("ffmpeg")
    if found is None:
        pytest.skip("no ffmpeg")
    return found


@pytest.fixture(scope="session")
def drawtext_font() -> str:
    if not pathlib.Path(FONT).is_file():
        pytest.skip("no DejaVuSans font for the credit roll")
    return FONT


@pytest.fixture(scope="session")
def cuda() -> None:
    if shutil.which("nvidia-smi") is None:
        pytest.skip("no NVIDIA GPU")


@pytest.fixture(scope="session")
def vaapi() -> tuple[str, str]:
    """A render node to decode on and its GPU type. Intel and AMD only: an NVIDIA-only host skips."""
    node = vaapi_node()
    if node is None:
        pytest.skip("no Intel or AMD render node")
    return node


def needs_encoder(ffmpeg: str, name: str) -> None:
    """Skip when this ffmpeg can't encode with ``name``."""
    listed = subprocess.run([ffmpeg, "-hide_banner", "-encoders"], capture_output=True, text=True, check=True).stdout
    if name not in listed:
        pytest.skip(f"no {name} encoder")
