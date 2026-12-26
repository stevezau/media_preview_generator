"""Files, rows of text and scripted decodes shared by the credit detector tests."""

from __future__ import annotations

import os

import pytest

from media_preview_generator.markers.credits import (
    detector,
    frames,
)
from media_preview_generator.markers.store_rows import FileRecord

MOVIE = FileRecord(7, "/media/movies/Movie (2020)/Movie (2020).mkv", 100, 1, 6_000_000, None, True)


EPISODE = FileRecord(
    8, "/media/tv/Show/Season 01/Show - S01E01.mkv", 100, 1, 1_320_000, "/media/tv/Show/Season 01", False
)


STORY = [(5100.0 + 2 * i, 0, 120.0, ()) for i in range(300)]  # 5100–5698 s, bright, no text


# Two cards, one over the other, as a dark credit frame reads them; a lit frame reads none.
CARDS = ((40, 24, 128, 44), (41, 55, 130, 75))


ROLL = [(5700.0 + 2 * i, 2, 12.0, CARDS) for i in range(100)]  # 5700–5898 s, dark cards


FINE = [(float(t), 0, 120.0, ()) for t in range(5680, 5690)] + [(float(t), 2, 12.0, CARDS) for t in range(5690, 5702)]


def text(boxes: int) -> tuple:
    """Small text boxes, one over the other: a frame the larger reading recounts by its boxes, none tall enough for it
    to drop."""
    return tuple((40, 24 + 16 * n, 128, 32 + 16 * n) for n in range(boxes))


def count(planes):
    return [()] * len(planes)


class Decodes:
    """Each decode's answer in turn. Once they run out, a 640x360 read (scale 2) gets the answer of the 320x180 read in
    the same place, decode for decode: a file whose text reads the same at either size."""

    def __init__(self, *answers):
        self.answers = list(answers)
        self.calls: list[dict] = []
        self.given: list = []
        self.worker: list[dict] = []  # each decode's pause check and threads, kept apart from its window

    def __call__(self, path, **kwargs):
        self.worker.append(
            {key: kwargs.pop(key, None) for key in ("pause_check", "ffmpeg_threads", "progress_callback", "duration_s")}
        )
        self.calls.append({"path": path, **kwargs})
        if self.answers or kwargs.get("scale") != 2:
            answer = self.answers.pop(0)
        else:
            answer = self.given[sum(1 for call in self.calls[:-1] if call.get("scale") == 2)]
        self.given.append(answer)
        if isinstance(answer, BaseException):
            raise answer
        return answer


START_TIME_S = 1.4  # the container's own first timestamp, as ffprobe gives it


# The format an 8-bit 4:2:0 stream's GPU surfaces are downloaded in (frames.keyframe_thinning).
DOWNLOAD = "nv12"


class _Probes(list):
    """Every probe call's arguments; the start time probe answers ``START_TIME_S``, the packet probe ``thinning``."""

    thinning = frames.KeyframeThinning(None, False, DOWNLOAD)
    thinning_calls: list[dict]


@pytest.fixture
def probes(monkeypatch):
    calls = _Probes()
    calls.thinning_calls = []

    def probe(path, ffmpeg, **kwargs):
        calls.append({"path": path, "ffmpeg": ffmpeg, **kwargs})
        return START_TIME_S

    def keyframe_thinning(path, ffmpeg, **kwargs):
        calls.thinning_calls.append({"path": path, "ffmpeg": ffmpeg, **kwargs})
        return calls.thinning

    monkeypatch.setattr(detector.frames, "container_start_s", probe)
    monkeypatch.setattr(detector.frames, "keyframe_thinning", keyframe_thinning)
    return calls


def find(record: FileRecord = MOVIE, **arguments):
    """``detector.find_credits`` on ``record``'s path, length and kind, on the CPU with boxless text detection;
    ``arguments`` override or add to these."""
    common = {"duration_ms": record.duration_ms, "is_episode": not record.is_movie, "ffmpeg": "/ff",
              "detect_boxes": count, "gpu": None, "gpu_device_path": None}  # fmt: skip
    return detector.find_credits(record.canonical_path, **{**common, **arguments})


LONG_EPISODE_S = 2640  # 44 min: the 450 s tail starts at 2190 s, the last 25 % at 1980 s


class FileDecodes:
    """Every decode answered from one file's rows cut to the window asked for, ``[start_s, start_s + length_s)`` as
    ffmpeg's ``-t`` cuts it (to the end with no length). ``row(t, scale, keyframes_only)`` gives the frame at ``t``;
    without one it is lit story without text, then the roll from ``roll_from`` to the end. The file runs from
    ``first_s`` to ``duration_s``, a keyframe every ``keyframe_s`` except in ``no_keyframes`` (a ``[from, to)`` span,
    as in a long GOP), and a 1 fps frame every second. A keyframe pass over a window with no keyframe in it gives the
    first keyframe after the window, as ffmpeg does. Keyframe windows (by start) in ``timeouts`` run out of time, and in
    ``gpu_fails`` fail on the GPU."""

    def __init__(self, roll_from: float = 0.0, *, row=None, first_s: int = 0, duration_s: int = LONG_EPISODE_S,
                 keyframe_s: int = 2, no_keyframes: tuple[float, float] = (0.0, 0.0),
                 timeouts: tuple[float, ...] = (), gpu_fails: tuple[float, ...] = ()):  # fmt: skip
        self.roll_from, self.first_s, self.duration_s, self.keyframe_s = roll_from, first_s, duration_s, keyframe_s
        self.no_keyframes, self.timeouts, self.gpu_fails = no_keyframes, timeouts, gpu_fails
        self.row = row or self._roll_row
        self.calls: list[dict] = []
        self.worker: list[dict] = []  # each decode's pause check and threads, kept apart from its window
        self.on_decode = None  # called with each keyframe window's start and its pause check

    def _roll_row(self, t: float, scale: int = 1, keyframes_only: bool = True) -> tuple:
        if t < self.roll_from:
            return (t, 0, 120.0, ())
        # Placed only by the larger reading, so the text is new to it there and the roll rule reads it at both sizes.
        return (t, 3, 10.0, text(3) if scale > 1 else ())

    def __call__(self, path, *, start_s, length_s, keyframes_only, **kwargs):
        self.worker.append(
            {key: kwargs.pop(key, None) for key in ("pause_check", "ffmpeg_threads", "progress_callback", "duration_s")}
        )
        self.calls.append({"start_s": start_s, "length_s": length_s, "keyframes_only": keyframes_only, **kwargs})
        if keyframes_only and self.on_decode is not None:
            self.on_decode(start_s, self.worker[-1]["pause_check"])
        name = os.path.basename(path)
        if keyframes_only and start_s in self.timeouts:
            raise frames.DecodeTimeoutError(f"decoding {name} timed out")
        if keyframes_only and start_s in self.gpu_fails:
            raise frames.GpuDecodeError(f"ffmpeg exited 1 decoding {name} on the GPU")
        end_s = self.duration_s if length_s is None else start_s + length_s
        scale = kwargs.get("scale", 1)
        if not keyframes_only:
            times = (float(t) for t in range(self.first_s, self.duration_s) if start_s <= t < end_s)
            return [self.row(t, scale, False) for t in times]
        keyframes = [
            float(t) for t in range(self.first_s, self.duration_s, self.keyframe_s)
            if not self.no_keyframes[0] <= t < self.no_keyframes[1]
        ]  # fmt: skip
        inside = [t for t in keyframes if start_s <= t < end_s]
        after = [t for t in keyframes if t >= end_s][:1]
        return [self.row(t, scale, True) for t in (inside or after)]

    def passes(self) -> list[tuple[float, bool, int]]:
        """Every decode as (window start, keyframe pass, reading size)."""
        return [(c["start_s"], c["keyframes_only"], c["scale"]) for c in self.calls]

    def windows(self, *, keyframes_only: bool | None = None, scale: int = 1) -> list[tuple[float, float | None]]:
        """The windows decoded at ``scale`` (the 320x180 reading by default; 2 is the larger one after no answer)."""
        return [
            (c["start_s"], c["length_s"])
            for c in self.calls
            if keyframes_only in (None, c["keyframes_only"]) and c["scale"] == scale
        ]
