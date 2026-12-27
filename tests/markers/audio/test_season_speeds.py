"""Seasons mixing frame rates, and openings cut at a card the episodes share."""

from __future__ import annotations

import os
import re
import sqlite3
import threading
import zlib
from unittest.mock import patch

import pytest

from media_preview_generator import shutdown
from media_preview_generator.marker_types import FileIdentity, Marker, MarkerType, Source
from media_preview_generator.markers import (
    pipeline_context,
)
from media_preview_generator.markers.audio import (
    POINT_S,
    fingerprint,
    matcher,
    season,
    season_clock,
    season_matching,
    season_members,
    season_pairs,
)
from media_preview_generator.markers.decide_model import DecisionStatus
from media_preview_generator.markers.outcomes import FileOutcome
from media_preview_generator.media.ffprobe import ProbeError, ProbeStalledError
from tests.markers.audio.helpers import (
    EARLY_OFFSETS,
    INTRO,
    N_POINTS,
    OFFSETS,
    SEASON_RAW,
    SIL,
    Audio,
    early_points,
    fake_points,
    noise,
    planted_ms,
)
from tests.markers.audio.season_helpers import (
    _constant_then_intro,
    _detect_and_store,
    _early_ms,
    _evidence,
    _introdb_answer,
    _store_fingerprint,
    season_context,
)
from tests.markers.audio.store_helpers import on_disk_identity, record, set_fingerprint, store_fingerprint
from tests.markers.fakes import ready_publisher
from tests.markers.pipeline_helpers import _run

FILM = 24000 / 1001


TO_FILM = FILM / 25  # a 25 fps episode's own seconds per second at film speed


TO_PAL = 25 / FILM  # a film-rate episode's own seconds per second at 25 fps


# The theme as a 25 fps release fingerprints it: 4.3 % fast and pitched up, so nothing like the film-rate recording.
SPED_UP = noise(25, 240)


CLOCK_AT = (
    2400  # where a retimed fingerprint holds the theme, in points at its group's speed: about 5 min in, as Bones's
)


def _episode_code(path: str) -> str:
    return re.search(r"S\d\dE\d\d", path).group(0)


def speed_points(pal):
    """Own-speed fingerprints: film-rate episodes hold the theme at OFFSETS, the 25 fps ones (``pal``) the sped-up
    one."""

    def points(path):
        body = fake_points(path)
        if path in pal:
            at = OFFSETS[_episode_code(path)]
            body[at : at + 240] = SPED_UP
        return body

    return points


def retimed_points(path, retime, at=CLOCK_AT):
    """A retimed fingerprint: slowed to film speed it holds the film-rate theme, sped up to 25 fps the sped-up one.

    Its noise is seeded from the file's name, not its tmp path: a seed that changed with every run made about 1 run
    in 100 fail, when the noise next to the theme matched a partner's within the matcher's 3.5 s gap and stretched
    the run."""
    body = noise(zlib.crc32(os.path.basename(path).encode()) ^ 0x5A5A, N_POINTS)
    body[at : at + 240] = INTRO if retime < 1 else SPED_UP
    return body


def own_ms(retime, at=CLOCK_AT):
    """Where a retimed fingerprint's theme plays in the file's own milliseconds."""
    return round(at * POINT_S * retime * 1000), round((at + 239) * POINT_S * retime * 1000)


class TestCutAtASharedCard:
    """Openings whose music runs on into the show, taken up to the last card their partners share, in the app: looked
    for on a worker, the cards cached in markers.db beside the shares."""

    @staticmethod
    def _cards(asked, before_end_s=5.0):
        def cards(target, partner, start_s, end_s, _offset_s):
            asked.append((target, partner))
            return (start_s + 3.0, end_s - before_end_s)

        return cards

    def test_the_opening_ends_at_the_card_and_the_cards_are_looked_for_once(self, store, show):
        e1, e2, e3 = show(1, 3)
        asked = []
        with Audio(points=early_points, share=lambda *_args: 0.0, cards=self._cards(asked)) as audio:
            _run(season_context(store, e1), e1, {"plex-1": ready_publisher()}, stage="process")
            (found,) = _evidence(store, e1, Source.SEASON_AUDIO)
            start = _early_ms(e1)
            assert found.start_ms == pytest.approx(start, abs=500)
            assert found.end_ms == pytest.approx(start + 239 * POINT_S * 1000 - 5000, abs=500)
            assert sorted(asked) == [(e1, e2), (e1, e3)]
            rec = store.get_file(e1)
            assert season.season_audio_needs_worker(rec, season_context(store, e1)) is False
            shares = len(audio.compared)
            assert _detect_and_store(season_context(store, e1), rec) == [found]
            assert len(asked) == 2 and len(audio.compared) == shares

            # Shares an earlier build cached have no cards beside them.
            store._conn.execute("UPDATE season_end_pictures SET card_ends = NULL")
            assert season.season_audio_needs_worker(rec, season_context(store, e1)) is True
            assert _detect_and_store(season_context(store, e1), rec) == [found]
            assert len(asked) == 4 and len(audio.compared) == shares

    def test_without_a_shared_card_there_is_no_intro(self, store, show):
        e1, *_others = show(1, 3)
        with Audio(points=early_points, share=lambda *_args: 0.0):
            _run(season_context(store, e1), e1, {"plex-1": ready_publisher()}, stage="process")
        assert _evidence(store, e1, Source.SEASON_AUDIO) == []

    def test_a_retimed_episodes_card_is_in_its_own_seconds(self, store, show):
        early = round(25.0 / POINT_S)
        e1, e2, e3, e4 = show(1, 4)
        rates = {e1: FILM, e2: FILM, e3: FILM, e4: 25.0}

        def early_retimed(path, retime):
            return retimed_points(path, retime, at=early)

        with Audio(points=speed_points({e4}), rates=rates, retimed=early_retimed, share=lambda *_args: 0.0,
                   cards=self._cards([])) as audio:  # fmt: skip
            _run(
                season_context(store, e4), e4, {"plex-1": ready_publisher()}, stage="process", probe_effect=audio.probe
            )
        (found,) = _evidence(store, e4, Source.SEASON_AUDIO)
        start, end = own_ms(TO_FILM, at=early)
        assert found.start_ms == pytest.approx(start, abs=500) and found.end_ms == pytest.approx(end - 5000, abs=300)


class TestMixedSpeeds:
    """A season mixing 25 fps releases with film-rate ones (Bones S05-S08: FUZEER WEB at 25 fps beside 23.976
    Blu-rays). The files that play at another speed than most of the group are fingerprinted with their audio
    retimed to it, and what they match is read back at their own speed."""

    def test_a_25_fps_episode_among_film_rate_ones_matches_its_audio_slowed_to_film_speed(self, store, show):
        e1, e2, e3, e4 = show(1, 4)
        rates = {e1: FILM, e2: FILM, e3: FILM, e4: 25.0}
        with Audio(points=speed_points({e4}), rates=rates, retimed=retimed_points) as audio:
            out, _ = _run(season_context(store, e4), e4, {"plex-1": ready_publisher()}, stage="process",
                          probe_effect=audio.probe)  # fmt: skip
        assert audio.retimes == [(e4, pytest.approx(TO_FILM))]
        (cand,) = _evidence(store, e4, Source.SEASON_AUDIO)
        start, end = own_ms(TO_FILM)
        assert abs(cand.start_ms - start) <= 500 and abs(cand.end_ms - end) <= 500
        assert cand.origin == "3/3"
        assert out.outcome_key == FileOutcome.PUBLISHED.value
        assert store.get_markers(store.get_file(e4).id)[MarkerType.INTRO][0] == Marker(
            MarkerType.INTRO, cand.start_ms, cand.end_ms, ("season_audio",)
        )

    def test_a_film_rate_episode_among_25_fps_ones_matches_its_audio_sped_up(self, store, show):
        e1, e2, e3, e4 = show(1, 4)
        rates = {e1: 25.0, e2: 25.0, e3: 25.0, e4: FILM}
        with Audio(points=speed_points({e1, e2, e3}), rates=rates, retimed=retimed_points) as audio:
            _run(
                season_context(store, e4), e4, {"plex-1": ready_publisher()}, stage="process", probe_effect=audio.probe
            )
        assert audio.retimes == [(e4, pytest.approx(TO_PAL))]
        (cand,) = _evidence(store, e4, Source.SEASON_AUDIO)
        start, end = own_ms(TO_PAL)
        assert abs(cand.start_ms - start) <= 500 and abs(cand.end_ms - end) <= 500
        assert cand.origin == "3/3"

    def test_the_film_rate_episodes_count_the_retimed_one_as_support(self, store, show):
        e1, e2, e3, e4 = show(1, 4)
        rates = {e1: FILM, e2: FILM, e3: FILM, e4: 25.0}
        with Audio(points=speed_points({e4}), rates=rates, retimed=retimed_points) as audio:
            _run(
                season_context(store, e1), e1, {"plex-1": ready_publisher()}, stage="process", probe_effect=audio.probe
            )
        (cand,) = _evidence(store, e1, Source.SEASON_AUDIO)
        start, end = planted_ms(e1)
        assert abs(cand.start_ms - start) <= 500 and abs(cand.end_ms - end) <= 500
        assert cand.origin == "3/3"
        assert audio.retimes == [(e4, pytest.approx(TO_FILM))]

    def test_a_film_rate_re_encode_whose_audio_was_never_sped_up_is_matched_as_it_plays(self, store, show):
        # RuPaul's Drag Race UK S08E04: a native 25 fps show whose AMZN release is 23.976 fps with the audio untouched.
        # Sped up to 25 fps it matched nothing; as it plays it matched the 25 fps copy of the episode 897 of 900 s.
        e1, e2, e3, e4 = show(1, 4)
        rates = {e1: 25.0, e2: 25.0, e3: 25.0, e4: FILM}
        with Audio(points=fake_points, rates=rates, retimed=retimed_points) as audio:
            out, _ = _run(season_context(store, e4), e4, {"plex-1": ready_publisher()}, stage="process",
                          probe_effect=audio.probe)  # fmt: skip
        assert audio.retimes == [(e4, pytest.approx(TO_PAL))]  # made, to hear which speed its audio plays at
        (cand,) = _evidence(store, e4, Source.SEASON_AUDIO)
        start, end = planted_ms(e4)
        assert abs(cand.start_ms - start) <= 500 and abs(cand.end_ms - end) <= 500  # its own seconds, not stretched
        assert cand.origin == "3/3"
        assert out.outcome_key == FileOutcome.PUBLISHED.value

    def test_the_25_fps_episodes_count_a_re_encode_at_its_own_speed_as_support(self, store, show):
        e1, e2, e3, e4 = show(1, 4)
        rates = {e1: 25.0, e2: 25.0, e3: 25.0, e4: FILM}
        with Audio(points=fake_points, rates=rates, retimed=retimed_points) as audio:
            _run(
                season_context(store, e1), e1, {"plex-1": ready_publisher()}, stage="process", probe_effect=audio.probe
            )
        (cand,) = _evidence(store, e1, Source.SEASON_AUDIO)
        start, end = planted_ms(e1)
        assert abs(cand.start_ms - start) <= 500 and abs(cand.end_ms - end) <= 500
        assert cand.origin == "3/3"
        a, d = store.get_file(e1), store.get_file(e4)
        # Matched as it plays: the pair's answer is the one cached at both files' own speed.
        assert store.get_season_pair(a.id, d.id, season_clock.PAIR_RUNS_VERSION) is not None

    def test_a_group_at_one_speed_fingerprints_nothing_retimed(self, store, show):
        paths = show(1, 4)
        with Audio(points=speed_points(set(paths)), rates=dict.fromkeys(paths, 25.0)) as audio:
            _run(season_context(store, paths[0]), paths[0], {"plex-1": ready_publisher()}, stage="process",
                 probe_effect=audio.probe)  # fmt: skip
        assert audio.retimes == []
        (cand,) = _evidence(store, paths[0], Source.SEASON_AUDIO)
        assert cand.origin == "3/3"
        assert all(store.get_frame_rate(store.get_file(p).id) == (True, 25.0) for p in paths)

    @pytest.mark.parametrize("rate", [None, 29.97, 50.0], ids=["unknown", "29.97", "50"])
    def test_a_file_of_unknown_or_other_rate_is_matched_as_it_plays(self, store, show, rate):
        e1, e2, e3, e4 = show(1, 4)
        rates = {e1: FILM, e2: FILM, e3: FILM, e4: rate}
        with Audio(points=speed_points({e4}), rates=rates, retimed=retimed_points) as audio:
            _run(
                season_context(store, e1), e1, {"plex-1": ready_publisher()}, stage="process", probe_effect=audio.probe
            )
        assert audio.retimes == []
        (cand,) = _evidence(store, e1, Source.SEASON_AUDIO)
        assert cand.origin == "2/3"

    def test_both_speeds_of_a_pair_are_cached_and_never_matched_again(self, store, show):
        e1, e2, e3, e4 = show(1, 4)
        rates = {e1: FILM, e2: FILM, e3: FILM, e4: 25.0}
        ctx = season_context(store, e4)
        with Audio(points=speed_points({e4}), rates=rates, retimed=retimed_points) as audio:
            _run(ctx, e4, {"plex-1": ready_publisher()}, stage="process", probe_effect=audio.probe)
            with patch.object(matcher, "pair_runs", side_effect=AssertionError("recomputed")):
                _detect_and_store(ctx, store.get_file(e4))
        a, d = store.get_file(e1), store.get_file(e4)
        clock = season_clock.SeasonClock(FILM, {e4: TO_FILM})
        assert store.get_season_pair(a.id, d.id, season_clock.PAIR_RUNS_VERSION) == []  # as it plays: nothing
        assert store.get_season_pair(a.id, d.id, clock.pair_version(e1, e4))  # slowed to film speed: the theme

    def test_telling_a_siblings_speed_from_a_pair_too_slow_to_match_inline_needs_a_worker(self, store, show):
        e1, e2, e3, e4 = show(1, 4)
        own = {
            e1: fake_points(e1),
            e2: _constant_then_intro(1, 0x12345678, gap=40),
            e3: fake_points(e3),
            e4: _constant_then_intro(2, 0x12345678, gap=60),  # with e2: millions of value matches, and a shared intro
        }
        recs = {path: _store_fingerprint(store, path, points) for path, points in own.items()}
        for path, rate in {e1: FILM, e2: FILM, e3: FILM, e4: 25.0}.items():
            store.set_frame_rate(recs[path].id, rate, identity=(recs[path].size, recs[path].mtime_ns))
        fourth = recs[e4]
        set_fingerprint(store, fourth, retimed_points(e4, TO_FILM), window=fingerprint.fingerprint_window(TO_FILM))
        assert season_matching.slow_to_match(own[e2], own[e4])
        assert season.season_audio_needs_worker(recs[e1], season_context(store, e1)) is True
        second = recs[e2]
        store.set_season_pair(second.id, fourth.id, season_clock.PAIR_RUNS_VERSION, [],
                              identity_a=(second.size, second.mtime_ns), identity_b=(fourth.size, fourth.mtime_ns))  # fmt: skip
        assert season.season_audio_needs_worker(recs[e1], season_context(store, e1)) is False

    def test_a_file_is_retimed_only_when_its_retimed_audio_matches_more_of_the_group(self):
        clock = season_clock.SeasonClock(FILM, {"/d": TO_FILM, "/e": TO_FILM, "/f": TO_FILM})
        references = ["/a", "/b", "/c"]
        heard = {
            ("/d", False): {"/a"},  # a stray match as it plays; slowed to film speed it matches all three
            ("/d", True): {"/a", "/b", "/c"},
            ("/e", False): {"/a", "/b"},  # its audio plays at the group's speed: only its frame rate differs
            ("/e", True): set(),
            ("/f", False): set(),  # matches nothing either way: left as it plays
            ("/f", True): set(),
        }
        settled = season_clock.clock_by_audio(
            clock, references, lambda path, retimed, ref: ref in heard[(path, retimed)]
        )
        assert settled == season_clock.SeasonClock(FILM, {"/d": TO_FILM})

    def test_a_group_whose_files_all_play_at_one_speed_by_ear_retimes_nothing(self):
        clock = season_clock.SeasonClock(25.0, {"/d": TO_PAL})
        settled = season_clock.clock_by_audio(clock, ["/a", "/b"], lambda path, retimed, ref: not retimed)
        assert settled.factors == {} and settled.pair_version("/a", "/d") == season_clock.PAIR_RUNS_VERSION

    @pytest.mark.parametrize(("first", "silent", "heard"), [(True, False, True), (True, True, False),
                                                           (False, False, True), (False, True, False)])  # fmt: skip
    def test_a_run_over_silence_is_not_heard(self, first, silent, heard):
        # Silence fingerprints to one value whatever the speed, so it matches both ways and tells nothing.
        points = noise(5, 1_000)
        if silent:
            points[100:300] = SIL
        at = (100 * POINT_S, 299 * POINT_S)
        run = matcher.Run(*at, 0.0, 24.6) if first else matcher.Run(0.0, 24.6, *at)
        assert season_clock.heard_in([run], points, first=first) is heard
        assert season_clock.heard_in([], points, first=first) is False

    def test_each_sides_speed_names_its_pairs_version(self):
        film, pal = (
            season_clock.SeasonClock(FILM, {"/b": TO_FILM, "/c": TO_FILM}),
            season_clock.SeasonClock(25.0, {"/b": TO_PAL, "/c": TO_PAL}),
        )
        versions = [
            clock.pair_version(x, y) for clock in (film, pal) for x, y in (("/b", "/a"), ("/a", "/b"), ("/b", "/c"))
        ]
        assert len(set(versions)) == 6  # one retimed side either way round, or both, at either speed
        own = season_clock.PAIR_RUNS_VERSION
        assert (
            film.pair_version("/a", "/d")
            == pal.pair_version("/a", "/d")
            == season_clock.SeasonClock().pair_version("/a", "/b")
            == own
        )
        assert own not in versions

    def test_a_pair_with_both_sides_retimed_is_matched_and_cached_at_the_groups_speed(self, store, show):
        # Two film-rate episodes in a season of 25 fps ones: both are sped up, and their own pair is matched sped up.
        e1, e2, e3, e4, e5 = show(1, 5)
        rates = {e1: FILM, e2: FILM, e3: 25.0, e4: 25.0, e5: 25.0}
        with Audio(points=speed_points({e3, e4, e5}), rates=rates, retimed=retimed_points) as audio:
            _run(
                season_context(store, e1), e1, {"plex-1": ready_publisher()}, stage="process", probe_effect=audio.probe
            )
        assert sorted(audio.retimes) == [(e1, pytest.approx(TO_PAL)), (e2, pytest.approx(TO_PAL))]
        (cand,) = _evidence(store, e1, Source.SEASON_AUDIO)
        assert cand.origin == "4/4"
        start, end = own_ms(TO_PAL)
        assert abs(cand.start_ms - start) <= 500 and abs(cand.end_ms - end) <= 500
        both = season_clock.SeasonClock(25.0, {e1: TO_PAL, e2: TO_PAL}).pair_version(e1, e2)
        a, b = store.get_file(e1), store.get_file(e2)
        assert store.get_season_pair(a.id, b.id, both) is not None

    def test_a_sibling_whose_rate_turns_out_to_be_25_fps_is_matched_again_retimed(self, store, show):
        # e5 is a 25 fps release whose rate wasn't known when e4 was matched: then it was matched as it plays.
        e1, e2, e3, e4, e5 = show(1, 5)
        rates = {e1: FILM, e2: FILM, e3: FILM, e4: 25.0, e5: None}
        ctx = season_context(store, e4)
        with Audio(points=speed_points({e4, e5}), rates=rates, retimed=retimed_points) as audio:
            _run(ctx, e4, {"plex-1": ready_publisher()}, stage="process", probe_effect=audio.probe)
            assert _evidence(store, e4, Source.SEASON_AUDIO)[0].origin == "3/4"
            fifth = store.get_file(e5)
            store.set_frame_rate(fifth.id, 25.0, identity=(fifth.size, fifth.mtime_ns))
            fourth = store.get_file(e4)
            assert season.season_audio_due(fourth, season_context(store, e4)) is True
            _detect_and_store(season_context(store, e4), fourth)
        assert _evidence(store, e4, Source.SEASON_AUDIO)[0].origin == "4/4"
        both = season_clock.SeasonClock(FILM, {e4: TO_FILM, e5: TO_FILM}).pair_version(e4, e5)
        assert store.get_season_pair(fourth.id, fifth.id, both) is not None

    def test_a_sibling_left_out_for_its_failed_retimed_fingerprint_makes_the_answer_due_once_it_is_made(
        self, store, show
    ):
        e1, e2, e3, e4 = show(1, 4)
        rates = {e1: FILM, e2: FILM, e3: FILM, e4: 25.0}
        with Audio(points=speed_points({e4}), rates=rates, retimed=retimed_points, fail_retimed={e4}) as audio:
            _run(
                season_context(store, e1), e1, {"plex-1": ready_publisher()}, stage="process", probe_effect=audio.probe
            )
            first = store.get_file(e1)
            assert _evidence(store, e1, Source.SEASON_AUDIO)[0].origin == "2/2"
            assert season.season_audio_due(first, season_context(store, e1)) is False  # current: nothing else to match
            assert season.season_audio_needs_worker(first, season_context(store, e1)) is False  # e4 failed lately
            fourth = store.get_file(e4)
            set_fingerprint(store, fourth, retimed_points(e4, TO_FILM), window=fingerprint.fingerprint_window(TO_FILM))
            assert season.season_audio_due(first, season_context(store, e1)) is True
            _detect_and_store(season_context(store, e1), first)
        assert _evidence(store, e1, Source.SEASON_AUDIO)[0].origin == "3/3"

    def test_a_cancel_while_a_sibling_is_fingerprinted_at_the_seasons_speed_stores_no_answer(self, store, show):
        e1, e2, e3, e4 = show(1, 4)
        rates = {e1: FILM, e2: FILM, e3: FILM, e4: 25.0}
        cancelled = threading.Event()

        def retimed(path, retime):
            cancelled.set()  # the user cancels while ffmpeg reads e4 at film speed
            raise fingerprint.FingerprintError("Fingerprinting cancelled")

        with Audio(points=speed_points({e4}), rates=rates, retimed=retimed) as audio:
            _run(season_context(store, e1), e1, {"plex-1": ready_publisher()}, probe_effect=audio.probe)  # probes
            rec = store.get_file(e1)
            with pytest.raises(pipeline_context.DetectorUnavailableError, match="cancelled"):
                season.detect_season_audio(rec, ctx=season_context(store, e1), cancel_check=cancelled.is_set)
        assert store.get_detector_run(rec.id, Source.SEASON_AUDIO) is None
        assert store.member_fingerprint_failed_at(FileIdentity(e4, *on_disk_identity(e4))) is None

    def test_the_episodes_own_rate_is_read_before_it_is_matched_when_it_was_stored_before_frame_rates(
        self, store, show, tmp_path
    ):
        e1, e2, e3, e4 = show(1, 4)
        rates = {e1: FILM, e2: FILM, e3: FILM, e4: None}  # e1's run reads e4 as a file of unknown rate
        with Audio(points=speed_points({e4}), rates=rates, retimed=retimed_points) as audio:
            _run(
                season_context(store, e1), e1, {"plex-1": ready_publisher()}, stage="process", probe_effect=audio.probe
            )
            assert audio.retimes == []
            fourth = store.get_file(e4)
            with sqlite3.connect(tmp_path / "markers.db") as older_build:  # e4 stored before frame rates were read
                older_build.execute("DELETE FROM frame_rates WHERE file_id=?", (fourth.id,))
            audio.rates[e4] = 25.0
            with patch.object(season_members, "probe_media", side_effect=audio.probe) as probe:
                # Read inline, like the file's own probe; at 25 fps it needs a retimed fingerprint: a worker's job.
                assert season.season_audio_needs_worker(fourth, season_context(store, e4)) is True
            probe.assert_called_once_with(e4, ffprobe="ffprobe")
            assert store.get_frame_rate(fourth.id) == (True, 25.0)
            (cand,) = _detect_and_store(season_context(store, e4), fourth)
        assert audio.retimes == [(e4, pytest.approx(TO_FILM))]
        start, end = own_ms(TO_FILM)
        assert abs(cand.start_ms - start) <= 500 and abs(cand.end_ms - end) <= 500
        assert cand.origin == "3/3"

    def test_the_detector_reads_the_episodes_own_rate_when_it_runs_first(self, store, show):
        e1, e2, e3, e4 = show(1, 4)
        rates = {e1: FILM, e2: FILM, e3: FILM, e4: 25.0}
        rec = record(store, e4)
        with Audio(points=speed_points({e4}), rates=rates, retimed=retimed_points) as audio:
            (cand,) = _detect_and_store(season_context(store, e4), rec)
        assert store.get_frame_rate(rec.id) == (True, 25.0)
        assert (e4, pytest.approx(TO_FILM)) in audio.retimes
        start, end = own_ms(TO_FILM)
        assert abs(cand.start_ms - start) <= 500 and abs(cand.end_ms - end) <= 500

    def test_an_episode_whose_own_rate_cant_be_read_is_matched_as_it_plays_and_read_again_after_a_day(
        self, store, show, tmp_path
    ):
        e1, e2, e3, e4 = show(1, 4)
        rates = {e1: FILM, e2: FILM, e3: FILM, e4: 25.0}
        with Audio(points=speed_points({e4}), rates=rates, retimed=retimed_points) as audio:
            _run(
                season_context(store, e1), e1, {"plex-1": ready_publisher()}, stage="process", probe_effect=audio.probe
            )
            fourth = store.get_file(e4)
            with sqlite3.connect(tmp_path / "markers.db") as older_build:
                older_build.execute("DELETE FROM frame_rates WHERE file_id=?", (fourth.id,))
            with patch.object(season_members, "probe_media", side_effect=ProbeError("ffprobe exited 1")) as probe:
                assert season.season_audio_needs_worker(fourth, season_context(store, e4)) is False
                assert season.season_audio_needs_worker(fourth, season_context(store, e4)) is False
            probe.assert_called_once()  # remembered for a day
        assert store.get_frame_rate(fourth.id) == (False, None)
        assert store.member_probe_failed_at(FileIdentity(e4, *on_disk_identity(e4))) is not None

    def test_a_previous_season_file_at_the_other_speed_is_matched_retimed(self, store, show):
        s1 = show(1, 4)
        (s2e1,) = show(2, 1)
        for path in s1:
            rec = store_fingerprint(store, path, speed_points({s1[3]})(path), season_key=os.path.dirname(path))
            store.set_frame_rate(rec.id, 25.0 if path == s1[3] else FILM, identity=(rec.size, rec.mtime_ns))

        # The lone episode's own theme plays where the retimed previous-season file holds it at film speed.
        def s2e1_points(path):
            return retimed_points("x", TO_FILM) if path == s2e1 else speed_points({s1[3]})(path)

        with Audio(points=s2e1_points, rates={s2e1: FILM}, retimed=retimed_points) as audio:
            _run(season_context(store, s2e1), s2e1, {"plex-1": ready_publisher()}, stage="process",
                 probe_effect=audio.probe)  # fmt: skip
        assert audio.retimes == [(s1[3], pytest.approx(TO_FILM))]
        (hint,) = _evidence(store, s2e1, Source.SEASON_AUDIO_PREVIOUS)
        assert hint.origin == "4/4"

    def test_a_rate_learned_later_makes_the_answer_due_and_needs_a_worker_for_the_retimed_fingerprint(
        self, store, show
    ):
        e1, e2, e3, e4 = show(1, 4)
        ctx = season_context(store, e1)
        with Audio(points=speed_points({e4}), retimed=retimed_points) as audio:  # no rates known yet
            _run(ctx, e1, {"plex-1": ready_publisher()}, stage="process", probe_effect=audio.probe)
            first = store.get_file(e1)
            assert _evidence(store, e1, Source.SEASON_AUDIO)[0].origin == "2/3"
            assert season.season_audio_due(first, ctx) is False
            assert season.season_audio_needs_worker(first, ctx) is False
            for path, rate in ((e1, FILM), (e2, FILM), (e3, FILM), (e4, 25.0)):
                rec = store.get_file(path)
                store.set_frame_rate(rec.id, rate, identity=(rec.size, rec.mtime_ns))
            assert season.season_audio_due(first, ctx) is True
            assert season.season_audio_needs_worker(first, ctx) is True  # e4's retimed fingerprint isn't made yet
            _detect_and_store(ctx, first)
            assert audio.retimes == [(e4, pytest.approx(TO_FILM))]
            assert season.season_audio_needs_worker(first, ctx) is False
            assert season.season_audio_needs_worker(store.get_file(e2), ctx) is False
        assert _evidence(store, e1, Source.SEASON_AUDIO)[0].origin == "3/3"

    def test_a_member_known_from_before_frame_rates_needs_a_worker_to_read_its_rate(self, store, show, tmp_path):
        e1, e2, e3 = show(1, 3)
        rates = dict.fromkeys((e1, e2, e3), FILM)
        ctx = season_context(store, e1)
        with Audio(rates=rates) as audio:
            _run(ctx, e1, {"plex-1": ready_publisher()}, stage="process", probe_effect=audio.probe)
            with sqlite3.connect(tmp_path / "markers.db") as older_build:
                older_build.execute("DELETE FROM frame_rates WHERE file_id=?", (store.get_file(e2).id,))
            assert season.season_audio_needs_worker(store.get_file(e1), ctx) is True
            _detect_and_store(ctx, store.get_file(e1))
            assert store.get_frame_rate(store.get_file(e2).id) == (True, FILM)
            assert season.season_audio_needs_worker(store.get_file(e1), ctx) is False

    def test_a_member_whose_rate_cant_be_read_stays_in_at_an_unknown_speed_and_holds_no_worker(
        self, store, show, tmp_path
    ):
        e1, e2, e3 = show(1, 3)
        rates = dict.fromkeys((e1, e2, e3), FILM)
        ctx = season_context(store, e1)
        with Audio(rates=rates) as audio:
            _run(ctx, e1, {"plex-1": ready_publisher()}, stage="process", probe_effect=audio.probe)
            with sqlite3.connect(tmp_path / "markers.db") as older_build:
                older_build.execute("DELETE FROM frame_rates WHERE file_id=?", (store.get_file(e2).id,))

            def probe(path, **kwargs):
                if path == e2:
                    raise ProbeError("ffprobe exited 1")
                return audio.probe(path)

            with patch.object(season_members, "probe_media", side_effect=probe):
                (cand,) = _detect_and_store(ctx, store.get_file(e1))
                assert season.season_audio_needs_worker(store.get_file(e1), ctx) is False
        assert cand.origin == "2/2"  # e2 still counts
        assert store.get_frame_rate(store.get_file(e2).id) == (False, None)
        assert store.member_probe_failed_at(FileIdentity(e2, *on_disk_identity(e2))) is not None

    @pytest.mark.parametrize(("effect", "worker"), [("stalled", True), ("failed", False)])
    def test_the_episodes_own_rate_left_unread_inline_sends_it_to_a_worker_unless_the_read_failed(
        self, store, show, tmp_path, effect, worker
    ):
        # ffprobes stuck on earlier files leave the rate unread (nothing blamed): a worker reads it, rather than the
        # checking thread matching the season at an unknown speed. A read that failed isn't tried again for a day.
        e1, e2, e3 = show(1, 3)
        rates = dict.fromkeys((e1, e2, e3), FILM)
        ctx = season_context(store, e1)
        with Audio(rates=rates) as audio:
            _run(ctx, e1, {"plex-1": ready_publisher()}, stage="process", probe_effect=audio.probe)
            with sqlite3.connect(tmp_path / "markers.db") as older_build:
                older_build.execute("DELETE FROM frame_rates WHERE file_id=?", (store.get_file(e1).id,))

            def probe(path, **kwargs):
                if path == e1:
                    if effect == "stalled":
                        raise ProbeStalledError(f"Not reading {path}: 2 earlier ffprobes are still stuck")
                    raise ProbeError("ffprobe exited 1")
                return audio.probe(path)

            with patch.object(season_members, "probe_media", side_effect=probe):
                assert season.season_audio_needs_worker(store.get_file(e1), ctx) is worker
        assert store.get_frame_rate(store.get_file(e1).id) == (False, None)

    def test_an_answer_names_the_rates_its_files_were_matched_at(self, store, show):
        # A sibling's rate read by its own run after this run's match was made (e2: film, then 25 fps) doesn't enter
        # this answer: the answer still says film for it, so it comes due and is matched again at the new speed.
        e1, e2, e3 = show(1, 3)
        rates = dict.fromkeys((e1, e2, e3), FILM)
        real = season_pairs.match_season

        def then_e2_reads_as_25_fps(*args, **kwargs):
            found = real(*args, **kwargs)
            if kwargs["previous_files"] is None:  # the detector's match, not needs_worker's
                rec = store.get_file(e2)
                store.set_frame_rate(rec.id, 25.0, identity=(rec.size, rec.mtime_ns))
            return found

        ctx = season_context(store, e3)
        with Audio(rates=rates) as audio, patch.object(season, "match_season", side_effect=then_e2_reads_as_25_fps):
            _run(ctx, e3, {"plex-1": ready_publisher()}, stage="process", probe_effect=audio.probe)
        assert store.get_frame_rate(store.get_file(e2).id) == (True, 25.0)
        assert season.season_audio_due(store.get_file(e3), season_context(store, e3)) is True

    def test_a_member_whose_retimed_fingerprint_fails_is_left_out(self, store, show):
        e1, e2, e3, e4 = show(1, 4)
        rates = {e1: FILM, e2: FILM, e3: FILM, e4: 25.0}
        with Audio(points=speed_points({e4}), rates=rates, retimed=retimed_points, fail_retimed={e4}) as audio:
            _run(
                season_context(store, e1), e1, {"plex-1": ready_publisher()}, stage="process", probe_effect=audio.probe
            )
        (cand,) = _evidence(store, e1, Source.SEASON_AUDIO)
        assert cand.origin == "2/2"
        assert store.member_fingerprint_failed_at(FileIdentity(e4, *on_disk_identity(e4))) is not None

    def test_the_episodes_own_retimed_fingerprint_failing_gives_no_answer_this_time(self, store, show):
        e1, e2, e3, e4 = show(1, 4)
        rates = {e1: FILM, e2: FILM, e3: FILM, e4: 25.0}
        rec = record(store, e4)
        store.set_frame_rate(rec.id, 25.0, identity=(rec.size, rec.mtime_ns))
        with (
            Audio(points=speed_points({e4}), rates=rates, retimed=retimed_points, fail_retimed={e4}),
            pytest.raises(pipeline_context.DetectorUnavailableError, match="ffmpeg exited 1"),
        ):
            season.detect_season_audio(rec, ctx=season_context(store, e4))
        assert store.get_detector_failure(rec.id, Source.SEASON_AUDIO) is not None
        assert _evidence(store, e4, Source.SEASON_AUDIO) == []

    @pytest.mark.parametrize("stopping", [True, False], ids=["app-stopping", "app-running"])
    def test_a_fingerprint_that_failed_because_the_app_stopped_is_not_kept_against_the_file(
        self, store, show, stopping
    ):
        # A stop kills ffmpeg along with the app: the file isn't unreadable. The running case proves the rows are
        # otherwise written.
        e1, e2, e3, e4 = show(1, 4)
        rates = {e1: FILM, e2: FILM, e3: FILM, e4: 25.0}
        rec = record(store, e4)
        store.set_frame_rate(rec.id, 25.0, identity=(rec.size, rec.mtime_ns))
        shutdown._shutting_down = stopping
        with (
            Audio(points=speed_points({e4}), rates=rates, retimed=retimed_points, fail_retimed={e4}),
            pytest.raises(pipeline_context.DetectorUnavailableError, match="ffmpeg exited 1"),
        ):
            season.detect_season_audio(rec, ctx=season_context(store, e4))
        assert (store.get_detector_failure(rec.id, Source.SEASON_AUDIO) is None) is stopping

    @pytest.mark.parametrize("stopping", [True, False], ids=["app-stopping", "app-running"])
    def test_a_member_fingerprint_that_failed_because_the_app_stopped_is_not_remembered(self, store, show, stopping):
        e1, e2 = show(1, 2)
        shutdown._shutting_down = stopping
        with Audio(fail={e1}):
            _run(season_context(store, e1), e1, {"plex-1": ready_publisher()}, stage="process")
        failed_at = store.member_fingerprint_failed_at(FileIdentity(e1, *on_disk_identity(e1)))
        assert (failed_at is None) is stopping

    def test_a_sibling_the_stop_cut_off_gives_no_answer_from_the_rest(self, store, show):
        """The other two agree on an intro, but the file would count as done with one episode fewer behind it."""
        e1, e2, e3 = show(1, 3)
        ctx = season_context(store, e3)

        class StoppedAtE1(Audio):
            def compute(self, path, *args, **kwargs):
                if path == e1:
                    shutdown._shutting_down = True
                    raise fingerprint.FingerprintError("ffmpeg exited 255")
                return super().compute(path, *args, **kwargs)

        with StoppedAtE1() as audio:
            out, _ = _run(ctx, e3, {"plex-1": ready_publisher()}, stage="process", probe_effect=audio.probe)
        assert _evidence(store, e3, Source.SEASON_AUDIO) == []
        assert out.outcome_key == FileOutcome.FAILED.value  # so the next start does it again

        shutdown._shutting_down = False
        with Audio() as audio:
            _run(ctx, e3, {"plex-1": ready_publisher()}, stage="process", probe_effect=audio.probe)
        (cand,) = _evidence(store, e3, Source.SEASON_AUDIO)
        assert cand.origin == "2/2"

    @pytest.mark.parametrize("stopping", [True, False], ids=["app-stopping", "app-running"])
    def test_a_probe_that_failed_because_the_app_stopped_is_not_remembered(self, store, show, stopping):
        e1, e2 = show(1, 2)
        rec = record(store, e2)
        shutdown._shutting_down = stopping
        ctx = season_context(store, e2)
        with patch.object(season_members, "probe_media", side_effect=ProbeError("ffprobe exited 255")):
            assert season_members.member_record(ctx, e1) is None  # a sibling never read before
            assert season_members.frame_rate_of(ctx, rec) is None  # the episode's own frame rate
        for path in (e1, e2):
            failed_at = store.member_probe_failed_at(FileIdentity(path, *on_disk_identity(path)))
            assert (failed_at is None) is stopping, path

    def test_the_end_picture_check_reads_each_file_at_its_own_seconds(self, store, show):
        e1, e2, e3 = show(1, 3)
        rates = {e1: FILM, e2: FILM, e3: 25.0}

        def points(path):
            body = early_points(path)
            if path == e3:
                body[EARLY_OFFSETS["S01E03"] : EARLY_OFFSETS["S01E03"] + 240] = SPED_UP
            return body

        def retimed(path, retime):
            body = noise(zlib.crc32(os.path.basename(path).encode()) ^ 0x5A5A, N_POINTS)  # see retimed_points
            body[100:340] = INTRO  # 12.4 s at film speed: early, so its end picture is checked
            return body

        with Audio(points=points, rates=rates, retimed=retimed) as audio:
            _run(
                season_context(store, e3), e3, {"plex-1": ready_publisher()}, stage="process", probe_effect=audio.probe
            )
        (cand,) = _evidence(store, e3, Source.SEASON_AUDIO)
        start, end = own_ms(TO_FILM, at=100)
        assert abs(cand.start_ms - start) <= 500 and abs(cand.end_ms - end) <= 500
        by_partner = {partner: (s, e, offset) for target, partner, s, e, offset in audio.compared if target == e3}
        assert set(by_partner) == {e1, e2}
        for partner in (e1, e2):
            s, e, offset = by_partner[partner]
            assert (round(s * 1000), round(e * 1000)) == (cand.start_ms, cand.end_ms)
            # Aligned at the stretch's end, where the pictures are compared: the partner's own end minus this one's.
            partner_end_s = (EARLY_OFFSETS[_episode_code(partner)] + 239) * POINT_S
            assert offset == pytest.approx(partner_end_s - cand.end_ms / 1000, abs=POINT_S)

    def test_a_new_seasons_only_25_fps_episode_is_matched_with_the_film_rate_previous_season(self, store, show):
        s1 = show(1, 4)
        (s2e1,) = show(2, 1)
        for path in s1:
            rec = store_fingerprint(store, path, fake_points(path), season_key=os.path.dirname(path))
            store.set_frame_rate(rec.id, FILM, identity=(rec.size, rec.mtime_ns))
        with Audio(points=speed_points({s2e1}), rates={s2e1: 25.0}, retimed=retimed_points) as audio:
            _run(season_context(store, s2e1), s2e1, {"plex-1": ready_publisher()}, stage="process",
                 probe_effect=audio.probe)  # fmt: skip
        assert audio.retimes == [(s2e1, pytest.approx(TO_FILM))]
        (hint,) = _evidence(store, s2e1, Source.SEASON_AUDIO_PREVIOUS)
        start, end = own_ms(TO_FILM)
        assert abs(hint.start_ms - start) <= 500 and abs(hint.end_ms - end) <= 500
        assert hint.origin == "4/4"

    def test_a_25_fps_episode_publishes_its_own_times_when_introdb_has_the_film_rate_ones(self, store, show):
        # Bones S07E01: the theme plays 310-338 s in the 25 fps file; IntroDB, timed on a 23.976 release, says 324-354.
        e1, e2, e3, e4 = show(1, 4)
        rates = {e1: FILM, e2: FILM, e3: FILM, e4: 25.0}
        film_start, film_end = round(CLOCK_AT * POINT_S * 1000), round((CLOCK_AT + 239) * POINT_S * 1000) + 1_000
        pub = ready_publisher()
        ctx = season_context(store, e4, SEASON_RAW, clients=_introdb_answer(film_start, film_end))
        with Audio(points=speed_points({e4}), rates=rates, retimed=retimed_points) as audio:
            out, _ = _run(ctx, e4, {"plex-1": pub}, stage="process", probe_effect=audio.probe)
        assert out.outcome_key == FileOutcome.PUBLISHED.value
        rec = store.get_file(e4)
        decision = store.get_decisions(rec.id)[MarkerType.INTRO]
        assert (decision.status, decision.reason) == (DecisionStatus.DECIDED, "sources agree: introdb, season_audio")
        (cand,) = _evidence(store, e4, Source.SEASON_AUDIO)
        marker = store.get_markers(rec.id)[MarkerType.INTRO][0]
        # IntroDB's scaled start may be the later one; the end is season audio's, which reads this file.
        assert marker == Marker(MarkerType.INTRO, max(cand.start_ms, round(film_start * TO_FILM)),
                                cand.end_ms, ("introdb", "season_audio"))  # fmt: skip
        assert pub.write.call_args.args[1] == [marker]
