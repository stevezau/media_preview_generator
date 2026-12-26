"""Silent, constant and sparse sound: the silence guard and what it costs to match."""

from __future__ import annotations

from unittest.mock import patch

import numpy as np
import pytest

from media_preview_generator.markers.audio import (
    POINT_S,
    matcher,
    season,
    season_clock,
    season_matching,
)
from tests.markers.audio.helpers import (
    SIL,
    alike,
    noise,
    season_intros,
)
from tests.markers.audio.season_helpers import (
    _constant_then_intro,
    _store_fingerprint,
    season_context,
)


def _silent(size: int) -> np.ndarray:
    return np.full(size, SIL, dtype="<u4")


class TestSilenceGuard:
    """chromaprint turns silence into one constant, so two episodes' shared quiet matches like an intro would."""

    def _season_with_shared_silence(self):
        points = {}
        for e, at in ((1, 200), (2, 450), (3, 700)):
            body = noise(e, 2_000)
            body[at : at + 200] = SIL  # 25 s of silence, nothing else in common
            points[f"/tv/Show/Season 01/Show - S01E{e:02d}.mkv"] = body
        return points

    def test_a_silence_shared_by_the_season_is_not_an_intro(self):
        points = self._season_with_shared_silence()
        files = sorted(points)
        raw = season_intros(points)
        assert all(raw[f] is not None for f in files)  # what the v3 matcher alone answers

        def runs_between(a, b):
            return season_matching.season_pair_runs(points[a], points[b])

        found = [season_matching.season_intro(f, files, points, runs_between, end_picture_passes=alike) for f in files]
        assert found == [None, None, None]

    def test_an_intro_with_some_silence_in_it_is_kept(self):
        intro = noise(99, 240)
        intro[::3] = SIL  # a third of the intro's points are quiet (the eval's useful intros hold at most 14 %)
        points = {}
        for e, at in ((1, 100), (2, 300), (3, 500)):
            body = noise(e, 2_000)
            body[at : at + 240] = intro
            points[f"/tv/Show/Season 01/Show - S01E{e:02d}.mkv"] = body
        files = sorted(points)

        def runs_between(a, b):
            return season_matching.season_pair_runs(points[a], points[b])

        found = [season_matching.season_intro(f, files, points, runs_between, end_picture_passes=alike) for f in files]
        assert found == [season_intros(points)[f] for f in files] and all(found)

    def test_points_the_matcher_takes_for_silence_count_as_silence(self):
        points = np.array(
            [SIL, SIL + 2, SIL - 2, SIL ^ 0x3F, SIL ^ 0x7F, 0, SIL + 3, SIL ^ 0x1FF00], dtype=np.uint64
        ).astype("<u4")
        # within ±2, or at most 6 bits different (SIL + 3 flips 3 bits); 7 or 9 bits apart and far in value, or 0, no
        assert [season_matching.silence_share(points[i : i + 1]) for i in range(len(points))] == [
            1,
            1,
            1,
            1,
            0,
            0,
            1,
            0,
        ]
        assert season_matching.silence_share(points) == 5 / 8

    @pytest.mark.parametrize(("silent_points", "dropped"), [(50, False), (51, True)])
    def test_mostly_means_more_than_half_of_the_intros_points(self, silent_points, dropped):
        points = noise(7, 1_000)
        points[100 : 100 + silent_points] = SIL
        segment = matcher.IntroSegment(100 * POINT_S, 199 * POINT_S, 2)  # points 100..199
        with patch.object(season_matching, "guarded_pick", return_value=segment):
            got = season_matching.season_intro(
                "a", ["a", "b", "c"], {"a": points}, lambda x, y: [], end_picture_passes=alike
            )
        assert got == (None if dropped else segment)


def _sparse(size: int, value: int, every: int, count: int, start: int = 0) -> np.ndarray:
    """One value with ``count`` noise points ``every`` points apart."""
    body = np.full(size, value, dtype="<u4")
    at = np.arange(count) * every + start
    body[at] = noise(size + start, count) & 0x0FFFFFFF  # never the constant itself
    return body


class TestDegenerateInput:
    """Matching runs inline on checking threads: silent or constant openings must not cost about 1 s per pair there,
    and a pair is left unmatched only when the matcher provably finds no intro-length run in it."""

    def test_two_silent_openings_are_not_matched(self):
        with patch.object(matcher, "pair_runs") as runs:
            assert season_matching.season_pair_runs(_silent(7_266), _silent(7_266)) == []
        runs.assert_not_called()

    def test_one_silent_opening_is_still_matched(self):
        with patch.object(matcher, "pair_runs", return_value=[]) as runs:
            season_matching.season_pair_runs(_silent(7_266), noise(3, 7_266))
        runs.assert_called_once()

    @pytest.mark.parametrize("value", [SIL, 0x12345678], ids=["silence", "tone"])
    def test_a_long_shared_constant_before_an_intro_is_matched_exactly(self, value):
        # Why no match-count or silence-share limit may skip a pair: 250 s of the same constant in both openings, a
        # few seconds apart, then a shared 40 s intro. Millions of value matches, and the matcher finds the intro.
        a, b = _constant_then_intro(1, value, gap=40), _constant_then_intro(2, value, gap=60)
        assert season_matching.pair_value_matches(a, b) > season_matching.MAX_INLINE_PAIR_MATCHES
        assert (season_matching.holds_no_intro(a, b), season_matching.slow_to_match(a, b)) == (False, True)
        runs = season_matching.season_pair_runs(a, b)
        assert runs == matcher.pair_runs(a, b)
        assert any(r.a_end_s - r.a_start_s <= matcher.MAX_INTRO_S for r in runs)

    @pytest.mark.parametrize(("b_count", "proven"), [(68, True), (69, False)])
    def test_the_proof_allows_at_most_the_shorter_length_minus_2517_other_points(self, b_count, proven):
        a = _sparse(2_654, SIL, every=14, count=69)
        b = _sparse(2_654, SIL, every=14, count=b_count, start=5)
        assert season_matching.holds_no_intro(a, b) is proven

    @pytest.mark.parametrize(("b_stretch", "proven"), [(13, True), (14, False)])
    def test_the_proof_needs_every_28_points_to_hold_an_exact_match(self, b_stretch, proven):
        a, b = _silent(2_954), _silent(2_954)
        a[400:414] = noise(1, 14)
        b[900 : 900 + b_stretch] = noise(2, b_stretch)
        assert season_matching.holds_no_intro(a, b) is proven

    def test_whatever_the_proof_accepts_the_matcher_finds_no_intro_length_run(self):
        rng = np.random.default_rng(20260915)
        accepted = 0
        for case in range(40):
            value = SIL if case % 2 else int(rng.integers(0, 2**32))
            pair = []
            for side in range(2):
                size = int(rng.integers(2_518, 2_854))
                body = np.full(size, value, dtype="<u4")
                for _ in range(int(rng.integers(0, 10))):
                    at, length = int(rng.integers(0, size)), int(rng.integers(1, 14))
                    body[at : at + length] = noise(case * 100 + side * 10 + at, len(body[at : at + length]))
                pair.append(body)
            if season_matching.holds_no_intro(*pair):
                accepted += 1
                runs = matcher.pair_runs(*pair)
                assert all(r.a_end_s - r.a_start_s > matcher.MAX_INTRO_S for r in runs), case
        assert accepted >= 10

    def test_value_matches_count_what_the_matcher_would_expand(self):
        a = np.array([5, 6, 7, 100, 2**32 - 1], dtype="<u4")
        b = np.array([3, 5, 9, 102, 2**32 - 2, 0], dtype="<u4")
        expected = sum(1 for x in a.tolist() for y in b.tolist() if abs(x - y) <= 2)
        assert season_matching.pair_value_matches(a, b) == expected == 7

    def test_a_fully_silent_26_episode_season_matches_quickly(self):
        points = {f"/tv/Show/Season 01/Show - S01E{e:02d}.mkv": _silent(7_266) for e in range(1, 27)}
        files = sorted(points)
        cache = {}

        def runs_between(a, b):
            if (a, b) not in cache:
                cache[(a, b)] = season_matching.season_pair_runs(points[a], points[b])
            return cache[(a, b)]

        found = [season_matching.season_intro(f, files, points, runs_between, end_picture_passes=alike) for f in files]
        # The 26 episodes are 325 pairs; matching them used to take minutes, which the test timeout catches.
        assert found == [None] * 26 and len(cache) == 325

    def test_a_slow_pair_not_matched_yet_needs_a_worker(self, store, show):
        e1, e2 = show(1, 2)
        ctx = season_context(store, e1)
        a = _store_fingerprint(store, e1, _constant_then_intro(1, 0x12345678, gap=40))
        b = _store_fingerprint(store, e2, _constant_then_intro(2, 0x12345678, gap=60))
        assert season.season_audio_needs_worker(a, ctx) is True
        assert season.season_audio_needs_worker(b, ctx) is True
        store.set_season_pair(
            a.id,
            b.id,
            season_clock.PAIR_RUNS_VERSION,
            [],
            identity_a=(a.size, a.mtime_ns),
            identity_b=(b.size, b.mtime_ns),
        )
        assert season.season_audio_needs_worker(a, ctx) is False
        assert season.season_audio_needs_worker(b, ctx) is False

    def test_a_slow_pair_of_two_other_episodes_asked_about_a_second_opening_needs_a_worker(self, store, show):
        # E1's 40 s stretch is found by E2 only: under the season's quorum, so the quorum of a second opening asks
        # for the pairs of the episodes that don't have it, and E4-E5's two constant openings are too slow inline.
        e1, e2, e3, e4, e5 = show(1, 5)
        ctx = season_context(store, e1)
        first, second = noise(1, 3_000), noise(2, 3_000)
        first[500:823] = second[700:1023] = noise(88, 323)
        a = _store_fingerprint(store, e1, first)
        _store_fingerprint(store, e2, second)
        _store_fingerprint(store, e3, noise(3, 3_000))
        fourth, fifth = _constant_then_intro(4, 0x12345678, gap=40), _constant_then_intro(5, 0x12345678, gap=60)
        d, e = _store_fingerprint(store, e4, fourth), _store_fingerprint(store, e5, fifth)
        assert season_matching.slow_to_match(fourth, fifth)
        assert season.season_audio_needs_worker(a, ctx) is True
        store.set_season_pair(
            d.id,
            e.id,
            season_clock.PAIR_RUNS_VERSION,
            [],
            identity_a=(d.size, d.mtime_ns),
            identity_b=(e.size, e.mtime_ns),
        )
        assert season.season_audio_needs_worker(a, ctx) is False

    def test_more_new_pairs_than_the_inline_budget_need_a_worker(self, store, show, monkeypatch):
        # E1's 40 s stretch is found by E2 only, so a second opening's quorum asks for E3-E5's pairs: with a budget of
        # 5, E1's own 4 and the others' 3 don't fit on a checking thread; the ones it matched stay cached.
        e1, e2, e3, e4, e5 = show(1, 5)
        ctx = season_context(store, e1)
        first, second = noise(1, 3_000), noise(2, 3_000)
        first[500:823] = second[700:1023] = noise(88, 323)
        a = _store_fingerprint(store, e1, first)
        _store_fingerprint(store, e2, second)
        for path, seed in ((e3, 3), (e4, 4), (e5, 5)):
            _store_fingerprint(store, path, noise(seed, 3_000))
        monkeypatch.setattr(season, "MAX_INLINE_NEW_PAIRS", 5)
        assert season.season_audio_needs_worker(a, ctx) is True
        monkeypatch.setattr(season, "MAX_INLINE_NEW_PAIRS", 2)
        assert season.season_audio_needs_worker(a, ctx) is False  # 5 cached: the 2 left fit

    def test_a_silent_season_matches_on_the_checking_thread(self, store, show):
        e1, e2, e3 = show(1, 3)
        recs = [_store_fingerprint(store, p, _silent(7_266)) for p in (e1, e2, e3)]
        ctx = season_context(store, e1)
        assert [season.season_audio_needs_worker(r, ctx) for r in recs] == [False, False, False]

    def test_a_slow_pair_with_the_previous_season_needs_a_worker(self, store, show):
        (p1,) = show(1, 1)
        (s2e1,) = show(2, 1)
        _store_fingerprint(store, p1, _constant_then_intro(1, SIL, gap=40))
        rec = _store_fingerprint(store, s2e1, _constant_then_intro(2, SIL, gap=60))
        assert season.season_audio_needs_worker(rec, season_context(store, s2e1)) is True
