"""Shared builders for the season audio tests: planted fingerprints, an ``Audio`` that fakes ffmpeg and ffprobe, and
the matcher helpers the guard and opening tests share."""

from __future__ import annotations

import os
import re
import zlib
from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from pathlib import Path
from unittest.mock import patch

import numpy as np

from media_preview_generator.marker_types import FileIdentity, Source
from media_preview_generator.markers.audio import POINT_S, fingerprint, season, season_matching, season_members
from media_preview_generator.markers.audio.matcher import (
    Hit,
    IntroSegment,
    Run,
    file_hits,
    intro_candidates,
    meets_quorum,
    pair_runs,
)
from media_preview_generator.markers.store import MarkerStore
from media_preview_generator.markers.store_rows import FileRecord
from media_preview_generator.media.ffprobe import MediaProbe

DUR = 1_321_472
# Why an intro only IntroDB answered for is left undecided (``decide_sources._lone_answer_reason``).
IDB_ALONE = "only IntroDB has the intro; an online answer needs a check against the file"
N_POINTS = int(fingerprint.window_s(DUR) / POINT_S)
INTRO = np.random.default_rng(42).integers(0, 2**32, size=240, dtype=np.uint64).astype("<u4")
OFFSETS = {
    "S01E01": 300,
    "S01E02": 520,
    "S01E03": 710,
    "S01E04": 90,
    "S01E05": 600,
    "S02E01": 400,
    "S02E02": 900,
    "S02E03": 150,
    "S02E04": 95,
    "S02E05": 610,
    "S02E06": 410,
    "S02E07": 880,
    "S02E08": 160,
}
SEASON_RAW = {"sources": [{"id": "theintrodb", "enabled": False}], "detect": {"intro": True, "credits": False}}
SIL = season_matching.SILENCE_POINT


def fake_points(path: str) -> np.ndarray:
    key = re.search(r"S\d\dE\d\d", path).group(0)
    rng = np.random.default_rng(zlib.crc32(key.encode()))
    body = rng.integers(0, 2**32, size=N_POINTS, dtype=np.uint64).astype("<u4")
    body[OFFSETS[key] : OFFSETS[key] + 240] = INTRO
    return body


def planted_ms(path: str) -> tuple[int, int]:
    at = OFFSETS[re.search(r"S\d\dE\d\d", path).group(0)]
    return round(at * POINT_S * 1000), round((at + 239) * POINT_S * 1000)


def noise(seed: int, size: int) -> np.ndarray:
    return np.random.default_rng(seed).integers(0, 2**32, size=size, dtype=np.uint64).astype("<u4")


EARLY_OFFSETS = {"S01E01": 80, "S01E02": 100, "S01E03": 120, "S01E04": 110, "S02E01": 90}  # 9.9-14.9 s: all checked


def early_points(path: str) -> np.ndarray:
    key = re.search(r"S\d\dE\d\d", path).group(0)
    body = noise(zlib.crc32(key.encode()), N_POINTS)
    body[EARLY_OFFSETS[key] : EARLY_OFFSETS[key] + 240] = INTRO
    return body


class Audio:
    """Patches ffmpeg (fingerprints), ffprobe of other episodes, the chromaprint check and the end-picture decode (every
    pair of pictures alike unless ``share`` says otherwise, and sharing no card before the end unless ``cards`` does),
    and the reading of a short opening's frames (no words on them unless ``words(path)`` gives some).

    ``rates`` gives files a video frame rate (the rest have none); ``retimed(path, retime)`` is a file's fingerprint
    with its audio retimed to another speed, and ``fail_retimed`` the files whose retimed fingerprint ffmpeg fails on.
    """

    def __init__(self, fail: set[str] | None = None, points=fake_points, share=lambda *_args: 1.0, rates=None,
                 retimed=None, fail_retimed: set[str] | None = None, cards=lambda *_args: (),
                 words=lambda _path: [], pictures=lambda *_args: [], stretch_points=None,
                 fail_stretches: set[str] | None = None):  # fmt: skip
        self.computed: list[str] = []
        self.retimes: list[tuple[str, float]] = []
        self.stretches: list[tuple[str, tuple[float, float]]] = []  # each stretch fingerprinted on its own
        self.fail_stretches = fail_stretches or set()
        self.duration_ms = DUR  # what ffprobe says of other episodes
        # A file's whole sound, a stretch of which is what fingerprinting that stretch gives.
        self.stretch_points = stretch_points or points
        self.fail = fail or set()
        self.fail_retimed = fail_retimed or set()
        self.points = points
        self.retimed = retimed
        self.rates = rates or {}
        self.share = share
        self.cards = cards
        self.words = words
        self.pictures = pictures
        self.decoded: list[tuple[str, float, float, bool]] = []  # each stretch of pictures read, and if another file's
        self.read: list[tuple[str, float, dict]] = []  # each opening whose frames were read, to where, and how
        self.compared: list[tuple] = []
        self.worker: list[dict] = []  # each ffmpeg run's pause check and threads
        self.progress: list = []  # each ffmpeg run's progress factory

    def _share(self, reader, target, partner, start_s, end_s, offset_s):
        self.compared.append((target, partner, start_s, end_s, offset_s))
        return self.share(target, partner, start_s, end_s, offset_s)

    def _card_ends(self, reader, target, partner, start_s, end_s, offset_s):
        return self.cards(target, partner, start_s, end_s, offset_s)

    def _stretch(self, reader, path, start_s, length_s, *, partner=False):
        self.decoded.append((path, start_s, length_s, partner))
        return self.pictures(path, start_s, length_s)

    def _read_opening(self, path, end_s, **kwargs):
        self.read.append((path, end_s, kwargs))
        length_s = end_s + season.title_text.PAST_END_S - kwargs.get("start_s", 0.0)
        return season.title_text.FramesRead(self.words(path)[: round(length_s * season.title_text.FPS) + 1])

    def compute(self, path, duration_ms, *, ffmpeg, cancel_check=None, retime=None, pause_check=None,
                ffmpeg_threads=None, progress=None, span_s=None):  # fmt: skip
        self.worker.append({"pause_check": pause_check, "ffmpeg_threads": ffmpeg_threads})
        self.progress.append(progress)
        if retime is not None:
            self.retimes.append((path, retime))
            if path in self.fail_retimed:
                raise fingerprint.FingerprintError("ffmpeg exited 1")
            return self.retimed(path, retime)
        if span_s is not None:
            self.stretches.append((path, span_s))
            if path in self.fail_stretches:
                raise fingerprint.FingerprintError("ffmpeg exited 1")
            first, length = (round(value / POINT_S) for value in span_s)
            return self.stretch_points(path)[first : first + length]
        self.computed.append(path)
        if path in self.fail:
            raise fingerprint.FingerprintError("ffmpeg exited 1")
        return self.points(path)

    def probe(self, path, **_kwargs):
        """ffprobe of a file: its duration and frame rate, no chapters."""
        return MediaProbe(self.duration_ms, (), frame_rate=self.rates.get(path))

    def __enter__(self):
        self._patches = [
            patch.object(fingerprint, "compute_fingerprint", side_effect=self.compute),
            patch.object(season_members, "probe_media", side_effect=self.probe),
            patch.object(season, "chromaprint_ffmpeg", return_value="/usr/lib/jellyfin-ffmpeg/ffmpeg"),
            patch.object(season.end_picture.Reader, "share", autospec=True, side_effect=self._share),
            patch.object(season.end_picture.Reader, "card_ends", autospec=True, side_effect=self._card_ends),
            patch.object(season.end_picture.Reader, "stretch", autospec=True, side_effect=self._stretch),
            patch.object(season.title_text, "read_opening", side_effect=self._read_opening),
        ]
        for p in self._patches:
            p.start()
        return self

    def __exit__(self, *exc):
        for p in self._patches:
            p.stop()


def record(store: MarkerStore, path: str, *, size: int = 100) -> FileRecord:
    """A stored record of an episode, whose file is written when there is none."""
    if not os.path.exists(path):
        Path(path).write_bytes(b"x" * size)
    st = os.stat(path)
    identity = FileIdentity(path, st.st_size, st.st_mtime_ns)
    return store.upsert_file(identity, duration_ms=DUR, season_key=os.path.dirname(path), is_movie=False)


def intro_for(hits: Sequence[Hit], others: int) -> IntroSegment | None:
    """The best cluster of one episode's hits when it meets the quorum, from the matcher's own steps (the season step
    walks every candidate, so the app has no such call).

    Args:
        hits: From ``file_hits``.
        others: How many other episodes were compared.

    Returns:
        The cluster's median start/end and its support, or None below the quorum.
    """
    ranked = intro_candidates(hits)
    if ranked and meets_quorum(ranked[0].segment.support, others):
        return ranked[0].segment
    return None


def season_intros(points: Mapping[str, np.ndarray]) -> dict[str, IntroSegment | None]:
    """:func:`intro_for` for every episode of a group at once, to compare with the reference matcher.

    Args:
        points: Fingerprint per episode key.

    Returns:
        Intro (or None) per key.
    """
    files = sorted(points)
    cache: dict[tuple[str, str], list[Run]] = {}

    def runs_between(x: str, y: str) -> list[Run]:
        if (x, y) not in cache:
            cache[(x, y)] = pair_runs(points[x], points[y])
        return cache[(x, y)]

    return {f: intro_for(file_hits(f, files, runs_between), len(files) - 1) for f in files}


def season_spec():
    with patch.object(season, "chromaprint_ffmpeg", return_value="/usr/lib/jellyfin-ffmpeg/ffmpeg"):
        return season.season_audio_spec("/usr/lib/jellyfin-ffmpeg/ffmpeg")


def saved_steps(store, path) -> frozenset[str] | None:
    """The steps saved with a file's season audio answer."""
    return store.get_detector_steps(store.get_file(path).id, Source.SEASON_AUDIO)


def pts(seconds: float) -> int:
    """Fingerprint points in ``seconds``."""
    return round(seconds / POINT_S)


@dataclass(frozen=True)
class Plant:
    """Shared audio planted in the episodes: at one start for all, or one start per episode (None: not in it). With
    ``every`` k only one point in k is shared (music under dialogue), and ``hole`` blanks points (start, count). A
    plant that runs past the end of an episode's fingerprint is cut there."""

    seed: int
    at: float | tuple[float | None, ...]
    length_s: float
    every: int = 1
    hole: tuple[int, int] | None = None

    def into(self, body: np.ndarray, episode: int) -> None:
        start = self.at if isinstance(self.at, float) else self.at[episode]
        if start is None:
            return
        shared = np.arange(0, pts(self.length_s), self.every)
        if self.hole:
            shared = shared[(shared < self.hole[0]) | (shared >= self.hole[0] + self.hole[1])]
        target = pts(start) + shared
        inside = target < len(body)
        body[target[inside]] = noise(self.seed, pts(self.length_s))[shared[inside]]


def planted_season(
    path_format: str, *plants, episodes: int, length_s: float
) -> tuple[list[str], dict[str, np.ndarray]]:
    """A season's file names (``path_format`` with each episode's number) and fingerprints: each episode's own noise
    with ``plants`` in it. The files are not written."""
    files = [path_format.format(e) for e in range(1, episodes + 1)]
    points = {}
    for i, path in enumerate(files):
        body = noise(1_000 + i, pts(length_s))
        for plant in plants:
            plant.into(body, i)
        points[path] = body
    return files, points


def runs(points):
    """``runs_between(a, b)`` over planted fingerprints, each pair computed once."""
    cache = {}

    def runs_between(a, b):
        if (a, b) not in cache:
            cache[(a, b)] = season_matching.season_pair_runs(points[a], points[b])
        return cache[(a, b)]

    return runs_between


def alike(_candidate) -> bool:
    """An end-picture check whose pictures always match."""
    return True


def answers(files, points, pictures=alike):
    """What the matcher alone answers for each file, and what the guarded season step answers."""
    runs_between = runs(points)
    matcher_answers = [intro_for(file_hits(f, files, runs_between), len(files) - 1) for f in files]
    step_answers = [
        season_matching.season_intro(f, files, points, runs_between, end_picture_passes=pictures) for f in files
    ]
    return matcher_answers, step_answers


def near(segment: IntroSegment | None, start: float, end: float) -> bool:
    """Whether ``segment`` starts and ends within a second of ``start`` and ``end``."""
    return segment is not None and abs(segment.start_s - start) < 1.0 and abs(segment.end_s - end) < 1.0
