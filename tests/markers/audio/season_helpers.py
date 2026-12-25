"""Season audio tests that run the season step on episode files: the files, the pipeline context of one episode, and
the stored answers and decisions it is given. ``helpers.py`` has the planted sound and the fake ffmpeg."""

from __future__ import annotations

import os
import re
import zlib
from pathlib import Path

import numpy as np

from media_preview_generator.markers import pipeline
from media_preview_generator.markers.audio import season
from media_preview_generator.markers.decide import DecisionStatus, TypeDecision
from media_preview_generator.markers.models import Candidate, Marker, MarkerType, Source
from media_preview_generator.markers.probe import MediaProbe
from media_preview_generator.servers.base import ServerType
from tests.markers.audio.helpers import DUR, N_POINTS, SEASON_RAW, Audio, Plant, noise, season_spec
from tests.markers.fakes import ready_publisher
from tests.markers.pipeline_helpers import _ctx, _registry, _run
from tests.markers.store_seeds import lock_marker

TITLES = 21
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
            first, last = round(skipped / season.POINT_S), round(length_s / season.POINT_S)
            start = round(at / season.POINT_S)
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
        version = season.SEASON_AUDIO_ANSWER_VERSION if source is Source.SEASON_AUDIO else None
        store.replace_evidence(rec.id, source, found, version=version)


def _decide(store, path, **context):
    ctx = _context(store, path, **context)
    return pipeline._decide(ctx, store.get_file(path), frozenset({MarkerType.INTRO}))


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
