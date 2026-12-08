"""Speech detection the way Plex does it: Silero VAD v4 on 8 kHz mono audio, then Silero's own start and end rules.

Plex's output was reproduced exactly (second for second) by these rules, so none of the numbers here are free to tune:
512-sample windows, the LSTM state carried from window to window, speech from a probability of 0.5, ending once the
probability stays under 0.35 for a further 512 samples, no minimum length, no padding.

Imported only by the voice helper process and tests: never by the web app (it loads ONNX Runtime).
"""

from __future__ import annotations

import os
import threading
from collections.abc import Sequence
from typing import Any

import numpy as np
import onnxruntime as ort

from ..markers.credits.textdet import ModelError, verify_pinned

SAMPLE_RATE = 8000
WINDOW = 512
START = 0.5
END = 0.35
MIN_SILENCE_SAMPLES = 512

MODEL_ENV = "MEDIA_PREVIEW_VOICE_MODEL"
DEFAULT_MODEL_PATH = "/app/models/silero_vad_v4.onnx"
MODEL_SHA256 = "a35ebf52fd3ce5f1469b2a36158dba761bc47b973ea3382b3186ca15b1f5af28"
MODEL_SIZE = 1_807_522

_STATE_SHAPE = (2, 1, 64)
_session_lock = threading.Lock()
_sessions: dict[str, ort.InferenceSession] = {}


def speech_segments(probs: Sequence[float]) -> list[tuple[int, int]]:
    """Speech segments, as sample offsets, from one probability per full window.

    Args:
        probs: The speech probability of each consecutive 512-sample window.

    Returns:
        ``(start, end)`` sample offsets. A segment starts where the window that reached ``START`` starts, and ends at
        the end of the first window of the quiet stretch (below ``END``) once it has lasted ``MIN_SILENCE_SAMPLES``
        more samples. One still open at the end runs to the last full window.
    """
    segments: list[tuple[int, int]] = []
    speaking = False
    start = 0
    quiet_from = 0
    for i, prob in enumerate(probs):
        window_end = (i + 1) * WINDOW
        if prob >= START:
            quiet_from = 0
            if not speaking:
                speaking = True
                start = window_end - WINDOW
        elif prob < END and speaking:
            if quiet_from == 0:
                quiet_from = window_end
            if window_end - quiet_from >= MIN_SILENCE_SAMPLES:
                segments.append((start, quiet_from))
                speaking = False
                quiet_from = 0
    if speaking:
        segments.append((start, len(probs) * WINDOW))
    return segments


def speech_seconds(segments: Sequence[tuple[int, int]], n_seconds: int) -> list[bool]:
    """One flag per second: true when a segment, floored to whole seconds, covers it.

    Args:
        segments: Sample offsets from :func:`speech_segments`.
        n_seconds: How many seconds the result has; speech past it is dropped and missing audio is false.
    """
    bits = [False] * n_seconds
    for start, end in segments:
        first = start // SAMPLE_RATE
        last = min(end // SAMPLE_RATE, n_seconds)
        for second in range(first, last):
            bits[second] = True
    return bits


def model_path() -> str:
    """Where the model is: ``MEDIA_PREVIEW_VOICE_MODEL``, else the image's copy."""
    return os.environ.get(MODEL_ENV) or DEFAULT_MODEL_PATH


def load_session(path: str | None = None) -> ort.InferenceSession:
    """The model's ONNX Runtime session on one CPU thread, verified against the pin and cached per process.

    Args:
        path: The model file; :func:`model_path` by default.

    Raises:
        ModelError: The model is missing, unreadable or not the pinned file.
    """
    path = path or model_path()
    with _session_lock:
        session = _sessions.get(path)
        if session is None:
            verify_pinned(
                path,
                MODEL_SIZE,
                MODEL_SHA256,
                "voice activity",
                f"Set {MODEL_ENV} to point at it.",
            )
            opts = ort.SessionOptions()
            opts.log_severity_level = 4
            opts.intra_op_num_threads = 1
            opts.inter_op_num_threads = 1
            session = ort.InferenceSession(path, sess_options=opts, providers=["CPUExecutionProvider"])
            _sessions[path] = session
        return session


class WindowProbabilities:
    """Speech probability of each full 512-sample window, fed audio in pieces of any size.

    Args:
        session: The model's session (:func:`load_session`).
    """

    def __init__(self, session: Any) -> None:
        self._session = session
        self._pending = np.zeros(0, dtype=np.float32)
        self._h = np.zeros(_STATE_SHAPE, dtype=np.float32)
        self._c = np.zeros(_STATE_SHAPE, dtype=np.float32)
        self._probs: list[float] = []
        self._sr = np.array(SAMPLE_RATE, dtype=np.int64)

    @property
    def windows(self) -> int:
        """How many windows have been scored."""
        return len(self._probs)

    def feed(self, samples: np.ndarray) -> None:
        """Score every full window the audio so far makes up; a partial window waits for more audio."""
        data = (
            np.concatenate((self._pending, np.asarray(samples, dtype=np.float32)))
            if len(self._pending)
            else (np.asarray(samples, dtype=np.float32))
        )
        full = len(data) // WINDOW * WINDOW
        for offset in range(0, full, WINDOW):
            out, self._h, self._c = self._session.run(
                None,
                {"input": data[None, offset : offset + WINDOW], "sr": self._sr, "h": self._h, "c": self._c},
            )
            self._probs.append(float(out.reshape(-1)[0]))
        self._pending = data[full:].copy()

    def probs(self) -> np.ndarray:
        """The probabilities so far, one per window."""
        return np.asarray(self._probs, dtype=np.float32)


def detect(samples: np.ndarray, n_seconds: int, *, session: Any = None) -> list[bool]:
    """The per-second speech map of 8 kHz mono audio.

    Args:
        samples: Float samples in -1..1 at ``SAMPLE_RATE``.
        n_seconds: The length of the result (``blob.seconds_for`` of the file's duration).
        session: The model's session; loaded from :func:`model_path` by default.

    Raises:
        ModelError: There is no session and the model can't be loaded.
    """
    windows = WindowProbabilities(session or load_session())
    windows.feed(samples)
    return speech_seconds(speech_segments(windows.probs().tolist()), n_seconds)


__all__ = [
    "ModelError",
    "WindowProbabilities",
    "detect",
    "load_session",
    "model_path",
    "speech_seconds",
    "speech_segments",
]
