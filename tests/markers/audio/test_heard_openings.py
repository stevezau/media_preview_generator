"""Short openings the season's own sound confirms: one IntroDB or TheIntroDB lists that season audio didn't find (Bob's
Burgers S03E01), and one season audio found that other episodes play after a scene (Mayday)."""

from __future__ import annotations

import os
import re
import zlib

import numpy as np
import pytest

from media_preview_generator.markers import pipeline
from media_preview_generator.markers.audio import season
from media_preview_generator.markers.audio.matcher import pair_runs
from media_preview_generator.markers.models import Candidate, MarkerType, Source
from media_preview_generator.markers.probe import MediaProbe
from media_preview_generator.markers.speed import FILM_FPS, PAL_FPS
from media_preview_generator.servers.base import ServerType
from tests.markers.audio.helpers import DUR, N_POINTS, Audio, Plant, noise, season_spec
from tests.markers.fakes import ready_publisher
from tests.markers.pipeline_helpers import _ctx, _registry, _run

TITLES = 21
ONLINE = ("introdb", "theintrodb", "skipdb")
SIX = tuple(f"S01E{e:02d}" for e in range(1, 7))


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


@pytest.fixture
def episodes(tmp_path):
    def make(*names: str) -> list[str]:
        folder = tmp_path / "media" / "tv" / "Show (2011) {tvdb-1}" / f"Season {names[0][1:3]}"
        folder.mkdir(parents=True, exist_ok=True)
        paths = [folder / f"Show (2011) - {name}.mkv" for name in names]
        for size, path in enumerate(paths, 100):
            path.write_bytes(b"x" * size)
        return [str(path) for path in paths]

    return make


def _context(store, path, *, sources=(*ONLINE, "season_audio"), detectors=None, force=False):
    settings = {
        "sources": [{"id": name, "enabled": name in sources} for name in (*ONLINE, "season_audio")],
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
    for source in (Source.INTRODB, Source.THEINTRODB, Source.SKIPDB, Source.SEASON_AUDIO):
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


def _at_the_start(*numbers: int) -> dict[int, tuple[float, float] | None]:
    return {e: (0.0, 0.0) if e in numbers else None for e in range(1, 10)}


class TestListedOpeningHeardInTheSeason:
    @pytest.mark.parametrize("source", ["introdb", "theintrodb"])
    def test_a_listed_opening_two_others_open_on_counts(self, store, episodes, source):
        paths = episodes(*SIX)
        _fingerprint(store, paths, _points(_at_the_start(1, 2, 3)))
        _answers(store, paths[0], **{source: (0, 18_000)})
        decision = _decide(store, paths[0])[MarkerType.INTRO]
        assert _intro(store, paths[0]) == [(0, 18)]
        assert decision.reason.startswith(
            "two other episodes of the season play the sound of the opening IntroDB or TheIntroDB lists; "
        )

    @pytest.mark.parametrize(
        ("others", "listed"),
        [((2,), "introdb"), ((), "introdb"), ((2, 3), "skipdb")],
        ids=["one-other", "no-other-opens-on-a-scene", "only-skipdb"],
    )
    def test_less_than_that_doesnt(self, store, episodes, others, listed):
        paths = episodes(*SIX)
        _fingerprint(store, paths, _points(_at_the_start(1, *others)))
        _answers(store, paths[0], **{listed: (0, 18_000)})
        assert _intro(store, paths[0]) == []

    def test_it_counts_before_titles_only_the_name_on_screen_told(self, store, episodes):
        """Curb Your Enthusiasm S05E07: their music runs on into the scene."""
        paths = episodes(*SIX)
        _fingerprint(store, paths, _points(_at_the_start(1, 2, 3)))
        _answers(store, paths[0], theintrodb=(0, 18_000))
        named = Candidate(MarkerType.INTRO, 0, 33_000, Source.SEASON_AUDIO, 1.0, "2/5", shows_name=True)
        store.replace_evidence(
            store.get_file(paths[0]).id, Source.SEASON_AUDIO, [named], version=season.SEASON_AUDIO_ANSWER_VERSION
        )
        assert _intro(store, paths[0]) == [(0, 18)]

    def test_a_scene_the_others_titles_are_listed_over_gets_none(self, store, episodes):
        paths = episodes(*SIX)
        _fingerprint(store, paths, _points(_at_the_start(2, 3, 4, 5, 6)))
        _answers(store, paths[0], introdb=(0, 18_000))
        assert _intro(store, paths[0]) == []

    def test_two_versions_of_one_other_episode_count_once(self, store, episodes):
        paths = episodes("S01E01", "S01E02 1080p", "S01E02 2160p", "S01E03", "S01E04")
        _fingerprint(store, paths, _points(_at_the_start(1, 2)))
        _answers(store, paths[0], introdb=(0, 18_000))
        assert _intro(store, paths[0]) == []

    @pytest.mark.parametrize(
        ("own_s", "others_s", "listed_ms", "found"),
        [(6.0, 0.0, 17_000, True), (0.0, 40.0, 16_000, True), (13.0, 0.0, 24_000, False)],
        ids=["after-a-logo-the-others-lack", "the-others-open-on-a-scene", "listed-over-more-than-the-titles"],
    )
    def test_the_others_can_play_it_elsewhere(self, store, episodes, own_s, others_s, listed_ms, found):
        """Bob's Burgers S03E01: 6 s of Fox's logo, then the titles the others open on."""
        paths = episodes(*SIX)
        points = _points({1: (own_s, 0.0)} | {e: (others_s, 0.0) for e in range(2, 7)}, length_s=16.0)
        _fingerprint(store, paths, points)
        _answers(store, paths[0], introdb=(0, listed_ms))
        assert (_intro(store, paths[0]) != []) is found

    def test_a_listing_of_a_source_thats_turned_off_doesnt_count(self, store, episodes):
        paths = episodes(*SIX)
        _fingerprint(store, paths, _points(_at_the_start(1, 2, 3), length_s=24.0))
        _answers(store, paths[0], introdb=(0, 24_000))
        assert _intro(store, paths[0], sources=("theintrodb", "season_audio")) == []

    def test_an_intro_already_decided_isnt_decided_again(self, store, episodes):
        paths = episodes(*SIX)
        _fingerprint(store, paths, _points(_at_the_start(1, 2, 3)))
        _answers(store, paths[0], introdb=(0, 16_000), skipdb=(0, 15_000))
        assert _decide(store, paths[0])[MarkerType.INTRO].reason.startswith("sources agree: introdb, skipdb")

    @pytest.mark.parametrize(("shared_s", "intro"), [(13.0, [(0, 13)]), (11.0, [])], ids=["most", "about-half"])
    def test_it_ends_where_the_shared_sound_does(self, store, episodes, shared_s, intro):
        """What follows can be a scene the listing holds by mistake."""
        paths = episodes(*SIX)
        _fingerprint(store, paths, _points(_at_the_start(1, 2, 3), length_s=shared_s))
        _answers(store, paths[0], introdb=(0, 20_000))
        assert _intro(store, paths[0]) == intro

    @pytest.mark.parametrize(("listed_ms", "intro"), [(24_000, [(0, 24)]), (26_000, [])])
    def test_a_listing_of_well_over_20_s_isnt_a_short_opening(self, store, episodes, listed_ms, intro):
        paths = episodes(*SIX)
        _fingerprint(store, paths, _points(_at_the_start(1, 2, 3), length_s=listed_ms / 1000))
        _answers(store, paths[0], introdb=(0, listed_ms))
        assert _intro(store, paths[0]) == intro

    @pytest.mark.parametrize(("others", "intro"), [(FILM_FPS, [(0, 18)]), (PAL_FPS, [])])
    def test_episodes_at_another_speed_arent_compared(self, store, episodes, others, intro):
        paths = episodes(*SIX)
        rates = {path: others for path in paths} | {paths[0]: FILM_FPS}
        _fingerprint(store, paths, _points(_at_the_start(1, 2, 3)), rates=rates)
        _answers(store, paths[0], introdb=(0, 18_000))
        assert _intro(store, paths[0]) == intro

    @pytest.mark.parametrize("why", ["turned-off", "not-here", "not-asked-yet"])
    def test_it_takes_season_audio_to_have_found_nothing(self, store, episodes, why):
        paths = episodes(*SIX)
        _fingerprint(store, paths, _points(_at_the_start(1, 2, 3)))
        _answers(store, paths[0], introdb=(0, 18_000))
        if why == "turned-off":
            assert _intro(store, paths[0], sources=ONLINE) == []
        elif why == "not-here":
            assert _intro(store, paths[0], detectors=()) == []
        else:
            store.replace_evidence(store.get_file(paths[0]).id, Source.SEASON_AUDIO, [])
            assert _intro(store, paths[0]) == []

    def test_silence_the_others_open_on_too_isnt_the_same_sound(self, store, episodes):
        paths = episodes(*SIX)

        def quiet(path: str) -> np.ndarray:
            body = noise(zlib.crc32(os.path.basename(path).encode()), N_POINTS)
            body[: round(18.0 / season.POINT_S)] = season.SILENCE_POINT
            return body

        _fingerprint(store, paths, quiet)
        _answers(store, paths[0], introdb=(0, 18_000))
        assert _intro(store, paths[0]) == []

    def test_the_season_is_compared_once_per_run_of_the_file(self, store, episodes, monkeypatch):
        """A file is decided after each source answers."""
        paths = episodes(*SIX)
        _fingerprint(store, paths, _points(_at_the_start(1, 2, 3)))
        _answers(store, paths[0], introdb=(0, 18_000))
        ctx, rec = _context(store, paths[0]), store.get_file(paths[0])
        compared = []
        monkeypatch.setattr(season, "pair_runs", lambda *args: compared.append(1) or pair_runs(*args))
        with ctx._running(paths[0]):
            assert pipeline._decide(ctx, rec, frozenset({MarkerType.INTRO}))[MarkerType.INTRO].markers
            first = len(compared)
            assert pipeline._decide(ctx, rec, frozenset({MarkerType.INTRO}))[MarkerType.INTRO].markers
        assert first > 0 and len(compared) == first

    def test_a_listing_that_changed_since_is_heard_again(self, store, episodes):
        paths = episodes(*SIX)
        _fingerprint(store, paths, _points(_at_the_start(1, 2, 3), length_s=24.0))
        _answers(store, paths[0], introdb=(0, 24_000))
        store.save_decisions(store.get_file(paths[0]).id, _decide(store, paths[0]), settings_fingerprint="f")
        for path in paths[1:]:
            os.remove(path)
        _answers(store, paths[0], introdb=(0, 11_000))
        assert _intro(store, paths[0]) == []

    @pytest.mark.parametrize(
        ("known", "force"), [(True, False), (True, True), (False, False)],
        ids=["decided-before", "re-detected", "never-decided"],
    )  # fmt: skip
    def test_it_stays_when_the_others_are_deleted(self, store, episodes, known, force):
        paths = episodes(*SIX)
        _fingerprint(store, paths, _points(_at_the_start(1, 2, 3)))
        _answers(store, paths[0], introdb=(0, 18_000))
        if known:
            store.save_decisions(store.get_file(paths[0]).id, _decide(store, paths[0]), settings_fingerprint="f")
        for path in paths[1:]:
            os.remove(path)
        assert _intro(store, paths[0], force=force) == ([(0, 18)] if known and not force else [])


class TestOpeningOthersPlayAfterAScene:
    """Season audio found the opening; nothing online lists it."""

    @staticmethod
    def _season(store, paths, titles, length_s=14.0) -> None:
        _fingerprint(store, paths, _points(titles, length_s=length_s))
        _answers(store, paths[0], season_audio=(0, 14_000))

    @pytest.mark.parametrize(
        ("later", "intro"),
        [
            ({2: 40.0, 3: 75.0}, [(0, 14)]),
            ({2: 40.0}, []),
            ({2: 0.0, 3: 0.0, 4: 0.0, 5: 0.0, 6: 0.0}, []),
            ({2: 12.0, 3: 12.0}, []),
            ({2: 19.0, 3: 19.0}, []),
        ],
        ids=["two-others", "one-other", "a-logo-every-file-opens-on", "after-another-logo", "just-under-20-s"],
    )
    def test_titles_can_follow_a_scene_and_logos_dont(self, store, episodes, later, intro):
        paths = episodes(*SIX)
        titles = {e: (later[e], 0.0) if e in later else None for e in range(2, 7)} | {1: (0.0, 0.0)}
        self._season(store, paths, titles)
        assert _intro(store, paths[0]) == intro

    def test_two_versions_of_one_other_episode_count_once(self, store, episodes):
        paths = episodes("S01E01", "S01E02 1080p", "S01E02 2160p", "S01E03", "S01E04")
        self._season(store, paths, _at_the_start(1) | {2: (40.0, 0.0)})
        assert _intro(store, paths[0]) == []

    def test_a_long_opening_other_sources_contradict_isnt_confirmed(self, store, episodes):
        paths = episodes(*SIX)
        _fingerprint(store, paths, _points(_at_the_start(1) | {2: (40.0, 0.0), 3: (75.0, 0.0)}, length_s=30.0))
        _answers(store, paths[0], season_audio=(0, 30_000), introdb=(60_000, 90_000), skipdb=(120_000, 150_000))
        assert _intro(store, paths[0]) == []

    def test_a_shorter_opening_found_since_is_checked_again(self, store, episodes):
        """What confirmed 14 s of titles says nothing about the logo a new release opens on."""
        paths = episodes(*SIX)
        self._season(store, paths, _at_the_start(1) | {2: (40.0, 0.0), 3: (75.0, 0.0)}, length_s=18.0)
        _answers(store, paths[0], season_audio=(0, 18_000))
        store.save_decisions(store.get_file(paths[0]).id, _decide(store, paths[0]), settings_fingerprint="f")
        for path in paths[1:]:
            os.remove(path)
        _answers(store, paths[0], season_audio=(0, 11_000))
        assert _intro(store, paths[0]) == []

    def test_how_much_later_counts_from_where_it_starts_here(self, store, episodes):
        paths = episodes(*SIX)
        _fingerprint(store, paths, _points(_at_the_start() | {1: (1.9, 0.0), 2: (21.0, 0.0), 3: (21.0, 0.0)}))
        _answers(store, paths[0], season_audio=(1_900, 19_900))
        assert _intro(store, paths[0]) == []

    def test_the_reason_says_so(self, store, episodes):
        paths = episodes(*SIX)
        self._season(store, paths, _at_the_start(1) | {2: (40.0, 0.0), 3: (75.0, 0.0)})
        reason = _decide(store, paths[0])[MarkerType.INTRO].reason
        assert reason.startswith("two other episodes of the show play the same sound after their opening scene; ")

    @pytest.mark.parametrize(
        ("own_season", "other_season", "intro"),
        [
            ({}, {4: 40.0, 7: 75.0}, [(0, 14)]),
            ({}, {4: 40.0, 5: 75.0}, [(0, 14)]),
            ({2: 40.0}, {4: 75.0}, [(0, 14)]),
            ({}, {4: 40.0}, []),
        ],
        ids=["two-of-another-season", "one-asked-first-and-its-neighbour", "one-of-each", "one-of-another-season"],
    )
    def test_the_shows_other_seasons_count_too(self, store, episodes, own_season, other_season, intro):
        """Every episode of a season can open on the titles, while the next plays them after a scene (Mayday)."""
        others = episodes(*(f"S02E{e:02d}" for e in range(1, 14)))
        _fingerprint(store, others, _points({e: (other_season.get(e, 0.0), 0.0) for e in range(1, 14)}, length_s=14.0))
        paths = episodes(*SIX)
        self._season(store, paths, {e: (own_season.get(e, 0.0), 0.0) for e in range(1, 7)})
        assert _intro(store, paths[0]) == intro

    def test_an_episode_checked_before_the_other_season_is_asked_again(self, store, episodes):
        paths = episodes(*SIX)
        others = episodes(*(f"S02E{e:02d}" for e in range(1, 5)))
        _fingerprint(store, paths, _points(_at_the_start(*range(1, 7)), length_s=14.0))
        assert _intro(store, paths[0]) == []
        assert season.season_audio_due(store.get_file(paths[0]), _context(store, paths[0])) is False
        _fingerprint(store, others, _points({e: (40.0 + e, 0.0) for e in range(1, 5)}, length_s=14.0))
        assert season.season_audio_due(store.get_file(paths[0]), _context(store, paths[0])) is True
        assert _intro(store, paths[0]) == [(0, 14)]

    def test_a_few_seconds_of_it_isnt_the_titles(self, store, episodes):
        """A sting between scenes is part of the theme often enough."""
        paths = episodes(*SIX)
        self._season(store, paths, _at_the_start(1) | {2: (40.0, 8.0), 3: (75.0, 8.0)})
        assert _intro(store, paths[0]) == []

    @pytest.mark.parametrize(
        ("known", "force"), [(True, False), (True, True), (False, False)],
        ids=["decided-before", "re-detected", "never-decided"],
    )  # fmt: skip
    def test_it_stays_when_the_others_are_deleted(self, store, episodes, known, force):
        paths = episodes(*SIX)
        self._season(store, paths, _at_the_start(1) | {2: (40.0, 0.0), 3: (75.0, 0.0)})
        if known:
            store.save_decisions(store.get_file(paths[0]).id, _decide(store, paths[0]), settings_fingerprint="f")
        for path in paths[1:]:
            os.remove(path)
        assert _intro(store, paths[0], force=force) == ([(0, 14)] if known and not force else [])
