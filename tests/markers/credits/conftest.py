"""Fixtures of this folder: a fake onnxruntime session, and what the real-ffmpeg and GPU tests need from their host,
skipping once where it isn't there.

The device fixtures are session-scoped, so pytest sets them up before a module's clips: a host without the GPU skips
before it encodes anything.
"""

from __future__ import annotations

import pathlib
import shutil
import subprocess
import types

import pytest

from tests.markers.credits.helpers import vaapi_node

FONT = "/usr/share/fonts/truetype/dejavu/DejaVuSans.ttf"


@pytest.fixture
def fake_ort(monkeypatch):
    """Records the sessions textdet builds, after a detection model check that always passes."""
    # Here, not at the top: only the model tests need onnxruntime and OpenCV.
    from media_preview_generator.markers.credits import textdet

    record = types.SimpleNamespace(verified=[], sessions=[], providers=["CPUExecutionProvider"])

    class Session:
        def __init__(self, path, sess_options=None, providers=None):
            record.sessions.append(types.SimpleNamespace(path=path, options=sess_options, providers=providers))

        def get_providers(self):
            return list(record.providers)

    monkeypatch.setattr(textdet, "verify_model", record.verified.append)
    monkeypatch.setattr(textdet.ort, "InferenceSession", Session)
    return record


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
