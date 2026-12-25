"""The real pinned model. Needs the file: ``MEDIA_PREVIEW_VOICE_MODEL`` (or the image's copy) must point at it."""

from __future__ import annotations

import os

import numpy as np
import pytest

from media_preview_generator.voice import detector
from tests.voice.conftest import skip_without_prerequisite

pytestmark = pytest.mark.integration


@pytest.fixture(scope="module")
def session():
    path = detector.model_path()
    if not os.path.isfile(path):
        skip_without_prerequisite(f"no voice activity model at {path}")
    return detector.load_session(path)


def _noise(seconds: float, seed: int = 0) -> np.ndarray:
    return (np.random.default_rng(seed).standard_normal(int(seconds * 8000)) * 0.1).astype(np.float32)


def test_real_model_silence_is_no_speech(session):
    assert detector.detect(np.zeros(8000 * 3, dtype=np.float32), 3, session=session) == [False] * 3


def test_state_carried_across_feed_chunks(session):
    audio = _noise(2)
    whole = detector.WindowProbabilities(session)
    whole.feed(audio)
    pieces = detector.WindowProbabilities(session)
    for start in range(0, len(audio), detector.WINDOW):
        pieces.feed(audio[start : start + detector.WINDOW])
    odd = detector.WindowProbabilities(session)
    for start in range(0, len(audio), 1000):
        odd.feed(audio[start : start + 1000])
    assert len(whole.probs()) == len(audio) // detector.WINDOW
    np.testing.assert_array_equal(whole.probs(), pieces.probs())
    np.testing.assert_array_equal(whole.probs(), odd.probs())


def test_single_thread_options(session):
    options = session.get_session_options()
    assert options.intra_op_num_threads == 1
    assert options.inter_op_num_threads == 1
    assert session.get_providers() == ["CPUExecutionProvider"]


def test_session_is_cached(session):
    assert detector.load_session(detector.model_path()) is session
