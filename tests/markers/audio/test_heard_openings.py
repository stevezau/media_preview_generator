"""Short openings the season's own sound confirms: one IntroDB or TheIntroDB lists that season audio didn't find (Bob's
Burgers S03E01), and one season audio found that other episodes play after a scene (Mayday). And titles nothing in
the file settles, told by other episodes that have them as their intro, or that play the ones listed online."""

from __future__ import annotations

import functools
import os
import re
import zlib
from dataclasses import replace
from datetime import timedelta
from unittest.mock import MagicMock

import numpy as np
import pytest

from media_preview_generator.marker_types import Candidate, FileIdentity, Marker, MarkerType, Source
from media_preview_generator.markers import intro_passes, pipeline_context, pipeline_detectors
from media_preview_generator.markers.audio import (
    POINT_S,
    fingerprint,
    matcher,
    season,
    season_files,
    season_listed,
    season_matching,
    season_members,
    season_openings,
)
from media_preview_generator.markers.audio.matcher import IntroSegment, Run, pair_runs
from media_preview_generator.markers.decide import (
    DECIDE_RULES,
    DECIDE_RULES_VERSION,
    HEARD_OPENING_REASON,
    LISTING_MOVED_REASON,
)
from media_preview_generator.markers.decide_model import (
    DecisionStatus,
    TypeDecision,
)
from media_preview_generator.markers.decision_rules import Rule
from media_preview_generator.markers.importers import imported_detail
from media_preview_generator.markers.sources.chapters import CHAPTER_RULES_VERSION
from media_preview_generator.markers.sources.online import LookupResult
from media_preview_generator.markers.speed import FILM_FPS, PAL_FPS
from media_preview_generator.media.ffprobe import MediaProbe
from tests.markers.audio.helpers import DUR, N_POINTS, Audio, Plant, noise, pts, season_spec
from tests.markers.audio.season_helpers import (
    BY_TWO,
    ONLINE,
    SIX,
    TITLES,
    _answers,
    _at_the_start,
    _context,
    _decide,
    _fingerprint,
    _intro,
    _know,
    _points,
)
from tests.markers.fakes import ready_publisher
from tests.markers.pipeline_helpers import _clients, _run, detector_answer
from tests.markers.store_seeds import set_detector_run


def _replaced(store, paths, points) -> None:
    """Each file is another release now, with other sound, fingerprinted again."""
    for path in paths:
        with open(path, "ab") as f:
            f.write(b"another release")
    for path in paths:
        _fingerprint(store, [path], points)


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
        _answers(store, paths[0], theintrodb=(0, 18_000), introdb=(0, 34_000))
        named = Candidate(MarkerType.INTRO, 0, 33_000, Source.SEASON_AUDIO, 0.4, "2/5", shows_name=True)
        store.replace_evidence(
            store.get_file(paths[0]).id, Source.SEASON_AUDIO, [named], version=season_files.SEASON_AUDIO_ANSWER_VERSION
        )
        assert _intro(store, paths[0], sources=("theintrodb", "season_audio")) == [(0, 18)]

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

    @pytest.mark.parametrize(
        ("listed_s", "reason"), [(24, HEARD_OPENING_REASON), (26, Rule.LISTED_TITLES.phrase)], ids=["short", "long"]
    )
    def test_a_listing_of_well_over_20_s_isnt_a_short_opening(self, store, episodes, listed_s, reason):
        """The rule for titles listed anywhere (:class:`TestListedTitles`) takes those."""
        paths = episodes(*SIX)
        _fingerprint(store, paths, _points(_at_the_start(1, 2, 3), length_s=listed_s))
        _answers(store, paths[0], introdb=(0, listed_s * 1000))
        decided = _decide(store, paths[0])[MarkerType.INTRO]
        assert [(m.start_ms, round(m.end_ms / 1000)) for m in decided.markers] == [(0, listed_s)]
        assert decided.reason.startswith(reason)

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
            body[: round(18.0 / POINT_S)] = season_matching.SILENCE_POINT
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
        monkeypatch.setattr(matcher, "pair_runs", lambda *args: compared.append(1) or pair_runs(*args))
        with ctx._running(paths[0]):
            assert intro_passes.decide_from_stored(ctx, rec, frozenset({MarkerType.INTRO}))[MarkerType.INTRO].markers
            first = len(compared)
            assert intro_passes.decide_from_stored(ctx, rec, frozenset({MarkerType.INTRO}))[MarkerType.INTRO].markers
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

    def test_it_goes_once_the_others_are_there_and_no_longer_play_it(self, store, episodes):
        paths = episodes(*SIX)
        _fingerprint(store, paths, _points(_at_the_start(1, 2, 3)))
        _answers(store, paths[0], introdb=(0, 18_000))
        store.save_decisions(store.get_file(paths[0]).id, _decide(store, paths[0]), settings_fingerprint="f")
        _replaced(store, paths[1:], _points(_at_the_start(1)))
        assert _intro(store, paths[0]) == []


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

    def test_it_goes_once_the_others_are_there_and_no_longer_play_it_later(self, store, episodes):
        paths = episodes(*SIX)
        self._season(store, paths, _at_the_start(1) | {2: (40.0, 0.0), 3: (75.0, 0.0)})
        store.save_decisions(store.get_file(paths[0]).id, _decide(store, paths[0]), settings_fingerprint="f")
        _replaced(store, paths[1:], _points(_at_the_start(*range(1, 7)), length_s=14.0))
        assert _intro(store, paths[0]) == []


LENGTH_S = 12.0


def _show(store, paths, at: dict[int, float | None], known=(2, 3), *, length_s=LENGTH_S, **kwargs) -> None:
    """Every episode plays the titles where ``at`` says; those of ``known`` have them as their intro. Season audio found
    nothing in the first."""
    _fingerprint(store, paths, _points({e: None if s is None else (s, 0.0) for e, s in at.items()}, length_s=length_s))
    _answers(store, paths[0])
    for episode in known:
        _know(store, paths[episode - 1], (at[episode], at[episode] + length_s), **kwargs)


EVERYWHERE = {1: 200.0, 2: 40.0, 3: 90.0, 4: None, 5: None, 6: None}


class TestKnownTitles:
    @pytest.mark.parametrize("at", [0.0, 30.0, 200.0, 440.0], ids=["file-start", "early", "after-a-scene", "late"])
    def test_an_episode_playing_the_intro_of_two_others_gets_it(self, store, episodes, at):
        paths = episodes(*SIX)
        _show(store, paths, EVERYWHERE | {1: at})
        assert _intro(store, paths[0]) == [(round(at), round(at + LENGTH_S))]

    def test_the_reason_says_so(self, store, episodes):
        paths = episodes(*SIX)
        _show(store, paths, EVERYWHERE | {1: 0.0})
        reason = _decide(store, paths[0])[MarkerType.INTRO].reason
        assert (
            reason == "two other episodes of the show have the same sound as their intro; single source (season_audio)"
        )

    @pytest.mark.parametrize(
        ("at", "known"),
        [
            (EVERYWHERE, (2,)),
            (EVERYWHERE, ()),
            (EVERYWHERE | {1: None}, (2, 3)),
        ],
        ids=["one-other", "no-other", "not-played-here"],
    )
    def test_otherwise_it_gets_none(self, store, episodes, at, known):
        paths = episodes(*SIX)
        _show(store, paths, at, known)
        assert _intro(store, paths[0]) == []

    @pytest.mark.parametrize("known", [(1, 2), (3, 4)], ids=["two-of-another", "one-of-its-own"])
    def test_two_files_of_one_episode_count_once(self, store, episodes, known):
        """Files 1 and 2 are another episode's; file 3 is this one's other version."""
        paths = episodes("S01E01 1080p", "S01E02 1080p", "S01E02 2160p", "S01E01 2160p", "S01E03", "S01E04")
        at = {1: (200.0, 0.0), 2: (40.0, 0.0), 3: (90.0, 0.0), 4: None}
        _fingerprint(store, paths, _points(at, length_s=LENGTH_S))
        _answers(store, paths[0])
        for n in known:
            start_s = at[int(re.search(r"E(\d\d)", paths[n]).group(1))][0]
            _know(store, paths[n], (start_s, start_s + LENGTH_S))
        assert _intro(store, paths[0]) == []

    @pytest.mark.parametrize(
        ("length_s", "by", "locked", "told_by_others", "counts"),
        [
            (12.0, ("chapters",), False, False, True),
            (12.0, ("season_audio",), False, False, False),
            (12.0, ("season_audio",), True, False, True),
            (24.0, ("season_audio",), False, False, True),
            (24.0, ("season_audio",), False, True, False),
            (5.0, ("chapters",), False, False, False),
            (12.0, ("season_audio", "server_markers"), False, False, False),
            (12.0, ("theintrodb", "server_markers"), False, False, True),
            (12.0, ("season_audio_previous",), False, False, False),
            (24.0, ("carried_over",), False, False, False),
            (24.0, ("carried_over",), True, False, True),
        ],
        ids=[
            "chapters",
            "short-by-sound",
            "short-set-by-hand",
            "long-by-sound",
            "told-by-this-rule",
            "too-short",
            "short-by-sound-and-server",
            "listed-and-server",
            "short-by-last-season",
            "carried-over",
            "carried-over-set-by-hand",
        ],
    )
    def test_which_intros_count(self, store, episodes, length_s, by, locked, told_by_others, counts):
        """One told by others this way isn't proof for the next, or one wrong intro would spread through the show."""
        paths = episodes(*SIX)
        at_the_start = EVERYWHERE | {2: 0.0, 3: 12.0}
        _show(store, paths, at_the_start, length_s=length_s, by=by, locked=locked, told_by_others=told_by_others)
        assert bool(_intro(store, paths[0])) is counts

    @pytest.mark.parametrize(
        ("told_by_others", "found"),
        [(False, [(0, 12)]), (True, [])],
        ids=["by-sound", "told-by-this-rule"],
    )
    def test_a_short_one_after_a_scene_counts(self, store, episodes, told_by_others, found):
        """Mayday's first two seasons open on the titles, which the third plays after a scene."""
        others = episodes("S02E01", "S02E02")
        paths = episodes(*SIX)
        _fingerprint(store, others, _points({1: (20.0, 0.0), 2: (50.0, 0.0)}, length_s=LENGTH_S))
        _fingerprint(store, paths, _points({e: (0.0, 0.0) for e in range(1, 7)}, length_s=LENGTH_S))
        _answers(store, paths[0])
        for path, start_s in zip(others, (20.0, 50.0), strict=True):
            _know(store, path, (start_s, start_s + LENGTH_S), by=("season_audio",), told_by_others=told_by_others)
        assert _intro(store, paths[0]) == found

    @pytest.mark.parametrize(
        ("length_s", "skipped", "found"),
        [(20.0, 9.0, [(200, 211)]), (20.0, 11.0, []), (10.0, 4.5, [])],
        ids=["most-of-it", "under-half", "under-6-s"],
    )
    def test_enough_of_the_intro_must_be_heard(self, store, episodes, length_s, skipped, found):
        paths = episodes(*SIX)
        titles = {1: (200.0, skipped), 2: (40.0, 0.0), 3: (90.0, 0.0), 4: None, 5: None, 6: None}
        _fingerprint(store, paths, _points(titles, length_s=length_s))
        _answers(store, paths[0])
        for episode in (2, 3):
            _know(store, paths[episode - 1], (titles[episode][0], titles[episode][0] + length_s))
        assert _intro(store, paths[0]) == found

    def test_both_must_be_heard(self, store, episodes):
        paths = episodes(*SIX)
        _show(store, paths, EVERYWHERE, known=(2,))
        _know(store, paths[3], (60.0, 72.0))
        assert _intro(store, paths[0]) == []

    def test_the_other_seasons_count_too(self, store, episodes):
        others = episodes("S02E01", "S02E02")
        paths = episodes(*SIX)
        titles = _points(EVERYWHERE | {2: (40.0, 0.0)} | {1: (200.0, 0.0), 3: None}, length_s=LENGTH_S)
        _fingerprint(store, others, _points({1: (30.0, 0.0), 2: (50.0, 0.0)}, length_s=LENGTH_S))
        _fingerprint(store, paths, titles)
        _answers(store, paths[0])
        _know(store, others[0], (30.0, 42.0))
        assert _intro(store, paths[0]) == []
        _know(store, others[1], (50.0, 62.0))
        assert _intro(store, paths[0]) == [(200, 212)]

    @pytest.mark.parametrize(
        ("own", "others", "found"),
        [
            (FILM_FPS, FILM_FPS, [(200, 212)]),
            (FILM_FPS, PAL_FPS, []),
            (FILM_FPS, 23.81, [(200, 212)]),
            (23.81, FILM_FPS, [(200, 212)]),
            (29.97, PAL_FPS, [(200, 212)]),
        ],
        ids=["same", "another", "theirs-unsure", "its-own-unsure", "both-can-be"],
    )
    def test_only_files_that_can_play_at_its_speed_count(self, store, episodes, own, others, found):
        paths = episodes(*SIX)
        rates = {path: others if path in paths[1:3] else own for path in paths}
        _fingerprint(
            store, paths, _points({e: None if s is None else (s, 0.0) for e, s in EVERYWHERE.items()}, LENGTH_S),
            rates=rates,
        )  # fmt: skip
        for path in paths:
            rec = store.get_file(path)
            store.set_frame_rate(rec.id, rates[path], identity=(rec.size, rec.mtime_ns))
        _answers(store, paths[0])
        for episode in (2, 3):
            _know(store, paths[episode - 1], (EVERYWHERE[episode], EVERYWHERE[episode] + LENGTH_S))
        assert _intro(store, paths[0]) == found

    def test_all_of_a_long_season_is_asked(self, store, episodes, monkeypatch):
        """Pokémon S19E49: the episodes with its titles aren't among the season's nearest."""
        paths = episodes(*SIX)
        _show(store, paths, {1: 200.0, 2: None, 3: None, 4: None, 5: 40.0, 6: 90.0}, known=(5, 6))
        monkeypatch.setattr(season_files, "MAX_GROUP_EPISODES", 3)
        assert _intro(store, paths[0]) == [(200, 212)]

    def test_the_nearest_are_compared_too_at_a_rate_that_tells_no_speed(self, store, episodes, monkeypatch):
        """Pokémon S19E49, at 29.97 fps: other seasons' at that rate would fill the number compared."""
        others, paths = episodes("S02E04", "S02E05"), episodes("S01E01", "S01E02", "S01E03")
        rates = {**dict.fromkeys([*others, paths[0]], 29.97), **dict.fromkeys(paths[1:], FILM_FPS)}
        at = {1: (200.0, 0.0), 2: (30.0, 0.0), 3: (50.0, 0.0), 4: None, 5: None}
        for files in (others, paths):
            _fingerprint(store, files, _points(at, LENGTH_S), rates=rates)
        for path in (*others, *paths):
            rec = store.get_file(path)
            store.set_frame_rate(rec.id, rates[path], identity=(rec.size, rec.mtime_ns))
        _answers(store, paths[0])
        for path, at_s in ((others[0], 60.0), (others[1], 60.0), (paths[1], 30.0), (paths[2], 50.0)):
            _know(store, path, (at_s, at_s + LENGTH_S))
        monkeypatch.setattr(season_files, "MAX_GROUP_EPISODES", 2)
        assert _intro(store, paths[0]) == [(200, 212)]

    def test_episodes_at_its_speed_are_compared_first(self, store, episodes, monkeypatch):
        """Peppa Pig's 25 fps episodes come first and never match a 59.94 fps one: they'd fill the number compared."""
        others, paths = episodes("S02E01", "S02E02"), episodes("S01E01", "S01E02")
        rates = {**dict.fromkeys([*others, paths[0]], 59.94), paths[1]: FILM_FPS}
        _fingerprint(store, others, _points({1: (30.0, 0.0), 2: (50.0, 0.0)}, LENGTH_S), rates=rates)
        _fingerprint(store, paths, _points({1: (200.0, 0.0), 2: None}, LENGTH_S), rates=rates)
        for path in (*others, *paths):
            rec = store.get_file(path)
            store.set_frame_rate(rec.id, rates[path], identity=(rec.size, rec.mtime_ns))
        _answers(store, paths[0])
        for path, at in ((others[0], 30.0), (others[1], 50.0), (paths[1], 60.0)):
            _know(store, path, (at, at + LENGTH_S))
        monkeypatch.setattr(season_files, "MAX_GROUP_EPISODES", 2)
        assert _intro(store, paths[0]) == [(200, 212)]

    @pytest.mark.parametrize(
        ("at", "length_s", "longer", "found"),
        [
            (0.0, 12.0, (4, 5, 6), []),
            (0.0, 12.0, (4, 5), [(0, 12)]),
            (30.0, 12.0, (4, 5, 6), [(30, 42)]),
            (0.0, 24.0, (4, 5, 6), [(0, 24)]),
        ],
        ids=["promo", "no-more-than-have-it", "after-a-scene", "long"],
    )
    def test_a_short_opening_most_have_as_the_smaller_part_of_theirs_isnt_the_titles(
        self, store, episodes, at, length_s, longer, found
    ):
        """FOX's promo opens The Simpsons: the intro of a few episodes, and the first seconds of the others' longer
        one."""
        paths = episodes(*SIX)
        _show(store, paths, dict.fromkeys(range(1, 7), at), length_s=length_s)
        for episode in longer:
            _know(store, paths[episode - 1], (at, at + 5 * length_s))
        assert _intro(store, paths[0]) == found

    def test_a_promo_taken_for_the_intro_before_goes(self, store, episodes):
        paths = episodes(*SIX)
        _show(store, paths, dict.fromkeys(range(1, 7), 0.0), length_s=12.0)
        store.save_decisions(store.get_file(paths[0]).id, _decide(store, paths[0]), settings_fingerprint="f")
        assert _intro(store, paths[0]) == [(0, 12)]
        for episode in (4, 5, 6):
            _know(store, paths[episode - 1], (0.0, 60.0))
        assert _intro(store, paths[0]) == []

    @pytest.mark.parametrize(
        ("parts_s", "at", "known", "found"),
        [
            (((26, 40),), 0, (2, 3), [(0, 14)]),
            (((33, 40),), 13, (2, 3), [(0, 20)]),
            (((33, 40),), 30, (2, 3), []),
            (((26, 40),), 30, (2, 3), []),
            (((0, 14),), 0, (2, 3), []),
            (((13, 27),), 0, (2, 3), []),
            (((0, 4), (28, 40)), 0, (2, 3), []),
            (((32, 40),), 0, (2, 3), []),
            (((26, 40),), 0, (2,), []),
        ],
        ids=[
            "their-end",
            "their-end-after-a-voice",
            "too-little-of-it",
            "later-than-they-are-long",
            "their-start",
            "their-middle",
            "their-start-and-end",
            "too-short",
            "one-other",
        ],
    )
    def test_a_file_that_opens_inside_the_titles(self, store, episodes, parts_s, at, known, found):
        """Top Gear S22E01: a copy that starts 20 s before they end, with a voice over all but the last 7. A channel's
        logo is their start instead."""
        paths, titles = episodes(*SIX), noise(TITLES, pts(40.0))

        def points(path: str) -> np.ndarray:
            body, episode = noise(zlib.crc32(os.path.basename(path).encode()), N_POINTS), paths.index(path) + 1
            if episode == 1:
                for from_s, to_s in parts_s:
                    start = pts(at + from_s - parts_s[0][0])
                    body[start : start + pts(to_s) - pts(from_s)] = titles[pts(from_s) : pts(to_s)]
            elif episode in (2, 3):
                body[: len(titles)] = titles
            return body

        _fingerprint(store, paths, points)
        _answers(store, paths[0])
        for episode in known:
            _know(store, paths[episode - 1], (0.0, 40.0))
        assert _intro(store, paths[0]) == found

    @pytest.mark.parametrize(
        ("pieces_s", "known", "found"),
        [
            (((0, 10), (24, 32)), (2, 3), [(0, 18)]),
            (((4, 14), (24, 32)), (2, 3), [(0, 18)]),
            (((0, 10), (24, 32)), (2,), []),
            (((0, 10), (18, 26)), (2, 3), []),
            (((0, 10), None, (24, 32)), (2, 3), []),
            (((24, 32), (0, 10)), (2, 3), []),
        ],
        ids=["clips", "clips-after-a-shorter-start", "one-other", "without-their-end", "a-scene-between", "end-first"],
    )
    def test_titles_played_straight_through_where_others_have_clips(self, store, episodes, pieces_s, known, found):
        """Top Gear S22E02: the titles without the clips from the episode that the others have in their middle."""
        paths, titles = episodes(*SIX), noise(TITLES, pts(32.0))

        def points(path: str) -> np.ndarray:
            body, episode = noise(zlib.crc32(os.path.basename(path).encode()), N_POINTS), paths.index(path) + 1
            if episode == 1:
                at = 0
                for piece in pieces_s:
                    if piece is not None:
                        part = titles[pts(piece[0]) : pts(piece[1])]
                        body[at : at + len(part)] = part
                    at += pts(8.0) if piece is None else len(part)
            elif episode in (2, 3):
                body[: len(titles)] = titles
                clips = pts(14.0), pts(24.0)
                body[slice(*clips)] = noise(100 + episode, clips[1] - clips[0])
            return body

        _fingerprint(store, paths, points)
        _answers(store, paths[0])
        for episode in known:
            _know(store, paths[episode - 1], (0.0, 32.0))
        assert _intro(store, paths[0]) == found

    def test_titles_others_have_with_a_recap_start_where_they_are_heard(self, store, episodes):
        """Warrior S03E03: two episodes' intros start with a recap, so this file could open inside those."""
        paths = episodes(*SIX)
        _show(store, paths, {1: 30.0, 2: 40.0, 3: 90.0, 4: 60.0, 5: 80.0, 6: None})
        for episode, at in ((4, 60.0), (5, 80.0)):
            _know(store, paths[episode - 1], (at - 32.0, at + LENGTH_S))
        assert _intro(store, paths[0]) == [(30, 42)]

    def test_another_file_of_an_episode_counts_when_the_first_cant_be_compared(self, store, episodes):
        paths = episodes("S01E01", "S01E02 1080p", "S01E02 2160p", "S01E03", "S01E04")
        _fingerprint(store, paths, _points({1: (200.0, 0.0), 2: (40.0, 0.0), 3: (90.0, 0.0), 4: None}, LENGTH_S))
        _answers(store, paths[0])
        for path, at in ((paths[1], 40.0), (paths[2], 40.0), (paths[3], 90.0)):
            _know(store, path, (at, at + LENGTH_S))
        os.utime(paths[1], (1, 1))
        assert _intro(store, paths[0]) == [(200, 212)]


def _job(store, path: str, listed: tuple[int, int]):
    """An ordinary job's run of a file SkipDB lists, whose season audio finds nothing. Returns the intro's decision."""
    audio = pipeline_context.LocalDetectorSpec(
        Source.SEASON_AUDIO,
        frozenset({MarkerType.INTRO}),
        lambda rec, **kwargs: detector_answer(),
        needs_worker=lambda file, ctx: False,
        compared=lambda file, ctx: True,
        version=season_files.SEASON_AUDIO_ANSWER_VERSION,
    )
    ctx = _context(store, path, detectors=(audio,))
    ctx.clients = _clients(skipdb=LookupResult("ok", (Candidate(MarkerType.INTRO, *listed, Source.SKIPDB),)))
    _run(ctx, path, {"plex-1": ready_publisher()}, probe=MediaProbe(DUR, ()))
    return store.get_decisions(store.get_file(path).id)[MarkerType.INTRO]


def test_a_borrowed_intro_kept_through_a_rule_change_still_tells_no_other_episode(store, episodes):
    """An episode got the intro of two others, which has been corrected since. A change of the rules leaves it there,
    and with the one other episode that has it, it mustn't pass for the two a third needs."""
    paths = episodes(*(f"S01E{e:02}" for e in range(1, 13)))
    _show(store, paths, dict.fromkeys(range(1, 13)) | {2: 40.0, 3: 90.0, 4: 200.0, 5: 150.0, 6: 60.0})
    borrower, listed_with_the_recap = paths[3], (140_000, 212_000)
    assert _job(store, borrower, listed_with_the_recap).rule is Rule.KNOWN_TITLES
    for episode in (2, 3):
        _know(store, paths[episode - 1], (400.0, 430.0))
    store.record_version_reruns([(borrower, DECIDE_RULES, DECIDE_RULES_VERSION - 1)])
    assert _job(store, borrower, listed_with_the_recap).rule is Rule.KEPT_BEFORE_RULE_CHANGE

    _know(store, paths[4], (150.0, 162.0))
    _answers(store, paths[5])
    assert _intro(store, paths[5]) == []


def _listed(store, paths, at: dict[int, float | None], *, length_s=30.0, **listed: tuple[int, int]) -> None:
    """Every episode plays the titles where ``at`` says, and none has an intro yet. People list the first one's."""
    _show(store, paths, at, known=(), length_s=length_s)
    _answers(store, paths[0], **listed)


class TestListedTitles:
    @pytest.mark.parametrize("source", ONLINE)
    def test_titles_two_other_episodes_play_count(self, store, episodes, source):
        paths = episodes(*SIX)
        _listed(store, paths, EVERYWHERE, **{source: (200_000, 230_000)})
        decided = _decide(store, paths[0])[MarkerType.INTRO]
        assert [(round(m.start_ms / 1000), round(m.end_ms / 1000)) for m in decided.markers] == [(200, 230)]
        assert decided.markers[0].decided_by == (source, "season_audio")
        assert decided.reason.startswith("two other episodes of the show play the sound of the titles listed online; ")

    @pytest.mark.parametrize(
        ("at", "listed_s", "intro"),
        [
            (EVERYWHERE | {3: None}, (200, 230), []),
            (EVERYWHERE, (300, 330), []),
            (EVERYWHERE, (197, 226), [(200, 230)]),
            (EVERYWHERE, (200, 250), [(200, 230)]),
            (EVERYWHERE, (200, 270), []),
        ],
        ids=["one-other", "another-place", "timed-by-hand", "most-of-it", "less-than-half-of-it"],
    )
    def test_when_they_play_what_is_listed(self, store, episodes, at, listed_s, intro):
        paths = episodes(*SIX)
        _listed(store, paths, at, introdb=(listed_s[0] * 1000, listed_s[1] * 1000))
        assert _intro(store, paths[0]) == intro

    @pytest.mark.parametrize(
        ("start_s", "length_s", "found"),
        [(0.0, 18.0, False), (0.0, 28.0, True), (30.0, 8.0, True), (30.0, 5.0, False)],
        ids=["logo-at-the-start", "titles-at-the-start", "short-after-a-scene", "too-short"],
    )
    def test_how_long_they_must_be(self, store, episodes, start_s, length_s, found):
        """SkipDB's, as IntroDB's and TheIntroDB's short openings have a rule of their own."""
        paths = episodes(*SIX)
        span = round(start_s * 1000), round((start_s + length_s) * 1000)
        _listed(store, paths, {1: start_s, 2: 0.0, 3: 0.0, 4: None, 5: None, 6: None}, length_s=length_s, skipdb=span)
        assert _intro(store, paths[0]) == ([(round(start_s), round(start_s + length_s))] if found else [])

    @pytest.mark.parametrize(
        ("known", "listed_s", "found"),
        [
            ((2, 3), (147, 234), [(147, 235)]),
            ((2, 3), (50, 234), []),
            ((2, 3), (147, 243), []),
            ((2,), (147, 234), []),
            ((), (147, 234), []),
        ],
        ids=["as-long-as-theirs", "listed-with-a-recap", "listed-to-later", "one-other", "none-known"],
    )
    def test_titles_with_another_song_that_end_as_the_others_do(self, store, episodes, known, listed_s, found):
        """Pokémon S19E49: only the last seconds sound alike."""
        paths = episodes(*SIX)
        at = {1: (231.0, 86.0), 2: (40.0, 0.0), 3: (90.0, 0.0), 4: None, 5: None, 6: None}
        _fingerprint(store, paths, _points(at, length_s=90.0))
        _answers(store, paths[0], introdb=(listed_s[0] * 1000, listed_s[1] * 1000))
        for episode in known:
            _know(store, paths[episode - 1], (at[episode][0], at[episode][0] + 90.0))
        assert _intro(store, paths[0]) == found

    def test_the_shows_other_seasons_are_asked_too(self, store, episodes):
        others, paths = episodes("S02E01", "S02E02"), episodes("S01E01", "S01E02", "S01E03")
        _fingerprint(store, others, _points({1: (20.0, 0.0), 2: (50.0, 0.0)}, length_s=30.0))
        _fingerprint(store, paths, _points({1: (200.0, 0.0), 2: None, 3: None}, length_s=30.0))
        _answers(store, paths[0], introdb=(200_000, 230_000))
        assert _intro(store, paths[0]) == [(200, 230)]

    def test_a_logo_season_audio_found_at_the_start_is_replaced(self, store, episodes):
        """The Last Dance: every episode opens on ESPN's logo, and plays the titles after the first scene."""
        paths = episodes(*SIX)
        _listed(store, paths, EVERYWHERE, introdb=(200_000, 230_000), season_audio=(0, 15_000))
        assert _intro(store, paths[0]) == [(200, 230)]

    def test_they_outvote_a_servers_own_marker_elsewhere(self, store, episodes):
        """As any two sources that agree do."""
        paths = episodes(*SIX)
        _listed(store, paths, EVERYWHERE, introdb=(200_000, 230_000), server_markers=(400_000, 430_000))
        assert _intro(store, paths[0], sources=(*ONLINE, "season_audio", "server_markers")) == [(200, 230)]

    def test_a_source_turned_off_lists_nothing(self, store, episodes):
        paths = episodes(*SIX)
        _listed(store, paths, EVERYWHERE, introdb=(200_000, 230_000))
        assert _intro(store, paths[0], sources=("skipdb", "season_audio")) == []

    @pytest.mark.parametrize("force", [False, True], ids=["checked", "re-detected"])
    def test_they_stay_when_the_others_are_deleted(self, store, episodes, force):
        paths = episodes(*SIX)
        _listed(store, paths, EVERYWHERE, introdb=(200_000, 230_000))
        store.save_decisions(store.get_file(paths[0]).id, _decide(store, paths[0]), settings_fingerprint="f")
        for path in paths[1:]:
            os.remove(path)
        assert _intro(store, paths[0], force=force) == ([] if force else [(200, 230)])

    def test_two_such_episodes_tell_the_next(self, store, episodes):
        paths = episodes(*SIX)
        _listed(store, paths, EVERYWHERE | {4: 300.0}, introdb=(200_000, 230_000))
        for path, listed in ((paths[1], (40_000, 70_000)), (paths[2], (90_000, 120_000)), (paths[3], None)):
            _answers(store, path, **({"introdb": listed} if listed else {}))
            store.save_decisions(store.get_file(path).id, _decide(store, path), settings_fingerprint="f")
        starts_ms = [store.get_markers(store.get_file(p).id)[MarkerType.INTRO][0].start_ms for p in paths[1:4]]
        assert starts_ms == pytest.approx([40_000, 90_000, 300_000], abs=300)


class TestOtherAnswersComeFirst:
    def test_what_the_sources_settle_on_stays(self, store, episodes):
        paths = episodes(*SIX)
        _show(store, paths, EVERYWHERE)
        _answers(store, paths[0], introdb=(100_000, 130_000), skipdb=(100_000, 130_000))
        assert _intro(store, paths[0]) == [(100, 130)]

    @pytest.mark.parametrize("source", ONLINE)
    def test_a_lone_listing_of_another_place_doesnt_count(self, store, episodes, source):
        """It is timed on another release, or lists the recap."""
        paths = episodes(*SIX)
        _show(store, paths, EVERYWHERE)
        _answers(store, paths[0], **{source: (100_000, 130_000)})
        decided = _decide(store, paths[0])[MarkerType.INTRO]
        assert [(m.start_ms // 1000, m.decided_by) for m in decided.markers] == [(200, ("season_audio",))]

    @pytest.mark.parametrize(
        "answers",
        [{"server_markers": (100_000, 130_000)}, {"introdb": (100_000, 130_000), "skipdb": (300_000, 330_000)}],
        ids=["the-servers-own", "two-listings"],
    )
    def test_other_answers_that_contradict_it_leave_the_episode_without(self, store, episodes, answers):
        paths = episodes(*SIX)
        _show(store, paths, EVERYWHERE)
        _answers(store, paths[0], **answers)
        sources = (*ONLINE, "season_audio", "server_markers")
        assert _intro(store, paths[0], sources=sources) == []

    def test_a_source_turned_off_since_contradicts_nothing(self, store, episodes):
        paths = episodes(*SIX)
        _show(store, paths, EVERYWHERE)
        _answers(store, paths[0], introdb=(100_000, 130_000), server_markers=(300_000, 330_000))
        assert _intro(store, paths[0]) == [(200, 212)]

    def test_one_listing_of_the_same_titles_agrees(self, store, episodes):
        paths = episodes(*SIX)
        _show(store, paths, EVERYWHERE)
        _answers(store, paths[0], introdb=(200_000, 212_000))
        decided = _decide(store, paths[0])[MarkerType.INTRO]
        assert [m.decided_by for m in decided.markers] == [("introdb", "season_audio")]

    def test_a_short_opening_season_audio_found_is_replaced(self, store, episodes):
        paths = episodes(*SIX)
        _show(store, paths, EVERYWHERE)
        _answers(store, paths[0], season_audio=(0, 14_000))
        assert _intro(store, paths[0]) == [(200, 212)]

    @pytest.mark.parametrize("off", ["turned-off", "no-detector"])
    def test_it_needs_season_audio(self, store, episodes, off):
        paths = episodes(*SIX)
        _show(store, paths, EVERYWHERE)
        kwargs = {"sources": ("introdb",)} if off == "turned-off" else {"detectors": ()}
        ctx = _context(store, paths[0], **kwargs)
        with ctx._running(paths[0]):
            decided = intro_passes.decide_from_stored(ctx, store.get_file(paths[0]), frozenset({MarkerType.INTRO}))
        assert decided[MarkerType.INTRO].markers == ()

    def test_season_audio_looks_first(self, store, episodes):
        """The file is fingerprinted for another episode's sake, and hasn't been matched itself."""
        paths = episodes(*SIX)
        points = _points({e: None if s is None else (s, 0.0) for e, s in EVERYWHERE.items()}, length_s=LENGTH_S)
        _fingerprint(store, [paths[3], *paths[:3], *paths[4:]], points)
        for episode in (2, 3):
            _know(store, paths[episode - 1], (EVERYWHERE[episode], EVERYWHERE[episode] + LENGTH_S))
        assert _intro(store, paths[0]) == []
        _answers(store, paths[0])
        assert _intro(store, paths[0]) == [(200, 212)]


class TestItIsAskedAgain:
    def test_an_episode_checked_before_the_others_gets_it_the_next_time(self, store, episodes):
        paths = episodes(*SIX)
        _show(store, paths, EVERYWHERE, known=())
        published = []
        for known in ((), (2, 3)):
            for episode in known:
                _know(store, paths[episode - 1], (EVERYWHERE[episode], EVERYWHERE[episode] + LENGTH_S))
            _run(_context(store, paths[0]), paths[0], {"plex-1": ready_publisher()}, probe=MediaProbe(DUR, ()))
            published.append(store.get_markers(store.get_file(paths[0]).id).get(MarkerType.INTRO, ()))
        assert published[0] == ()
        assert [(round(m.start_ms / 1000), round(m.end_ms / 1000)) for m in published[1]] == [(200, 212)]


class TestItStays:
    @pytest.mark.parametrize("force", [False, True], ids=["checked", "re-detected"])
    def test_when_the_others_are_deleted(self, store, episodes, force):
        paths = episodes(*SIX)
        _show(store, paths, EVERYWHERE)
        store.save_decisions(store.get_file(paths[0]).id, _decide(store, paths[0]), settings_fingerprint="f")
        for path in paths[1:]:
            os.remove(path)
        assert _intro(store, paths[0], force=force) == ([] if force else [(200, 212)])

    @pytest.mark.parametrize(
        ("corrected", "intro"), [((2,), [(200, 212)]), ((2, 3), [])], ids=["one-still-has-it", "both-corrected"]
    )
    def test_until_theirs_are_corrected(self, store, episodes, corrected, intro):
        paths = episodes(*SIX)
        _show(store, paths, EVERYWHERE)
        store.save_decisions(store.get_file(paths[0]).id, _decide(store, paths[0]), settings_fingerprint="f")
        for episode in corrected:
            _know(store, paths[episode - 1], (300.0, 330.0), locked=True)
        assert _intro(store, paths[0]) == intro

    @pytest.mark.parametrize(("earlier_ms", "start_ms"), [(300, 199_700), (900, None)], ids=["a-little", "more"])
    def test_with_its_times_when_they_move_a_little(self, store, episodes, earlier_ms, start_ms):
        paths = episodes(*SIX)
        _show(store, paths, EVERYWHERE)
        found = _decide(store, paths[0])
        (marker,) = found[MarkerType.INTRO].markers
        shifted = replace(marker, start_ms=200_000 - earlier_ms)
        before = {MarkerType.INTRO: replace(found[MarkerType.INTRO], markers=(shifted,))}
        store.save_decisions(store.get_file(paths[0]).id, before, settings_fingerprint="f")
        (now,) = _decide(store, paths[0])[MarkerType.INTRO].markers
        assert now.start_ms == (start_ms or marker.start_ms)

    def test_the_others_are_compared_once_a_run(self, store, episodes, monkeypatch):
        paths = episodes(*SIX)
        _show(store, paths, EVERYWHERE)
        ctx, rec, compared = _context(store, paths[0], detectors=(season_spec(),)), store.get_file(paths[0]), []
        monkeypatch.setattr(matcher, "pair_runs", lambda *args: compared.append(1) or pair_runs(*args))
        with ctx._running(paths[0]):
            for _ in range(2):
                assert intro_passes.decide_from_stored(ctx, rec, frozenset({MarkerType.INTRO}))[
                    MarkerType.INTRO
                ].markers
        assert len(compared) == 2


class TestListingsOffAllSeason:
    """TheIntroDB lists every episode's titles 10 s before this release plays them."""

    HEARD = (93_000, 108_000)
    NONE: list[tuple[int, int]] = []

    @staticmethod
    def _off_by(store, paths, *seconds: float | None) -> None:
        """Each episode's titles, at another time in each, listed this much earlier; None: not listed."""
        for n, (path, off) in enumerate(zip(paths, seconds, strict=True)):
            start, end = (ms + 20_000 * n for ms in TestListingsOffAllSeason.HEARD)
            listed = {} if off is None else {"theintrodb": (round(start - off * 1000), round(end - off * 1000))}
            _answers(store, path, season_audio=(start, end), **listed)

    def _season(self, store, episodes, *seconds: float | None) -> list[str]:
        paths = episodes(*SIX[: len(seconds)])
        _fingerprint(store, paths, _points(dict.fromkeys(range(1, 10))))
        self._off_by(store, paths, *seconds)
        return paths

    @pytest.mark.parametrize(
        ("seconds", "decided"),
        [
            ((10, 10, 11), True),
            ((10, 8.5, 11.5), True),  # timed by eye
            ((-10, -10, -10), True),
            ((10, 10, None), False),  # one other episode
            ((10, 10, 14), False),
            ((10, 0, 0), False),
        ],
    )
    def test_two_other_episodes_off_by_the_same_move_it(self, store, episodes, seconds, decided):
        paths = self._season(store, episodes, *seconds)
        assert _intro(store, paths[0]) == ([(93, 108)] if decided else self.NONE)

    @pytest.mark.parametrize(
        ("heard", "listed", "decided"),
        [
            ((0, 12_000), (12_000, 24_000), False),  # a logo, then the titles
            ((3_000, 18_000), (20_000, 35_000), False),
            ((3_000, 22_999), (23_000, 43_000), False),
            ((3_000, 23_000), (23_000, 43_000), True),
        ],
    )
    def test_a_short_sound_every_episode_plays_at_one_time_can_be_a_logo(self, store, episodes, heard, listed, decided):
        paths = self._season(store, episodes, 10, 10, 10)
        for path in paths:
            _answers(store, path, season_audio=heard, theintrodb=listed)
        assert _intro(store, paths[0]) == ([(3, 23)] if decided else self.NONE)

    def test_two_files_of_one_episode_count_once(self, store, episodes):
        paths = self._season(store, episodes, 10, 10, None)
        copy = os.path.join(os.path.dirname(paths[1]), "Show (2011) - S01E02 - Copy.mkv")
        with open(copy, "wb") as f:
            f.write(b"x" * 300)
        _fingerprint(store, [copy], _points(dict.fromkeys(range(1, 10))))
        self._off_by(store, [paths[0], copy], 10, 10)
        assert _intro(store, paths[0]) == self.NONE

    def test_only_enabled_sources_count(self, store, episodes):
        paths = self._season(store, episodes, 10, 10, 10)
        ctx, rec = _context(store, paths[0]), store.get_file(paths[0])

        def shifts(*enabled: str) -> dict[Source, int]:
            return season_openings.listing_shifts(ctx, rec, store.get_evidence(rec.id), enabled)

        assert shifts("theintrodb", "season_audio") == {Source.THEINTRODB: 10_000}
        assert shifts("introdb", "season_audio") == shifts("theintrodb") == {}

    @pytest.mark.parametrize(("plugin", "shift"), [("IntroDB", 10_000), ("SkipDB", None)])
    def test_an_importers_copy_counts_as_the_database_it_copies(self, store, episodes, plugin, shift):
        """SkipDB's times are for this very file, so a copy of them isn't one from another release."""
        paths = self._season(store, episodes, None, None, None)
        copy_of = Source.SERVER_MARKERS_IMPORTED
        for n, path in enumerate(paths):
            start = self.HEARD[0] + 20_000 * n - 10_000
            copy = Candidate(MarkerType.INTRO, start, start + 15_000, copy_of)
            store.replace_evidence(store.get_file(path).id, copy_of, [copy], detail=imported_detail(plugin))
        ctx, rec = _context(store, paths[0]), store.get_file(paths[0])
        shifts = season_openings.listing_shifts(ctx, rec, store.get_evidence(rec.id), (copy_of.value, "season_audio"))
        assert shifts == ({copy_of: shift} if shift else {})

    def test_it_stays_once_the_others_are_gone_but_a_redo_asks_them_again(self, store, episodes):
        paths = self._season(store, episodes, 10, 10, 10)
        found = _decide(store, paths[0])
        assert found[MarkerType.INTRO].reason.startswith(LISTING_MOVED_REASON)
        store.save_decisions(store.get_file(paths[0]).id, found, settings_fingerprint="f")
        for path in paths[1:]:
            _answers(store, path)
        assert _intro(store, paths[0]) == [(93, 108)]
        assert _intro(store, paths[0], force=True) == self.NONE

    def test_it_goes_once_the_others_are_listed_on_time(self, store, episodes):
        paths = self._season(store, episodes, 10, 10, 10)
        store.save_decisions(store.get_file(paths[0]).id, _decide(store, paths[0]), settings_fingerprint="f")
        self._off_by(store, paths, 10, 0, 0)
        assert _intro(store, paths[0]) == self.NONE

    def test_it_stays_while_a_disk_of_the_season_cant_be_read(self, store, episodes, monkeypatch):
        paths = self._season(store, episodes, 10, 10, 10)
        store.save_decisions(store.get_file(paths[0]).id, _decide(store, paths[0]), settings_fingerprint="f")
        self._off_by(store, paths, 10, 0, 0)
        read = season_members.SeasonView._read_videos
        monkeypatch.setattr(season_members.SeasonView, "_read_videos", lambda self: (read(self)[0], {"/disk2/tv/Show"}))
        assert _intro(store, paths[0]) == [(93, 108)]

    @pytest.mark.parametrize(("heard_ms", "stays"), [(98_000, True), (98_001, False), (200_000, False)])
    def test_it_goes_once_season_audio_hears_something_else(self, store, episodes, heard_ms, stays):
        """A stretch of the listing's length elsewhere in the file isn't what the others told."""
        paths = self._season(store, episodes, 10, 10, 10)
        store.save_decisions(store.get_file(paths[0]).id, _decide(store, paths[0]), settings_fingerprint="f")
        for path in paths[1:]:
            _answers(store, path)
        _answers(store, paths[0], theintrodb=(83_000, 98_000), season_audio=(heard_ms, heard_ms + 15_000))
        moved = _decide(store, paths[0])[MarkerType.INTRO].reason.startswith(LISTING_MOVED_REASON)
        assert moved is stays


@pytest.mark.parametrize(("stale", "theirs"), [(False, True), (True, False)], ids=["current", "of-an-earlier-file"])
def test_a_servers_marker_for_an_earlier_file_doesnt_make_it_their_intro(store, episodes, stale, theirs):
    paths = episodes(*SIX[:2])
    _fingerprint(store, paths, _points(_at_the_start(1, 2)))
    marker = Candidate(MarkerType.INTRO, 0, 18_000, Source.SERVER_MARKERS, stale=stale)
    store.replace_evidence(store.get_file(paths[1]).id, Source.SERVER_MARKERS, [marker])
    ctx = _context(store, paths[0], sources=("server_markers", "season_audio"))
    other = store.get_file(paths[1])
    assert season_openings._is_their_intro(ctx, other, [Run(0.0, 18.0, 0.0, 18.0)]) is theirs


def test_a_seasons_intros_are_read_with_whether_other_episodes_told_them(store, episodes):
    paths = episodes(*SIX)
    _show(store, paths, EVERYWHERE, known=(3, 2), by=("chapters",))
    _know(store, paths[2], (90.0, 102.0), by=("chapters",), told_by_others=True)
    _know(store, paths[3], (60.0, 90.0), locked=True)
    assert store.season_intros(os.path.dirname(paths[0])) == [
        (paths[1], Marker(MarkerType.INTRO, 40_000, 52_000, ("chapters",)), False),
        (paths[2], Marker(MarkerType.INTRO, 90_000, 102_000, ("chapters",)), True),
        (paths[3], Marker(MarkerType.INTRO, 60_000, 90_000, BY_TWO, locked=True), False),
    ]


FOUR = ("S01E01", "S01E02", "S01E03", "S01E04")


def _whole(at_s: dict[int, float | None], length_s: float = 100.0, duration_ms: int = DUR):
    """Each episode's whole sound, with the titles ``length_s`` long at the second given for it (None: without)."""

    def sound(path: str) -> np.ndarray:
        body = noise(zlib.crc32(os.path.basename(path).encode()), pts(duration_ms / 1000))
        at = at_s[int(re.search(r"E(\d\d)", path).group(1))]
        if at is not None:
            Plant(TITLES, float(at), length_s).into(body, 0)
        return body

    return sound


def _everywhere(at_s: float) -> dict[int, float | None]:
    return {e: at_s for e in range(1, 10)}


class _Late:
    """A season of episodes with titles after 35% of the file, its openings fingerprinted."""

    def __init__(self, store, paths, sound, duration_ms: int = DUR) -> None:
        self.store, self.paths, self.sound, self.duration_ms = store, paths, sound, duration_ms
        self.opening_points = int(fingerprint.window_s(duration_ms) / POINT_S)
        with self.audio() as audio:
            audio.duration_ms = duration_ms
            ctx = _context(store, paths[0])
            _run(ctx, paths[0], {"plex-1": ready_publisher()}, probe=MediaProbe(duration_ms, ()), stage="process")

    def audio(self, **kwargs) -> Audio:
        audio = Audio(points=lambda p: self.sound(p)[: self.opening_points], stretch_points=self.sound, **kwargs)
        audio.duration_ms = self.duration_ms
        return audio

    def lists(self, *numbers: int, at_s: tuple[float, float], source: str = "introdb") -> None:
        for number in numbers:
            _answers(self.store, self.paths[number - 1], **{source: (int(at_s[0] * 1000), int(at_s[1] * 1000))})

    def detect(self, number: int = 1, *, audio: Audio | None = None, **context) -> Audio:
        """Season audio's run of an episode, its answer stored as the pipeline stores it."""
        path = self.paths[number - 1]
        rec = self.store.get_file(path)
        cancel, pause = context.pop("cancel_check", None), context.pop("pause_check", None)
        with audio or self.audio() as used:
            answer = season.detect_season_audio(
                rec, ctx=_context(self.store, path, **context), cancel_check=cancel, pause_check=pause
            )
        self.store.replace_detector_answer(
            rec.id,
            {Source.SEASON_AUDIO: list(answer.candidates), Source.SEASON_AUDIO_PREVIOUS: []},
            version=season_files.SEASON_AUDIO_ANSWER_VERSION,
            run=(Source.SEASON_AUDIO, answer.signature),
            steps=answer.steps,
        )
        return used

    def due(self, number: int = 1, *, later: timedelta = timedelta(), **context) -> bool:
        path = self.paths[number - 1]
        redo = context.pop("redo_older", False)
        ctx = _context(self.store, path, **context)
        ctx.redo_older = redo
        now = ctx.now() + later
        ctx.now = lambda: now
        return season.season_audio_due(self.store.get_file(path), ctx)

    def intro(self, number: int = 1) -> list[tuple[int, int]]:
        return _intro(self.store, self.paths[number - 1])


@pytest.fixture
def late(store, episodes):
    def make(sound=None, names=FOUR, duration_ms: int = DUR) -> _Late:
        return _Late(store, episodes(*names), sound or _whole(_everywhere(600.0)), duration_ms)

    return make


class TestIntroListedAfter35Percent:
    @pytest.mark.parametrize(
        "listed",
        [(603.0, 690.0), (625.0, 725.0), (600.0, 700.0)],
        ids=["shorter than the theme", "starts late and runs on", "exact"],
    )
    def test_the_titles_are_where_the_other_episodes_play_them(self, late, listed):
        season_ = late()
        season_.lists(1, 2, 3, 4, at_s=listed)
        season_.detect()
        decision = _decide(season_.store, season_.paths[0])[MarkerType.INTRO]
        assert decision.rule is Rule.LISTED_TITLES
        assert set(decision.markers[0].decided_by) == {"introdb", "season_audio"}
        assert season_.intro() == [(600, 700)]

    def test_an_intro_chapter_is_a_listing_too(self, late):
        season_ = late()
        chapter = Candidate(MarkerType.INTRO, 600_000, 690_000, Source.CHAPTERS)
        for path in season_.paths:
            file_id = season_.store.get_file(path).id
            season_.store.replace_evidence(file_id, Source.CHAPTERS, [chapter], version=CHAPTER_RULES_VERSION)
        ctx_sources = (*ONLINE, "chapters", "season_audio")
        season_.detect(sources=ctx_sources)
        decision = _decide(season_.store, season_.paths[0], sources=ctx_sources)[MarkerType.INTRO]
        assert decision.rule is Rule.LISTED_CHAPTER

    @pytest.mark.parametrize(
        ("names", "at_s", "listed"),
        [
            (FOUR[:2], _everywhere(600.0), (600.0, 700.0)),
            (FOUR, {1: 600.0, 2: 600.0, 3: None, 4: None}, (600.0, 700.0)),
            (FOUR, _everywhere(600.0), (700.0, 800.0)),
        ],
        ids=["one other episode", "heard in one other", "listed beside the titles"],
    )
    def test_without_two_others_playing_whats_listed_it_stays_undecided(self, late, names, at_s, listed):
        season_ = late(_whole(at_s), names=names)
        season_.lists(*range(1, len(names) + 1), at_s=listed)
        season_.detect()
        assert season_.intro() == []

    def test_others_that_open_on_the_titles_count_without_listings_of_their_own(self, late):
        season_ = late(_whole({1: 600.0, 2: 100.0, 3: 200.0, 4: 300.0}))
        season_.lists(1, at_s=(603.0, 690.0))
        season_.detect()
        assert season_.intro() == [(600, 700)]

    @pytest.mark.parametrize(
        ("theirs", "expected"),
        [((), []), ((2,), []), ((2, 3), [(600, 700)])],
        ids=["nobody says it is", "one", "both"],
    )
    def test_two_others_count_only_where_it_is_their_own_intro(self, late, theirs, expected):
        # Tell Me Lies S01E04: people list a scene there, and its music comes back in two other episodes' scenes.
        season_ = late(_whole({1: 600.0, 2: 100.0, 3: 200.0, 4: None}))
        season_.lists(1, at_s=(603.0, 690.0))
        for number in theirs:
            season_.lists(number, at_s=(number * 100.0 - 100, number * 100.0))
        season_.detect()
        assert season_.intro() == expected

    def test_two_others_whose_intro_is_elsewhere_dont_count(self, late):
        season_ = late(_whole({1: 600.0, 2: 100.0, 3: 200.0, 4: None}))
        season_.lists(1, at_s=(603.0, 690.0))
        season_.lists(2, 3, at_s=(350.0, 440.0))
        season_.detect()
        assert season_.intro() == []

    def test_the_others_titles_are_heard_in_their_own_stretches(self, late):
        season_ = late(_whole({1: 600.0, 2: 800.0, 3: 950.0, 4: 1100.0}))
        for number, at in enumerate((600.0, 800.0, 950.0, 1100.0), 1):
            season_.lists(number, at_s=(at, at + 100))
        audio = season_.detect()
        assert len(audio.stretches) == 4
        assert season_.intro() == [(600, 700)]

    def test_a_long_files_titles_past_its_fingerprinted_start_are_heard(self, late):
        duration_ms = 4_200_000
        season_ = late(_whole(_everywhere(1020.0), duration_ms=duration_ms), duration_ms=duration_ms)
        season_.lists(1, 2, 3, 4, at_s=(1010.0, 1110.0))
        audio = season_.detect()
        assert {path for path, _span in audio.stretches} == set(season_.paths)
        # Before 35% of the file the usual rules decide: the part the listing and the sound share.
        assert season_.intro() == [(1020, 1110)]

    def test_two_others_are_enough_for_titles_that_start_in_the_fingerprinted_opening(self, late):
        # 35% of the file is 462 s: the listing starts before it and ends after it.
        season_ = late(_whole({1: 390.0, 2: 100.0, 3: 200.0, 4: None}))
        season_.lists(1, at_s=(390.0, 490.0))
        before_listening = season_.intro()
        season_.detect()
        assert before_listening and before_listening[0][1] < 470
        assert season_.intro() == [(390, 490)]

    @pytest.mark.parametrize("order", [(1, 2, 3, 4), (4, 3, 2, 1), (2, 4, 1, 3)])
    def test_the_same_season_in_another_order_ends_the_same(self, late, order):
        season_ = late()
        season_.lists(1, 2, 3, 4, at_s=(603.0, 690.0))
        for pass_ in range(2):
            for number in order:
                if pass_ == 0 or season_.due(number):
                    season_.detect(number)
        assert [season_.intro(number) for number in (1, 2, 3, 4)] == [[(600, 700)]] * 4


class TestAShortTitleSoundMostOfTheSeasonPlays:
    """The League S06E12's 5 s card, and Scorpion S04E09's 8 s one in a listing that holds the scene before it."""

    def _answer(self, late, playing, listed, length_s, at_s=300.0, after_35_percent=False, episodes=6):
        at = {n: at_s if n == 1 else 200.0 + 40 * n if n <= playing + 1 else None for n in range(1, episodes + 1)}
        season_ = late(_whole(at, length_s), tuple(f"S01E{n:02d}" for n in range(1, episodes + 1)))
        season_.lists(1, at_s=listed, source="theintrodb")
        season_.detect()
        rec = season_.store.get_file(season_.paths[0])
        ctx = _context(season_.store, season_.paths[0])
        return season_listed.listed_titles(ctx, rec, season_members.enabled_evidence(ctx, rec), late=after_35_percent)

    @pytest.mark.parametrize(
        ("listed", "length_s"), [((300.0, 305.5), 5.5), ((290.0, 309.0), 8.0)], ids=["a-5-s-card", "a-longer-listing"]
    )
    def test_tells_the_titles(self, late, listed, length_s):
        found = self._answer(late, 5, listed, length_s)
        assert (found.start_ms / 1000, found.end_ms / 1000) == pytest.approx((300.0, 300.0 + length_s), abs=1.0)

    @pytest.mark.parametrize(("others_playing", "told"), [(3, False), (5, True)], ids=["3-of-8", "5-of-8"])
    def test_takes_most_of_the_other_episodes(self, late, others_playing, told):
        """Three would do in a season of six; of eight others it takes five."""
        found = self._answer(late, others_playing, (290.0, 309.0), 8.0, episodes=9)
        assert (found is not None) is told

    def test_another_season_playing_it_says_nothing_about_this_one(self, late):
        other = late(_whole(dict.fromkeys(range(1, 5), 300.0), 8.0), tuple(f"S02E{n:02d}" for n in range(1, 5)))
        other.detect()
        assert self._answer(late, 0, (290.0, 309.0), 8.0, episodes=3) is None

    @pytest.mark.parametrize("listed", [(280.0, 308.0), (322.0, 350.0)], ids=["listed-early", "listed-late"])
    def test_the_whole_titles_are_heard_where_the_listing_is_of_another_release(self, late, listed):
        """Pokémon: 30 s of titles listed 22 s off, so only 8 s of them are in what is listed."""
        found = self._answer(late, 5, listed, 30.0)
        assert (found.start_ms / 1000, found.end_ms / 1000) == pytest.approx((300.0, 330.0), abs=1.0)

    def test_a_logo_at_the_start_of_the_file_isnt_the_titles(self, late):
        assert self._answer(late, 5, (0.0, 19.0), 5.0, at_s=8.0) is None

    def test_the_other_episodes_own_intros_go_first(self, late, monkeypatch):
        """The White Lotus S03E03: they tell the whole titles, of which the listing holds the second half."""
        whole = Candidate(MarkerType.INTRO, 270_000, 308_000, Source.SEASON_AUDIO)
        monkeypatch.setattr(season_listed, "known_titles", lambda *_args: whole)
        assert self._answer(late, 5, (290.0, 309.0), 8.0) is None

    def test_the_end_of_the_other_episodes_titles_goes_first(self, late, monkeypatch):
        monkeypatch.setattr(season_listed, "ending_as_known_titles", lambda *_args: (285_000, 308_000))
        found = self._answer(late, 5, (290.0, 309.0), 8.0)
        assert (found.start_ms, found.end_ms) == (285_000, 308_000)

    def test_an_early_intro_of_theirs_says_nothing_about_a_late_listing(self, late, monkeypatch):
        early = Candidate(MarkerType.INTRO, 270_000, 308_000, Source.SEASON_AUDIO)
        monkeypatch.setattr(season_listed, "known_titles", lambda *_args: early)
        found = self._answer(late, 5, (590.0, 609.0), 8.0, at_s=600.0, after_35_percent=True)
        assert (found.start_ms / 1000, found.end_ms / 1000) == pytest.approx((600.0, 608.0), abs=1.0)


class TestTheNameWhereAnIntroIsListedLate:
    """Scorpion S04E03: no other episode has the sound of what is listed after 35% of the file."""

    LISTED = (600.0, 610.0)

    def _detect(self, late, words, source="theintrodb"):
        season_ = late(_whole(dict.fromkeys(range(1, 5))))
        if source == "chapters":
            chapter = Candidate(MarkerType.INTRO, 600_000, 610_000, Source.CHAPTERS)
            file_id = season_.store.get_file(season_.paths[0]).id
            season_.store.replace_evidence(file_id, Source.CHAPTERS, [chapter], version=CHAPTER_RULES_VERSION)
        else:
            season_.lists(1, at_s=self.LISTED, source=source)
        self.sources = (*ONLINE, "chapters", "season_audio")
        season_.detect(audio=season_.audio(words=words), sources=self.sources)
        return season_

    @pytest.mark.parametrize("source", ["theintrodb", "chapters"])
    def test_a_card_with_only_the_name_tells_it(self, late, source):
        season_ = self._detect(late, lambda _path: [[]] * 4 + [["SHOW"]] * 5, source)
        decision = _decide(season_.store, season_.paths[0], sources=self.sources)[MarkerType.INTRO]
        assert decision.rule is Rule.LATE_NAME
        marker = decision.markers[0]
        assert self.LISTED[0] * 1000 <= marker.start_ms < marker.end_ms <= self.LISTED[1] * 1000

    def test_a_job_without_season_audio_keeps_it_and_takes_no_new_one(self, late):
        season_ = self._detect(late, lambda _path: [[]] * 4 + [["SHOW"]] * 5)
        store, path = season_.store, season_.paths[0]
        without = dict(sources=self.sources, detectors=())
        assert _decide(store, path, **without)[MarkerType.INTRO].markers == ()
        decided = _decide(store, path, sources=self.sources)
        store.save_decisions(store.get_file(path).id, decided, settings_fingerprint="s")
        assert _decide(store, path, **without)[MarkerType.INTRO].markers == decided[MarkerType.INTRO].markers

    def test_the_card_is_stored_beside_the_short_opening_it_says_nothing_about(self, late):
        """The opening shows no name, so the listings are read too."""
        season_ = late(_whole(_everywhere(2.0), 15.0))
        season_.lists(1, at_s=self.LISTED, source="theintrodb")

        def words(_path: str) -> list[list[str]]:
            read_from_s = audio.read[-1][2].get("start_s", 0.0)
            return [[]] * 4 + [["SHOW"]] * 5 if read_from_s > 500 else []

        audio = season_.audio(words=words)
        season_.detect(audio=audio)
        evidence = season_.store.get_evidence(season_.store.get_file(season_.paths[0]).id)
        found = [c for c in evidence if c.source is Source.SEASON_AUDIO]
        assert [(c.start_ms < 30_000, bool(c.shows_name)) for c in found] == [(True, False), (False, True)]

    def test_it_doesnt_stop_the_search_for_the_openings_titles(self, late, monkeypatch):
        """The season's pictures can show a card early in the episode too."""
        early = season_listed.ToRead(30.0, 40.0, lambda _shown: IntroSegment(30.0, 40.0, 0))
        monkeypatch.setattr(season, "_pictures_can_tell", lambda *_args: True)
        monkeypatch.setattr(season, "_read_pictures", lambda *_args: True)
        monkeypatch.setattr(season, "_beside_shared_pictures", lambda *_args: iter([early]))
        season_ = self._detect(late, lambda _path: [[]] * 4 + [["SHOW"]] * 5)
        evidence = season_.store.get_evidence(season_.store.get_file(season_.paths[0]).id)
        found = [c for c in evidence if c.source is Source.SEASON_AUDIO]
        assert [c.start_ms >= 600_000 for c in found] == [False, True]

    @pytest.mark.parametrize("beside", [True, False], ids=["unread-pictures", "nothing-to-read"])
    def test_it_doesnt_hide_the_openings_unread_pictures_from_the_due_check(self, late, monkeypatch, beside):
        season_ = self._detect(late, lambda _path: [[]] * 4 + [["SHOW"]] * 5)
        unread = [season_listed.ToRead(30.0, 40.0, lambda _shown: None)] if beside else []
        monkeypatch.setattr(season, "_pictures_can_tell", lambda *_args: True)
        monkeypatch.setattr(season, "_pictures_wanted", lambda *_args: None)
        monkeypatch.setattr(season, "_beside_shared_pictures", lambda *_args: iter(unread))
        path = season_.paths[0]
        ctx = _context(season_.store, path, sources=self.sources)
        assert season.season_audio_needs_worker(season_.store.get_file(path), ctx) is beside

    def test_each_of_two_stored_answers_keeps_its_times(self, late):
        season_ = late()
        rec, ctx = season_.store.get_file(season_.paths[0]), _context(season_.store, season_.paths[0])
        opening = Candidate(MarkerType.INTRO, 2_000, 17_000, Source.SEASON_AUDIO)
        card = Candidate(MarkerType.INTRO, 602_000, 608_000, Source.SEASON_AUDIO, shows_name=True)
        season_.store.replace_evidence(
            rec.id, Source.SEASON_AUDIO, [opening, card], version=season_files.SEASON_AUDIO_ANSWER_VERSION
        )
        for stored in (opening, card):
            moved = replace(stored, start_ms=stored.start_ms + 100, end_ms=stored.end_ms - 100)
            again = season._with_stored_times(ctx, rec, moved)
            assert (again.start_ms, again.end_ms) == (stored.start_ms, stored.end_ms)

    def test_a_card_starts_no_earlier_than_its_listing(self):
        shown = season.title_text.NameShown([599.5, 600.0, 601.0], [])
        assert season_listed.titles_listed(IntroSegment(600.0, 610.0, 0), shown, alone=True).start_s == 600.0

    @pytest.mark.parametrize("words", [[], [["SHOW", "CITY POLICE DEPARTMENT"]] * 5], ids=["nothing", "on a sign"])
    def test_without_such_a_card_it_stays_undecided(self, late, words):
        season_ = self._detect(late, lambda _path: words)
        assert _decide(season_.store, season_.paths[0], sources=self.sources)[MarkerType.INTRO].markers == ()

    def test_the_frames_arent_read_when_the_sound_tells(self, late):
        season_ = late()
        season_.lists(1, 2, 3, 4, at_s=(603.0, 690.0))
        assert season_.detect().read == []


class TestListeningWhereListed:
    def test_a_file_without_a_late_listing_runs_no_more_ffmpeg(self, late):
        season_ = late()
        season_.lists(1, at_s=(100.0, 160.0))
        audio = season_.detect()
        assert audio.stretches == [] and audio.computed == []
        rec = season_.store.get_file(season_.paths[0])
        stored = season_.store.get_detector_run(rec.id, Source.SEASON_AUDIO)
        assert stored.partition("~")[2].partition("|")[0] == ""
        assert season_.due() is False

    def test_a_stretch_is_read_once_even_when_the_listing_moves_a_little(self, late):
        season_ = late()
        season_.lists(1, at_s=(603.0, 690.0))
        assert [span for _path, span in season_.detect().stretches] == [(570.0, 150.0)]
        season_.lists(1, at_s=(606.0, 688.0))
        assert season_.detect().stretches == []

    def test_the_other_episodes_stretches_are_read_only_beside_its_own(self, late):
        season_ = late()
        season_.lists(2, at_s=(603.0, 690.0))
        assert season_.detect(1).stretches == []
        season_.lists(1, at_s=(603.0, 690.0))
        assert sorted(path for path, _span in season_.detect(1).stretches) == season_.paths[:2]

    def test_a_stretch_that_cant_be_read_keeps_the_answer_and_is_tried_again_a_day_later(self, late):
        season_ = late(_whole(_everywhere(100.0)))
        season_.lists(1, at_s=(603.0, 690.0))
        season_.detect(audio=season_.audio(fail_stretches={season_.paths[0]}))
        rec = season_.store.get_file(season_.paths[0])
        assert [c.source for c in season_.store.get_evidence(rec.id) if c.source is Source.SEASON_AUDIO]
        assert season_.due() is False
        assert season_.due(later=timedelta(days=1, minutes=1)) is True

    def test_another_episodes_unread_stretch_is_tried_again_a_day_later_and_blames_only_itself(self, late):
        season_ = late(_whole({1: 600.0, 2: 800.0, 3: 950.0, 4: 1100.0}))
        for number, at in enumerate((600.0, 800.0, 950.0, 1100.0), 1):
            season_.lists(number, at_s=(at, at + 100))
        unreadable = season_.paths[1]
        season_.detect(1, audio=season_.audio(fail_stretches={unreadable}))
        rec = season_.store.get_file(unreadable)
        identity = FileIdentity(rec.canonical_path, rec.size, rec.mtime_ns)
        assert season_.store.member_fingerprint_failed_at(identity) is None
        # Another episode's step doesn't try it again the same day.
        assert unreadable not in [path for path, _span in season_.detect(3).stretches]
        assert season_.due(1) is False
        assert season_.due(1, later=timedelta(days=1, minutes=1)) is True

    @pytest.mark.parametrize(("number", "needs"), [(2, True), (3, False)], ids=["its own stretch", "another's"])
    def test_only_its_own_stretch_that_failed_lately_takes_a_worker(self, late, number, needs):
        # The step reads the episode's own stretch again whatever failed before, and that is ffmpeg.
        season_ = late(_whole({1: 600.0, 2: 800.0, 3: 950.0, 4: 1100.0}))
        for listed, at in enumerate((600.0, 800.0, 950.0, 1100.0), 1):
            season_.lists(listed, at_s=(at, at + 100))
        for run in (1, 2, 3):
            season_.detect(run, audio=season_.audio(fail_stretches={season_.paths[1]}))
        path = season_.paths[number - 1]
        with season_.audio():
            rec, ctx = season_.store.get_file(path), _context(season_.store, path)
            assert season.season_audio_needs_worker(rec, ctx) is needs

    @pytest.mark.parametrize(("heard", "read"), [(True, False), (False, True)], ids=["heard", "not heard"])
    def test_its_pictures_are_read_only_when_the_late_titles_arent_heard(self, late, heard, read):
        season_ = late(_whole({1: 600.0 if heard else None, 2: 600.0, 3: 600.0, 4: 600.0}))
        season_.lists(1, 2, 3, 4, at_s=(603.0, 690.0))
        for path in season_.paths[1:]:
            _know(season_.store, path, (100.0, 160.0))
        audio = season_.detect()
        assert (season_.paths[0] in [path for path, *_rest in audio.decoded]) is read

    def test_it_is_due_when_another_episode_gets_a_late_listing(self, late):
        season_ = late()
        season_.lists(1, at_s=(603.0, 690.0))
        season_.detect()
        assert season_.due() is False
        season_.lists(2, at_s=(603.0, 690.0))
        assert season_.due() is True

    def test_it_is_due_when_a_listing_arrives(self, late):
        season_ = late()
        season_.detect()
        season_.lists(1, at_s=(603.0, 690.0))
        assert season_.due() is True

    @pytest.mark.parametrize(("context", "due"), [({}, False), ({"redo_older": True}, True), ({"force": True}, True)])
    def test_an_answer_from_before_listings_were_listened_to_waits_for_a_redo(self, late, context, due):
        season_ = late(_whole(_everywhere(100.0)))
        season_.detect()
        rec = season_.store.get_file(season_.paths[0])
        stored = season_.store.get_detector_run(rec.id, Source.SEASON_AUDIO)
        set_detector_run(season_.store, rec.id, Source.SEASON_AUDIO, stored.replace("~", ""))
        season_.lists(1, at_s=(603.0, 690.0))
        assert season_.due(**context) is due

    def test_an_older_answer_that_found_no_titles_is_due_when_the_listing_arrives(self, late):
        season_ = late()
        season_.detect()
        rec = season_.store.get_file(season_.paths[0])
        stored = season_.store.get_detector_run(rec.id, Source.SEASON_AUDIO)
        set_detector_run(season_.store, rec.id, Source.SEASON_AUDIO, stored.replace("~", ""))
        season_.lists(1, at_s=(603.0, 690.0))
        assert season_.due() is True

    def test_it_takes_a_worker_until_the_stretches_are_read(self, late):
        season_ = late()
        season_.lists(1, at_s=(603.0, 690.0))
        rec = season_.store.get_file(season_.paths[0])

        def needs():
            with season_.audio():
                return season.season_audio_needs_worker(rec, _context(season_.store, season_.paths[0]))

        assert needs() is True
        season_.detect()
        assert needs() is False

    @pytest.mark.parametrize("listed", [True, False])
    def test_only_an_episode_listed_past_the_opening_saves_the_step(self, late, listed):
        season_ = late()
        if listed:
            season_.lists(1, at_s=(603.0, 690.0))
        season_.detect()
        steps = season_.store.get_detector_steps(season_.store.get_file(season_.paths[0]).id, Source.SEASON_AUDIO)
        assert ("listed_times" in steps) is listed

    def test_a_cancel_stops_before_the_next_stretch(self, late):
        season_ = late()
        season_.lists(1, 2, 3, at_s=(603.0, 690.0))
        audio = season_.audio()
        with pytest.raises(pipeline_context.DetectorUnavailableError):
            season_.detect(audio=audio, cancel_check=lambda: bool(audio.stretches))
        assert len(audio.stretches) == 1


class TestListedStretches:
    def _spots(self, store, episodes, *listed, duration_ms=DUR, source=Source.INTRODB, sources=(*ONLINE, "chapters")):
        path = episodes("S01E01")[0]
        stat = os.stat(path)
        rec = store.upsert_file(
            FileIdentity(path, stat.st_size, stat.st_mtime_ns),
            duration_ms=duration_ms,
            season_key=os.path.dirname(path),
            is_movie=False,
        )
        found = [Candidate(MarkerType.INTRO, int(a * 1000), int(b * 1000), source) for a, b in listed]
        store.replace_evidence(rec.id, source, found)
        return season_openings.listed_spots(_context(store, path, sources=sources), rec)

    def test_widened_onto_the_grid(self, store, episodes):
        assert self._spots(store, episodes, (603, 690)) == ((570.0, 150.0),)

    def test_kept_inside_the_file(self, store, episodes):
        assert self._spots(store, episodes, (1250, 1300)) == ((1200.0, 121.0),)

    def test_overlapping_ones_are_one_and_no_more_than_three(self, store, episodes):
        listed = [(500, 520), (540, 560), (700, 720), (850, 870), (1000, 1020)]
        assert self._spots(store, episodes, *listed) == ((450.0, 150.0), (660.0, 90.0), (810.0, 90.0))

    def test_a_long_files_early_listing_past_15_minutes_counts(self, store, episodes):
        assert self._spots(store, episodes, (1020, 1110), duration_ms=4_200_000) == ((990.0, 150.0),)

    @pytest.mark.parametrize(
        ("listed", "kwargs"),
        [
            ((100, 190), {}),
            ((600, 604), {}),
            ((600, 1000), {}),
            ((100, 190), {"source": Source.CHAPTERS}),
            ((600, 690), {"source": Source.SERVER_MARKERS, "sources": (*ONLINE, "chapters", "server_markers")}),
            ((600, 690), {"sources": ("theintrodb",)}),
        ],
        ids=["early", "too short", "too long", "early chapter", "a server's marker", "source off"],
    )
    def test_nothing_to_listen_to(self, store, episodes, listed, kwargs):
        assert self._spots(store, episodes, listed, **kwargs) == ()


class TestPipelineLateIntro:
    def test_season_audio_runs_for_a_chapter_decided_alone_with_an_unheard_late_listing(self, late):
        season_ = late()
        season_.detect()
        season_.lists(1, at_s=(603.0, 690.0))
        rec = season_.store.get_file(season_.paths[0])
        ctx = _context(season_.store, season_.paths[0])
        chapter = Marker(MarkerType.INTRO, 10_000, 70_000, ("chapters",))
        decided = {MarkerType.INTRO: TypeDecision(MarkerType.INTRO, DecisionStatus.DECIDED, (chapter,), None, "x")}
        pending = functools.partial(
            pipeline_detectors.detector_pending,
            ctx,
            rec,
            season_spec(),
            decided,
            frozenset({MarkerType.INTRO}),
            refresh=False,
        )
        assert pending() is True
        season_.detect()
        assert pending() is False

    def test_a_job_without_season_audio_keeps_the_intro_the_sound_decided_and_takes_no_new_one(self, late):
        season_ = late()
        season_.lists(1, 2, 3, 4, at_s=(603.0, 690.0))
        season_.detect()
        path = season_.paths[0]
        assert _intro(season_.store, path, detectors=()) == []
        rec = season_.store.get_file(path)
        season_.store.save_decisions(rec.id, _decide(season_.store, path), settings_fingerprint="f")
        assert _intro(season_.store, path, detectors=()) == [(600, 700)]

    @pytest.mark.parametrize(
        ("chapter_s", "expected"), [(None, (600, 690)), ((10.0, 70.0), (600, 690))], ids=["none", "chapter alone"]
    )
    def test_two_late_sources_decide_without_the_sound(self, late, chapter_s, expected):
        season_ = late()
        path = season_.paths[0]
        season_.lists(1, at_s=(600.0, 690.0), source="introdb")
        rec = season_.store.get_file(path)
        season_.store.replace_evidence(
            rec.id, Source.SKIPDB, [Candidate(MarkerType.INTRO, 600_300, 690_300, Source.SKIPDB)]
        )
        if chapter_s is not None:
            chapter = Candidate(MarkerType.INTRO, int(chapter_s[0] * 1000), int(chapter_s[1] * 1000), Source.CHAPTERS)
            season_.store.replace_evidence(rec.id, Source.CHAPTERS, [chapter])
        sources = (*ONLINE, "chapters", "season_audio")
        assert _intro(season_.store, path, sources=sources, detectors=()) == [expected]

    def test_the_pause_reaches_each_stretch(self, late):
        season_ = late()
        season_.lists(1, 2, at_s=(603.0, 690.0))
        paused = MagicMock(return_value=False)
        audio = season_.detect(pause_check=paused)
        assert len(audio.stretches) == 2
        assert [run["pause_check"] for run in audio.worker] == [paused] * 2
