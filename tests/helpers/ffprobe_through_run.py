"""A seam for tests that answer ffprobe by mocking ``subprocess.run`` while ``subprocess.Popen`` plays FFmpeg.

The generator runs ffprobe with its own ``Popen`` so a stuck one can be left behind (``test_generator_ffprobe.py``
covers that); such a test would hand it the fake FFmpeg.
"""

from __future__ import annotations

import subprocess

import pytest


def _through_run(args: list[str], video_file: str, **_: object) -> str | None:
    result = subprocess.run(["ffprobe", "-v", "error", *args, video_file], capture_output=True, text=True, check=False)
    return result.stdout if result.returncode == 0 else None


@pytest.fixture
def ffprobe_through_run(monkeypatch: pytest.MonkeyPatch) -> None:
    """Every ffprobe of the preview generator goes through ``subprocess.run``."""
    monkeypatch.setattr("media_preview_generator.processing.media_details.ffprobe_output", _through_run)
