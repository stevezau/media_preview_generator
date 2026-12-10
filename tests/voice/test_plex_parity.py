"""The app's speech map of a real clip equals Plex Media Server's own, second for second (needs the model and ffmpeg)."""

from __future__ import annotations

import json
import os
import shutil
from pathlib import Path

import pytest

from media_preview_generator.voice import analyze, detector
from media_preview_generator.voice import blob as voice_blob

pytestmark = pytest.mark.integration

FIXTURES = Path(__file__).resolve().parents[1] / "fixtures" / "voice"
CLIP = FIXTURES / "speech_clip.mkv"
PLEX_ANSWER = FIXTURES / "speech_clip_plex.json"
SECONDS = 49


def _seconds(clock: str) -> int:
    minutes, seconds = clock.split(":")
    return int(minutes) * 60 + int(seconds)


def _plex_bits() -> list[bool]:
    segments = json.loads(PLEX_ANSWER.read_text())["timestamps"]
    spans = [(_seconds(s["start"]), _seconds(s["end"])) for s in segments]
    return [any(start <= second < end for start, end in spans) for second in range(SECONDS)]


@pytest.fixture(scope="module")
def ffmpeg() -> str:
    path = detector.model_path()
    if not os.path.isfile(path):
        pytest.skip(f"no voice activity model at {path}")
    found = shutil.which("ffmpeg")
    if not found:
        pytest.skip("ffmpeg not installed")
    return found


def test_speech_map_equals_plex_for_every_second(ffmpeg):
    bits = analyze.run(ffmpeg, str(CLIP), 0, SECONDS, nice_level=0)
    expected = _plex_bits()
    assert any(expected) and not all(expected)
    assert bits == expected, [second for second in range(SECONDS) if bits[second] != expected[second]]


def test_blob_of_the_map_decodes_back_to_it(ffmpeg):
    bits = analyze.run(ffmpeg, str(CLIP), 0, SECONDS, nice_level=0)
    assert voice_blob.decode(voice_blob.encode(bits)) == bits == _plex_bits()
