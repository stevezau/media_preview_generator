"""An opening IntroDB and SkipDB list with the very same times is one answer copied, so the season's sound checks it:
Arrested Development S01E04 opens on a scene, and both list the titles the other episodes open with."""

from __future__ import annotations

import os
import re
import zlib

import numpy as np
import pytest

from media_preview_generator.markers import pipeline
from media_preview_generator.markers.audio import season
from media_preview_generator.markers.models import Candidate, MarkerType, Source
from media_preview_generator.markers.probe import MediaProbe
from media_preview_generator.markers.sources.online import LookupResult
from media_preview_generator.markers.speed import FILM_FPS, PAL_FPS
from media_preview_generator.servers.base import ServerType
from tests.markers.audio.helpers import DUR, N_POINTS, Audio, Plant, noise, season_spec
from tests.markers.fakes import ready_publisher
from tests.markers.pipeline_helpers import _clients, _ctx, _registry, _run

TITLES = 21
SOURCES = {
    "sources": [{"id": name, "enabled": True} for name in ("introdb", "theintrodb", "skipdb", "season_audio")],
    "detect": {"intro": True, "credits": False},
}


def _points(titles_at: dict[int, float | None], length_s: float = 18.0):
    """Each episode's own sound, with the titles where ``titles_at`` puts them (None: nowhere)."""

    def points(path: str) -> np.ndarray:
        body = noise(zlib.crc32(os.path.basename(path).encode()), N_POINTS)
        at = titles_at[int(re.search(r"E(\d\d)", path).group(1))]
        if at is not None:
            Plant(TITLES, at, length_s).into(body, 0)
        return body

    return points


@pytest.fixture
def episodes(tmp_path):
    def make(*names: str) -> list[str]:
        folder = tmp_path / "media" / "tv" / "Show (2003) {tvdb-1}" / "Season 01"
        folder.mkdir(parents=True, exist_ok=True)
        paths = [folder / f"Show (2003) - {name}.mkv" for name in names]
        for size, path in enumerate(paths, 100):
            if not path.exists():
                path.write_bytes(b"x" * size)
        return [str(path) for path in paths]

    return make


def _context(store, path, **kwargs):
    return _ctx(store, _registry(path, ServerType.PLEX), detectors=(season_spec(),), settings_raw=SOURCES, **kwargs)


def _intro(store, paths, points, *, online=(0, 18_000), skipdb=(0, 18_000), source=Source.INTRODB, rates=None):
    """The first episode's intro in seconds once its season is fingerprinted and the databases list one, season audio
    having found none in it."""
    with Audio(points=points, rates=rates or {}, retimed=lambda path, _factor: points(path)):
        probe = MediaProbe(DUR, (), frame_rate=(rates or {}).get(paths[0]))
        _run(_context(store, paths[0]), paths[0], {"plex-1": ready_publisher()}, probe=probe, stage="process")
    rec = store.get_file(paths[0])
    for name, times in ((source, online), (Source.SKIPDB, skipdb)):
        store.replace_evidence(rec.id, name, [Candidate(MarkerType.INTRO, *times, name)])
    store.replace_evidence(rec.id, Source.SEASON_AUDIO, [])
    decision = pipeline._decide(_context(store, paths[0]), rec, frozenset({MarkerType.INTRO}))[MarkerType.INTRO]
    return [(m.start_ms / 1000, m.end_ms / 1000) for m in decision.markers]


FIVE = tuple(f"S01E{e:02d}" for e in range(1, 6))
SCENE_FIRST = {1: None, 2: 0.0, 3: 0.0, 4: 0.0, 5: 0.0}


@pytest.mark.parametrize("source", [Source.INTRODB, Source.THEINTRODB])
def test_an_episode_that_opens_on_a_scene_gets_no_intro_from_a_copied_listing(store, episodes, source):
    assert _intro(store, episodes(*FIVE), _points(SCENE_FIRST), source=source) == []


def test_times_two_people_took_count_whatever_the_sound(store, episodes):
    """Clarkson's Farm S05E08: the last episode's titles play other music, IntroDB has 0-10 s and SkipDB 0.6-10.8 s."""
    assert _intro(store, episodes(*FIVE), _points(SCENE_FIRST), skipdb=(600, 18_800)) != []


@pytest.mark.parametrize("elsewhere", [0.0, 300.0], ids=["at-the-start", "after-a-cold-open"])
def test_titles_one_other_episode_has_are_heard(store, episodes, elsewhere):
    heard = _points({1: 0.0, 2: None, 3: None, 4: None, 5: elsewhere})
    assert _intro(store, episodes(*FIVE), heard) == [(0.0, 18.0)]


@pytest.mark.parametrize(("shared_s", "heard"), [(4.0, True), (2.0, False)])
def test_three_seconds_of_the_opening_are_enough_to_hear_it(store, episodes, shared_s, heard):
    points = _points(dict.fromkeys(range(1, 6), 0.0), length_s=shared_s)
    assert (_intro(store, episodes(*FIVE), points) != []) is heard


def test_the_sound_after_the_opening_says_nothing_about_it(store, episodes):
    points = _points(dict.fromkeys(range(1, 6), 30.0))
    assert _intro(store, episodes(*FIVE), points) == []


@pytest.mark.parametrize(
    ("names", "blocked"),
    [
        (("S01E01", "S01E02", "S01E03", "S01E04"), True),
        (("S01E01", "S01E02", "S01E03"), False),
        (("S01E01", "S01E01 2160p", "S01E02", "S01E03"), False),
    ],
    ids=["three-others", "two-others", "its-own-other-version"],
)
def test_it_takes_three_other_episodes(store, episodes, names, blocked):
    assert (_intro(store, episodes(*names), _points(SCENE_FIRST)) == []) is blocked


@pytest.mark.parametrize(("others", "blocked"), [(FILM_FPS, True), (PAL_FPS, False)], ids=["same", "25-fps"])
def test_releases_at_another_speed_cant_be_compared(store, episodes, others, blocked):
    paths = episodes(*FIVE)
    rates = {path: others for path in paths} | {paths[0]: FILM_FPS}
    assert (_intro(store, paths, _points(SCENE_FIRST), rates=rates) == []) is blocked


def test_an_episode_replaced_since_isnt_compared(store, episodes, monkeypatch):
    paths = episodes(*FIVE[:4])
    current = season._current_record
    monkeypatch.setattr(season, "_current_record", lambda ctx, path: None if path == paths[3] else current(ctx, path))
    assert _intro(store, paths, _points(SCENE_FIRST)) != []


def test_a_database_turned_off_copies_nothing(store, episodes):
    paths = episodes(*FIVE)
    assert _intro(store, paths, _points(SCENE_FIRST)) == []
    rec, context = store.get_file(paths[0]), _context(store, paths[0])
    unheard = [season.copied_opening_unheard(context, rec, store.get_evidence(rec.id), on) for on in ({"introdb", "skipdb"}, {"introdb"})]  # fmt: skip
    assert unheard == [True, False]


def test_an_episode_not_fingerprinted_yet_isnt_judged(store, episodes, monkeypatch):
    paths = episodes(*FIVE)
    cached = season._cached_points
    first = store.get_file
    monkeypatch.setattr(season, "_cached_points", lambda ctx, rec: None if rec == first(paths[0]) else cached(ctx, rec))
    assert _intro(store, paths, _points(SCENE_FIRST)) != []


def test_an_intro_a_copied_listing_gave_goes_once_the_season_can_be_heard(store, episodes):
    """The first episode checked has nothing to compare with yet, so the listing counts until the others are read."""
    (first,) = episodes("S01E01")
    publisher = ready_publisher()
    found = {n: LookupResult("ok", (Candidate(MarkerType.INTRO, 0, 18_000, Source(n)),)) for n in ("introdb", "skipdb")}

    def job(path: str, to, clients) -> list[tuple[int, int]]:
        ctx = _context(store, path, clients=clients)
        _run(ctx, path, {"plex-1": to}, stage="process", hints={"plex-1": os.path.basename(path)})
        markers = store.get_markers(store.get_file(path).id).get(MarkerType.INTRO, ())
        return [(m.start_ms, m.end_ms) for m in markers]

    with Audio(points=_points(SCENE_FIRST)):
        assert job(first, publisher, _clients(**found)) == [(0, 18_000)]
        assert [m.type for m in publisher.write.call_args.args[1]] == [MarkerType.INTRO]
        second = episodes(*FIVE)[1]
        job(second, ready_publisher(), _clients())
        assert job(first, publisher, _clients(**found)) == []
    assert publisher.write.call_args.args[1] == []
