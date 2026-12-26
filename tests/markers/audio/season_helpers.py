"""Season audio tests that run the season step on episode files: the files, the pipeline context of one episode, and
the stored answers and decisions it is given. ``helpers.py`` has the planted sound and the fake ffmpeg."""

from __future__ import annotations

import os
import re
import zlib
from pathlib import Path
from unittest.mock import patch

import numpy as np
import pytest

from media_preview_generator.marker_types import Candidate, Marker, MarkerType, Source
from media_preview_generator.markers import (
    intro_passes,
    pipeline_detectors,
)
from media_preview_generator.markers.audio import POINT_S, season_files, season_members
from media_preview_generator.markers.decide_model import DecisionStatus, TypeDecision
from media_preview_generator.markers.sources.online import LookupResult
from media_preview_generator.media.ffprobe import Chapter, MediaProbe
from media_preview_generator.servers.base import ServerType
from tests.markers.audio.helpers import (
    DUR,
    EARLY_OFFSETS,
    N_POINTS,
    SEASON_RAW,
    Audio,
    Plant,
    fake_points,
    noise,
    season_spec,
)
from tests.markers.audio.store_helpers import store_fingerprint
from tests.markers.fakes import ready_publisher
from tests.markers.pipeline_helpers import _clients, _ctx, _registry, _run
from tests.markers.store_seeds import lock_marker

TITLES = 21
REST = 22
ONLINE = ("introdb", "theintrodb", "skipdb")
SIX = tuple(f"S01E{e:02d}" for e in range(1, 7))
BY_TWO = ("introdb", "season_audio")


def episode_files(tmp_path: Path, show: str, *names: str) -> list[str]:
    """A season's video files, in the show's folder for the season the first name starts with (``S02E01``). A file
    already there is left as it is."""
    number = re.match(r"S(\d\d)E\d\d", names[0]).group(1)
    folder = tmp_path / "media" / "tv" / f"{show} {{tvdb-1}}" / f"Season {number}"
    folder.mkdir(parents=True, exist_ok=True)
    paths = [folder / f"{show} - {name}.mkv" for name in names]
    for size, path in enumerate(paths, 100):
        if not path.exists():
            path.write_bytes(b"x" * size)
    return [str(path) for path in paths]


def season_context(store, path, raw=SEASON_RAW, **kwargs):
    """A Plex episode's job with only the season audio detector."""
    return _ctx(store, _registry(path, ServerType.PLEX), detectors=(season_spec(),), settings_raw=raw, **kwargs)


def _points(titles: dict[int, tuple[float, float] | None], length_s: float = 18.0):
    """Each episode's own sound with the titles in it: ``(at, from)`` puts what follows ``from`` seconds of them at
    ``at``; None leaves them out."""

    def points(path: str) -> np.ndarray:
        body = noise(zlib.crc32(os.path.basename(path).encode()), N_POINTS)
        plant = titles[int(re.search(r"E(\d\d)", path).group(1))]
        if plant is not None:
            at, skipped = plant
            whole = np.zeros(N_POINTS, dtype=np.uint32)
            Plant(TITLES, 0.0, length_s).into(whole, 0)
            first, last = round(skipped / POINT_S), round(length_s / POINT_S)
            start = round(at / POINT_S)
            body[start : start + last - first] = whole[first:last]
        return body

    return points


def _context(store, path, *, sources=(*ONLINE, "season_audio", "chapters"), detectors=None, force=False):
    """A Plex episode's job with the sources named in ``sources`` turned on."""
    # The list's order is the sources' precedence.
    known = (*ONLINE, "season_audio", "server_markers", "chapters")
    settings = {
        "sources": [{"id": name, "enabled": name in sources} for name in known],
        "detect": {"intro": True, "credits": False},
    }
    detectors = (season_spec(),) if detectors is None else detectors
    return _ctx(store, _registry(path, ServerType.PLEX), detectors=detectors, settings_raw=settings, force=force)


def _fingerprint(store, paths, points, *, rates=None, fail=None) -> None:
    with Audio(fail=fail, points=points, rates=rates or {}, retimed=lambda path, _factor: points(path)):
        probe = MediaProbe(DUR, (), frame_rate=(rates or {}).get(paths[0]))
        _run(_context(store, paths[0]), paths[0], {"plex-1": ready_publisher()}, probe=probe, stage="process")


def _answers(store, path, **times: tuple[int, int]) -> None:
    """The file's stored answers: each source's intro, and nothing from season audio unless given."""
    rec = store.get_file(path)
    for source in (Source.INTRODB, Source.THEINTRODB, Source.SKIPDB, Source.SEASON_AUDIO, Source.SERVER_MARKERS):
        found = [Candidate(MarkerType.INTRO, *times[source.value], source)] if source.value in times else []
        version = season_files.SEASON_AUDIO_ANSWER_VERSION if source is Source.SEASON_AUDIO else None
        store.replace_evidence(rec.id, source, found, version=version)


def _decide(store, path, **context):
    ctx = _context(store, path, **context)
    return intro_passes.decide_from_stored(ctx, store.get_file(path), frozenset({MarkerType.INTRO}))


def _intro(store, path, **context) -> list[tuple[int, int]]:
    """The file's intro, to the second."""
    markers = _decide(store, path, **context)[MarkerType.INTRO].markers
    return [(round(m.start_ms / 1000), round(m.end_ms / 1000)) for m in markers]


def _know(store, path: str, span: tuple[float, float], *, by=BY_TWO, locked=False, told_by_others=False) -> None:
    """What an earlier job decided for a file."""
    rec = store.get_file(path)
    start_ms, end_ms = (round(s * 1000) for s in span)
    marker = Marker(MarkerType.INTRO, start_ms, end_ms, by, locked)
    if locked:
        lock_marker(store, rec.id, (marker,))
        return
    decision = TypeDecision(MarkerType.INTRO, DecisionStatus.DECIDED, (marker,), None, "sources agree", told_by_others)
    store.save_decisions(rec.id, {MarkerType.INTRO: decision}, settings_fingerprint="f")


def _evidence(store, path, source):
    rec = store.get_file(path)
    return [c for c in store.get_evidence(rec.id) if c.source is source]


def _chapter_probe(intro_ms: int | None, at_ms: int = 30_000, duration_ms: int = DUR) -> MediaProbe:
    if intro_ms is None:
        return MediaProbe(duration_ms, (Chapter(0, 600_000, "Chapter 1"), Chapter(600_000, None, "Chapter 2")))
    return MediaProbe(
        duration_ms,
        (
            Chapter(0, at_ms, "Chapter 1"),
            Chapter(at_ms, at_ms + intro_ms, "Intro"),
            Chapter(at_ms + intro_ms, None, "Chapter 2"),
        ),
    )


class _Chapters:
    """Each episode's ffprobe answer by episode number, for the pipeline and the season step."""

    def __init__(self, lengths: dict[int, int | None], durations: dict[int, int] | None = None):
        self.lengths = lengths
        self.durations = durations if durations is not None else {}
        self.probed: list[str] = []

    def probe(self, path, *, ffprobe, timeout_s=60.0):
        self.probed.append(path)
        e = int(re.search(r"E(\d\d)", os.path.basename(path)).group(1))
        return _chapter_probe(self.lengths[e], duration_ms=self.durations.get(e, DUR))

    def __enter__(self):
        self._patch = patch.object(season_members, "probe_media", side_effect=self.probe)
        self._patch.start()
        return self

    def __exit__(self, *exc):
        self._patch.stop()


def _intro_decision(store, path):
    rec = store.get_file(path)
    row = store.get_decisions(rec.id)[MarkerType.INTRO]
    return row.status, row.reason, next(iter(store.get_markers(rec.id).get(MarkerType.INTRO, ())), None)


def _write(path, size):
    with open(path, "wb") as f:
        f.write(b"x" * size)


def _episode_points(path: str) -> np.ndarray:
    """Titles at 0-14 s, clips of another length in each episode, and the rest of the titles for 6 s."""
    number = int(re.search(r"E(\d\d)", path).group(1))
    body = noise(zlib.crc32(os.path.basename(path).encode()), N_POINTS)
    Plant(TITLES, 0.0, 14.0).into(body, 0)
    Plant(REST, 24.0 + number, 6.0).into(body, 0)
    return body


@pytest.fixture
def show(tmp_path):
    def make(season_no: int, episodes: int = 4) -> list[str]:
        names = (f"S{season_no:02d}E{e:02d}" for e in range(1, episodes + 1))
        return episode_files(tmp_path, "Show (2002)", *names)

    return make


def _publish(store, path, probe=None, **kwargs):
    """One episode's whole run, and its intro as (start s, end s), None when none is published."""
    publisher = ready_publisher()
    _run(season_context(store, path, **kwargs), path, {"plex-1": publisher}, probe=probe, stage="process")
    rec = store.get_file(path)
    decision = store.get_decisions(rec.id)[MarkerType.INTRO]
    if decision.status is not DecisionStatus.DECIDED:
        return None, decision.reason
    (marker,) = store.get_markers(rec.id)[MarkerType.INTRO]
    return (round(marker.start_ms / 1000), round(marker.end_ms / 1000)), decision.reason


def _fingerprint_seasons(store, *seasons: list[str]) -> None:
    """Each season's first episode run, which fingerprints the whole season."""
    for paths in seasons:
        _publish(store, paths[0])


def _at_the_start(*numbers: int) -> dict[int, tuple[float, float] | None]:
    return {e: (0.0, 0.0) if e in numbers else None for e in range(1, 10)}


def _detect_and_store(ctx, rec):
    """The season audio detector on one file, its answer stored the way the pipeline stores it."""
    pipeline_detectors.run_detector(
        ctx,
        rec,
        season_spec(),
        gpu=None,
        gpu_device_path=None,
        phase=lambda _t: None,
        cancel_check=None,
        pause_check=None,
    )
    return [c for c in ctx.store.get_evidence(rec.id) if c.source is Source.SEASON_AUDIO]


def _introdb_answer(start_ms, end_ms):
    return _clients(introdb=LookupResult("ok", (Candidate(MarkerType.INTRO, start_ms, end_ms, Source.INTRODB),)))


def _early_ms(path: str) -> int:
    return round(EARLY_OFFSETS[re.search(r"S\d\dE\d\d", path).group(0)] * POINT_S * 1000)


def _end_picture_keys(store):
    with store._lock:
        return [tuple(r) for r in store._conn.execute("SELECT file_a, file_b FROM season_end_pictures").fetchall()]


def _cache_previous_season(store, paths):
    for p in paths:
        store_fingerprint(store, p, fake_points(p), season_key=os.path.dirname(p))


def _constant_then_intro(seed: int, value: int, gap: int, size: int = 3_000, constant: int = 2_000) -> np.ndarray:
    """``constant`` points of one value, ``gap`` points of this episode's own noise, then the shared 40 s intro."""
    body = noise(seed, size)
    body[:constant] = value
    body[constant + gap : constant + gap + 323] = noise(77, 323)
    return body


def _store_fingerprint(store, path, points):
    rec = store_fingerprint(store, path, points, season_key=os.path.dirname(path))
    store.set_frame_rate(rec.id, None, identity=(rec.size, rec.mtime_ns))  # probed, as this build probes every member
    return rec


def _check(ctx, path, chapters, publisher=None):
    out, _ = _run(ctx, path, {"plex-1": publisher or ready_publisher()}, probe_effect=chapters.probe)
    return out


def _episode_noise(path):
    return noise(int(re.search(r"E(\d+)", os.path.basename(path)).group(1)), 3_000)


def _job(store, registry, items, chapters, *, detectors=()):
    """One Intro & Credits job over ``items``: a check, then the worker when the check hands it over."""

    def run(ctx, path):
        if _check(ctx, path, chapters) is None:
            _run(ctx, path, {"plex-1": ready_publisher()}, stage="process", probe_effect=chapters.probe)

    job = _ctx(store, registry, settings_raw=SEASON_RAW, detectors=detectors)
    for path in items:
        run(job, path)
