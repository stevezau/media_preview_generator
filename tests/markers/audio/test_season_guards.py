"""Season audio's guards against a network ident or a cold-open music bed before the title card, on synthetic seasons
shaped like "Accused: Guilty or Innocent" (A&E), where the v3 matcher took the A&E logo, the logo plus the cold-open
music merged across its 3.5 s gap bridge, or the music for 13 of 15 intros.

Each case runs the real matcher over planted fingerprints and pins both what the matcher alone answers (so the case
really is the failure it models) and what the guarded season step answers.
"""

from __future__ import annotations

from dataclasses import dataclass

import numpy as np
import pytest

from media_preview_generator.markers.audio import POINT_S, season_known, season_listed, season_matching, season_titles
from media_preview_generator.markers.audio import matcher as matcher_mod
from media_preview_generator.markers.audio.matcher import (
    Hit,
    IntroCandidate,
    IntroSegment,
    Run,
    file_hits,
    intro_candidates,
)
from media_preview_generator.markers.models import Candidate, MarkerType, Source
from media_preview_generator.servers.base import ServerType
from tests.markers.audio.helpers import SEASON_RAW, Plant, answers, near, noise, planted_season, pts, record, runs
from tests.markers.pipeline_helpers import _ctx, _registry

EPISODES = 5  # a quorum of 2 of the 4 others
TITLE_AT = (70.0, 85.0, 100.0, 110.0, 120.0)  # the title card floats after a cold open of varying length


def _season(
    *plants: Plant | Choppy, length_s: float = 240.0, episodes: int = EPISODES
) -> tuple[list[str], dict[str, np.ndarray]]:
    path_format = "/tv/Accused (2020)/Season 03/Accused (2020) - S03E{:02d}.mkv"
    return planted_season(path_format, *plants, episodes=episodes, length_s=length_s)


class Pictures:
    """A fake end-picture check: the pictures differ for candidates starting near one of ``differ_at`` or ending near
    one of ``ends`` (a block is judged by where it ends)."""

    def __init__(self, *differ_at: float, ends: tuple[float, ...] = ()) -> None:
        self.differ_at = differ_at
        self.ends = ends
        self.asked: list[float] = []

    def __call__(self, candidate: IntroCandidate) -> bool:
        start, end = candidate.segment.start_s, candidate.segment.end_s
        self.asked.append(start)
        return not any(abs(start - at) < 1.0 for at in self.differ_at) and not any(
            abs(end - at) < 1.0 for at in self.ends
        )


TITLE_CARD = Plant(2, TITLE_AT, 12.0)
EARLY_AT = (5.0, 8.0, 11.0, 14.0, 17.0)  # a stretch starting between 2 s and 30 s


@dataclass(frozen=True)
class Choppy:
    """A stretch with no dense core that the matcher still finds whole: ``pieces`` shared pieces of ``piece_s`` (under
    the 8 s core) 1.5 s apart (bridged by the matcher's 3.5 s gap), at one start for all or one per episode."""

    seed: int
    at: float | tuple[float | None, ...]
    pieces: int
    piece_s: float = 6.0

    @property
    def length_s(self) -> float:
        return self.pieces * self.piece_s + (self.pieces - 1) * 1.5

    def starts(self, episodes: int = EPISODES) -> list[float | None]:
        return [self.at] * episodes if isinstance(self.at, float) else list(self.at)

    def into(self, body: np.ndarray, episode: int) -> None:
        start = self.at if isinstance(self.at, float) else self.at[episode]
        if start is None:
            return
        step, piece = pts(self.piece_s + 1.5), pts(self.piece_s)
        shared = np.concatenate([np.arange(k * step, k * step + piece) for k in range(self.pieces)])
        body[pts(start) + shared] = noise(self.seed, self.pieces * step)[shared]


class TestAccusedShapes:
    def test_a_logo_at_the_file_start_shorter_than_20_s_is_passed_over_for_the_title_card(self):
        files, points = _season(Plant(1, 0.0, 9.5), Plant(2, TITLE_AT, 8.6))
        pictures = Pictures()
        matcher, guarded = answers(files, points, pictures)
        assert all(near(seg, 0.0, 9.4) for seg in matcher)  # the matcher alone: the logo, longer than the card
        assert all(near(seg, at, at + 8.5) for seg, at in zip(guarded, TITLE_AT, strict=True))
        assert pictures.asked == []  # too short at the start: no decode, and the card isn't early

    def test_a_logo_and_cold_open_music_merged_by_the_gap_bridge_have_no_dense_core(self):
        # 6 s logo, 2 s of nothing shared, then 9 s of music under dialogue (one point in 6 matching): the matcher's
        # 3.5 s bridge makes one 17 s run, preferred over the 12 s title card.
        logo, music = Plant(1, 0.0, 6.0), Plant(3, 8.0, 9.0, every=6)
        files, points = _season(logo, music, TITLE_CARD)
        pictures = Pictures()
        matcher, guarded = answers(files, points, pictures)
        assert all(near(seg, 0.0, 16.9) for seg in matcher)
        assert all(near(seg, at, at + 11.9) for seg, at in zip(guarded, TITLE_AT, strict=True))
        assert pictures.asked == []  # the dense core fails first: its end picture is never decoded

    def test_a_music_bed_under_the_cold_open_ends_on_different_pictures(self):
        files, points = _season(Plant(3, 12.0, 16.0), TITLE_CARD)
        pictures = Pictures(12.0)
        matcher, guarded = answers(files, points, pictures)
        assert all(near(seg, 12.0, 27.9) for seg in matcher)
        assert all(near(seg, at, at + 11.9) for seg, at in zip(guarded, TITLE_AT, strict=True))
        assert pictures.asked and all(abs(start - 12.0) < 1.0 for start in pictures.asked)

    def test_the_title_card_alone_after_the_cold_open_is_taken_without_a_picture_check(self):
        files, points = _season(TITLE_CARD)
        pictures = Pictures(*TITLE_AT)  # even pictures that differ: a card after 30 s isn't checked
        matcher, guarded = answers(files, points, pictures)
        assert guarded == matcher and all(near(seg, at, at + 11.9) for seg, at in zip(guarded, TITLE_AT, strict=True))
        assert pictures.asked == []

    def test_no_title_card_and_every_repeat_guarded_leaves_no_intro(self):
        files, points = _season(Plant(1, 0.0, 9.5), Plant(3, 14.0, 16.0))  # 4.5 s apart: two runs
        # The logo and the music bed chain into one 0-30 s block, which the start-keyed fake can't see ends on the music
        # bed's differing picture: it is told so by where the block ends.
        matcher, guarded = answers(files, points, Pictures(14.0, ends=(29.9,)))
        assert all(seg is not None for seg in matcher) and guarded == [None] * EPISODES


class TestRealOpenings:
    @pytest.mark.parametrize(("differ", "kept"), [((), True), ((0.0,), False)], ids=["same-picture", "other-picture"])
    def test_a_theme_at_0_00_is_kept_when_it_ends_on_the_same_picture(self, differ, kept):
        files, points = _season(Plant(4, 0.0, 40.0))
        pictures = Pictures(*differ)
        matcher, guarded = answers(files, points, pictures)
        assert all(near(seg, 0.0, 39.9) for seg in matcher)
        assert guarded == (matcher if kept else [None] * EPISODES)
        assert pictures.asked  # starting in the first 30 s, it was checked

    @pytest.mark.parametrize(
        ("at", "length_s", "kept"),
        [(0.0, 9.5, False), (0.0, 10.5, True), (0.0, 20.2, True), (1.9, 9.5, False), (2.1, 9.5, True)],
        ids=["9.5s-ident-at-0", "10.5s-at-0", "20.2s-at-0", "9.5s-at-1.9s", "9.5s-at-2.1s"],
    )
    def test_a_stretch_alone_in_the_first_2_s_must_be_10_s_long(self, at, length_s, kept):
        files, points = _season(Plant(4, at, length_s))
        matcher, guarded = answers(files, points, Pictures())
        assert all(seg is not None for seg in matcher)
        assert guarded == (matcher if kept else [None] * EPISODES)

    @pytest.mark.parametrize(("ident_s", "ident_kept"), [(19.0, False), (24.0, True)], ids=["19s", "24s"])
    def test_a_short_stretch_at_the_start_never_hides_an_intro_later_in_the_episode(self, ident_s, ident_kept):
        # The ident outranks the title card, which sits at the same time in every episode, so it doesn't float.
        files, points = _season(Plant(4, 0.0, ident_s), Plant(5, 90.0, 12.0))
        matcher, guarded = answers(files, points, Pictures())
        assert all(near(seg, 0.0, ident_s - 0.1) for seg in matcher)
        assert guarded == matcher if ident_kept else all(near(seg, 90.0, 101.9) for seg in guarded)

    def test_an_opening_starting_after_30_s_is_not_checked_but_one_at_30_s_is(self):
        for at, checked in ((30.0, True), (31.0, False)):
            files, points = _season(Plant(4, at, 20.0))
            pictures = Pictures()
            answers(files, points, pictures)
            assert bool(pictures.asked) is checked, at


class TestQuorumAsToday:
    def test_a_best_ranked_cluster_below_the_quorum_still_means_no_intro(self):
        # Shared by E1 and E2 only (1 of 4 others): it outranks the title card, and the matcher answers nothing for
        # them. The walk must not go past it to the card either.
        pair_only = Plant(5, (40.0, 45.0, None, None, None), 20.0)
        files, points = _season(pair_only, TITLE_CARD)
        matcher, guarded = answers(files, points, Pictures())
        assert matcher[:2] == [None, None] and guarded[:2] == [None, None]
        assert guarded[2:] == matcher[2:] and all(
            near(seg, at, at + 11.9) for seg, at in zip(guarded[2:], TITLE_AT[2:], strict=True)
        )

    def test_the_silence_guard_still_judges_what_the_walk_took(self):
        files, points = _season(TITLE_CARD)
        for path, at in zip(files, TITLE_AT, strict=True):
            points[path][pts(at) : pts(at + 12.0)] = season_matching.SILENCE_POINT
        _matcher, guarded = answers(files, points, Pictures())
        assert guarded == [None] * EPISODES


class TestDenseCoreExemptions:
    """Where a stretch needs no dense core one starting at 2-30 s that is at least 30 s long, and
    one starting after 30 s that is at least 10 s long and found by at least 2 other episodes. A music bed under the
    cold open (Accused S04E06: 8.8 s at the start) and a recap only one other episode shares (The Fall season 3) still
    need theirs. Each stretch here is choppy (no piece reaches the 8 s core), so only an exemption keeps it."""

    @pytest.mark.parametrize(
        ("at", "pieces", "piece_s", "kept"),
        [
            (EARLY_AT, 4, 6.45, True),
            (EARLY_AT, 4, 6.3, False),
            (0.0, 5, 6.0, False),
            (1.9, 5, 6.0, False),
            (2.1, 5, 6.0, True),
            (30.0, 2, 6.0, False),
            (31.0, 2, 6.0, True),
            (TITLE_AT, 2, 4.4, True),
            (TITLE_AT, 2, 4.1, False),
        ],
        ids=[
            "early-30.3s",
            "early-29.7s",
            "36s-at-0",
            "36s-at-1.9s",
            "36s-at-2.1s",
            "13.5s-at-30s-is-early",
            "13.5s-at-31s-is-later",
            "later-10.3s",
            "later-9.7s",
        ],
    )
    def test_a_stretch_with_no_dense_core_is_kept_only_where_exempt(self, at, pieces, piece_s, kept):
        stretch = Choppy(20, at, pieces, piece_s)
        files, points = _season(stretch)
        matcher, guarded = answers(files, points, Pictures())
        ends = [s + stretch.length_s - POINT_S for s in stretch.starts()]
        assert all(near(seg, s, e) for seg, s, e in zip(matcher, stretch.starts(), ends, strict=True))
        assert all(
            season_matching.dense_core_s(f, c, points) < season_matching.MIN_DENSE_CORE_S
            for f, c in _first_clusters(files, points)
        )
        assert guarded == (matcher if kept else [None] * EPISODES)

    @pytest.mark.parametrize(("shared_by", "kept"), [(3, True), (2, False)], ids=["2-others", "1-other"])
    def test_a_later_stretch_needs_its_core_when_only_one_other_episode_has_it(self, shared_by, kept):
        at = (40.0, 50.0, 60.0)[:shared_by] + (None,) * (3 - shared_by)
        files, points = _season(Choppy(20, at, 3), episodes=3)
        matcher, guarded = answers(files, points, Pictures())
        holders = range(shared_by)
        assert all(matcher[i] is not None and matcher[i].support == shared_by - 1 for i in holders)
        assert all(guarded[i] == (matcher[i] if kept else None) for i in holders)

    def test_an_early_stretch_kept_without_a_core_still_needs_the_same_end_picture(self):
        files, points = _season(Choppy(20, 12.0, 5))
        pictures = Pictures(12.0)
        matcher, guarded = answers(files, points, pictures)
        assert all(near(seg, 12.0, 47.9) for seg in matcher)
        assert guarded == [None] * EPISODES
        assert pictures.asked and all(abs(start - 12.0) < 1.0 for start in pictures.asked)


class TestSplitOpenings:
    """An opening split by a stretch that differs between episodes (a couch gag, an edit) is two clusters the matcher
    can't bridge. Season audio joins the pieces that follow each other here and in the partners, then judges the
    block."""

    @staticmethod
    def _split(*lengths_s: float, gap_s: float = 4.3, at: tuple[float, ...] = TITLE_AT) -> list[Plant]:
        """Pieces of ``lengths_s``, ``gap_s`` apart, floating with ``at``; each its own audio."""
        plants, offset = [], 0.0
        for seed, length_s in enumerate(lengths_s, start=40):
            plants.append(Plant(seed, tuple(a + offset for a in at), length_s))
            offset += length_s + gap_s
        return plants

    def test_two_pieces_split_by_a_varying_stretch_are_published_as_one_block(self):
        files, points = _season(*self._split(29.6, 31.0), length_s=300.0)
        pictures = Pictures()
        matcher, guarded = answers(files, points, pictures)
        assert all(
            seg is not None and seg.end_s - seg.start_s < 35.0 for seg in matcher
        )  # the matcher alone: one piece
        assert all(near(seg, at, at + 65.0) for seg, at in zip(guarded, TITLE_AT, strict=True))
        assert pictures.asked == []  # starting after 30 s: no picture is asked

    def test_a_first_piece_ending_on_the_varying_stretch_is_kept_inside_the_block(self):
        # A couch gag: the first piece ends on the gag's differing picture; the block ends where the second does.
        files, points = _season(Plant(41, 0.0, 36.5), Plant(42, 43.5, 36.2), length_s=300.0)
        pictures = Pictures(ends=(36.5,))
        matcher, guarded = answers(files, points, pictures)
        assert all(near(seg, 0.0, 36.5) or near(seg, 43.5, 79.7) for seg in matcher)
        assert all(near(seg, 0.0, 79.7) for seg in guarded)
        assert pictures.asked

    def test_a_two_episode_season_joins_pieces_found_by_its_one_partner(self):
        at = TITLE_AT[:2]
        files, points = _season(*self._split(29.6, 31.0, at=at), length_s=300.0, episodes=2)
        _matcher, guarded = answers(files, points, Pictures())
        assert all(near(seg, a, a + 65.0) and seg.support == 1 for seg, a in zip(guarded, at, strict=True))

    @pytest.mark.parametrize(
        ("moved", "jump_s", "joins"),
        [(0, 9.0, True), (2, 9.0, True), (3, 9.0, False), (4, 7.0, True), (4, 9.0, False)],
        ids=["none-moved", "half-moved", "3-of-4-moved", "all-moved-7s", "all-moved-9s"],
    )
    def test_pieces_join_only_when_half_their_partners_keep_the_alignment(self, moved, jump_s, joins):
        # E01's second piece sits a further ``jump_s`` later in the first ``moved`` of its 4 partners.
        starts = tuple(at + 34.3 + (jump_s if 0 < i <= moved else 0.0) for i, at in enumerate(TITLE_AT))
        files, points = _season(Plant(40, TITLE_AT, 30.0), Plant(41, starts, 31.0), length_s=300.0)
        _matcher, guarded = answers(files, points, Pictures())
        whole = near(guarded[0], TITLE_AT[0], TITLE_AT[0] + 65.0)
        assert whole is joins
        if not joins:
            assert guarded[0] is not None and guarded[0].end_s - guarded[0].start_s < 40.0

    @pytest.mark.parametrize(("first_s", "joins"), [(235.0, True), (240.0, False)], ids=["296s", "301s"])
    def test_a_block_longer_than_any_intro_is_not_joined(self, first_s, joins):
        files, points = _season(*self._split(first_s, 57.0, gap_s=4.0), length_s=700.0)
        _matcher, guarded = answers(files, points, Pictures())
        long_enough = [seg.end_s - seg.start_s for seg in guarded if seg is not None]
        assert len(long_enough) == EPISODES
        assert all((length > 280.0) is joins for length in long_enough)

    def test_a_block_starting_early_is_taken_when_its_later_anchor_passes_alone(self):
        # Star Trek: TNG S01E01 shape: the first piece starts at 0.7 s on a differing picture, so the block fails the
        # end-picture check; the second piece passes alone, and the block is still the opening.
        files, points = _season(Plant(43, 0.7, 39.0), Plant(44, 44.1, 53.1), length_s=300.0)
        pictures = Pictures(0.7)
        _matcher, guarded = answers(files, points, pictures)
        assert all(near(seg, 0.7, 97.2) for seg in guarded)

    def test_the_anchor_rescues_only_the_end_picture_not_a_block_cut_by_the_window(self):
        # E01's second piece runs to the end of its fingerprint, so the block may go on past it. The first piece passes
        # alone, but the anchor rule is for a differing end picture only: the block is passed over, and so is each
        # piece.
        files, points = _season(*self._split(29.6, 31.0), length_s=300.0)
        points[files[0]] = points[files[0]][: pts(TITLE_AT[0] + 65.5)]  # its fingerprint ends 0.5 s after the block
        pictures = Pictures()
        _matcher, guarded = answers(files, points, pictures)
        assert guarded[0] is None
        assert pictures.asked == []  # the end picture is asked after the guards that don't decode

    def test_the_end_picture_of_an_early_block_is_asked_with_the_last_pieces_partners(self):
        # The first piece's partners are 2 to 8 s from its own start, the second's 10 to 16 s: the check gets the
        # second's.
        first = Plant(43, (20.0, 22.0, 24.0, 26.0, 28.0), 30.0)
        second = Plant(44, (54.3, 64.3, 66.3, 68.3, 70.3), 31.0)
        files, points = _season(first, second, length_s=300.0)
        asked: list[list[int]] = []

        def record(candidate: IntroCandidate) -> bool:
            asked.append(sorted(round(h.partner_start_s - h.start_s) for h in candidate.members))
            return True

        segment = season_matching.season_intro(files[0], files, points, runs(points), end_picture_passes=record)
        assert near(segment, 20.0, 85.3)
        assert asked == [[10, 12, 14, 16]]


def _first_clusters(files, points):
    """Each episode's best ranked cluster, as the guards see it."""
    runs_between = runs(points)
    return [(f, intro_candidates(file_hits(f, files, runs_between))[0]) for f in files]


def _pair(a_points, b_points, start_s, end_s, shift_s):
    """Points for "a" and "b" and one candidate of "a" matched with "b" at ``shift_s``."""
    candidate = IntroCandidate(IntroSegment(start_s, end_s, 1), (Hit(start_s, end_s, "b", start_s + shift_s),))
    return {"a": a_points, "b": b_points}, candidate


class TestDenseCore:
    @pytest.mark.parametrize(("hole", "core"), [(3, 12.0 - POINT_S), (4, 7.5)], ids=["gap-of-4-points", "gap-of-5"])
    def test_a_core_breaks_where_more_than_3_points_in_a_row_differ(self, hole, core):
        shared = noise(9, pts(12.0) + 1)
        a, b = noise(1, 400), noise(2, 600)
        a[80 : 80 + len(shared)] = shared
        b[180 : 180 + len(shared)] = shared
        at = pts(7.5)
        a[80 + at : 80 + at + hole] ^= np.uint32(0xFFFF)  # these points differ in 16 bits
        points, candidate = _pair(a, b, 80 * POINT_S, (80 + len(shared) - 1) * POINT_S, 100 * POINT_S)
        assert season_matching.dense_core_s("a", candidate, points) == pytest.approx(core, abs=POINT_S)

    @pytest.mark.parametrize(("hole_at", "passes"), [(pts(7.4), False), (pts(8.6), True)])
    def test_the_longest_dense_stretch_must_be_8_s(self, hole_at, passes):
        # Early and under 30 s: the one place a 12 s stretch still needs its core (see TestDenseCoreExemptions).
        files, points = _season(Plant(2, EARLY_AT, 12.0, hole=(hole_at, 6)))
        matcher, guarded = answers(files, points, Pictures())
        assert all(seg is not None for seg in matcher)  # the matcher bridges the hole
        assert guarded == (matcher if passes else [None] * EPISODES)

    def test_the_median_partner_counts_and_a_partner_hit_twice_counts_its_longest(self):
        shared = noise(9, 200)
        a = noise(1, 400)
        a[50:250] = shared
        points = {"a": a}
        members = []
        for partner, core_pts in (("b", 40), ("c", 90), ("d", 150)):
            b = noise(ord(partner), 400)  # a fixed seed: hash() of a str changes per process
            b[50 : 50 + core_pts] = shared[:core_pts]
            points[partner] = b
            members.append(Hit(50 * POINT_S, 249 * POINT_S, partner, 50 * POINT_S))
        members.append(Hit(60 * POINT_S, 249 * POINT_S, "b", 60 * POINT_S + 1_000 * POINT_S))  # no overlap
        candidate = IntroCandidate(IntroSegment(50 * POINT_S, 249 * POINT_S, 3), tuple(members))
        assert season_matching.dense_core_s("a", candidate, points) == pytest.approx(89 * POINT_S)

    def test_no_overlap_with_any_partner_is_no_core(self):
        points, candidate = _pair(noise(1, 100), noise(2, 100), 1.0, 9.0, 500.0)
        assert season_matching.dense_core_s("a", candidate, points) == 0.0


@pytest.mark.parametrize(("end_ms", "logo"), [(20_000, False), (19_999, True)], ids=["20-s", "a-ms-less"])
class TestTheLogoLimit:
    """A stretch at the file's start is a logo until it lasts 20 s exactly, on every path that asks."""

    FILES = [f"/tv/Show/Season 01/Show - S01E{e:02d}.mkv" for e in (1, 2, 3)]

    def _alike(self) -> dict[str, np.ndarray]:
        return dict.fromkeys(self.FILES, noise(1, pts(60.0)))

    def test_a_stretch_the_season_shares(self, end_ms, logo):
        end_s = end_ms / 1000
        block = IntroCandidate(IntroSegment(0.0, end_s, 1), (Hit(0.0, end_s, self.FILES[1], 0.0),))
        passes = season_matching._passes_stretch_guards(
            self.FILES[0], [block], self._alike(), season_matching.MIN_FILE_START_LENGTH_S
        )
        assert passes is not logo

    def test_an_opening_the_season_turned_down(self, monkeypatch, end_ms, logo):
        monkeypatch.setattr(matcher_mod, "pair_runs", lambda *_args: [Run(0.0, end_ms / 1000, 0.0, end_ms / 1000)])
        assert (season_titles.turned_down_opening(self.FILES[0], self.FILES, self._alike()) is not None) is logo

    def test_a_promo_most_have_as_the_smaller_part_of_their_intros(self, end_ms, logo):
        heard = [(0.0, end_ms / 1000)] * 2
        assert season_known._without_promo(heard, only_part_of=3) == ([] if logo else heard)

    def test_listed_titles_others_play(self, monkeypatch, store, tmp_path, end_ms, logo):
        folder = tmp_path / "media" / "tv" / "Show" / "Season 01"
        folder.mkdir(parents=True)
        path = str(folder / "Show - S01E01.mkv")
        ctx = _ctx(store, _registry(path, ServerType.PLEX), settings_raw=SEASON_RAW)
        monkeypatch.setattr(season_listed, "where_two_agree", lambda *_args: (0, end_ms))
        listed = [Candidate(MarkerType.INTRO, 0, 21_000, Source.INTRODB)]
        found = season_listed.listed_titles(ctx, record(store, path), listed)
        assert (found is None) is logo


@pytest.mark.parametrize(("start_ms", "logo"), [(1_999, True), (2_000, False)])
def test_a_short_stretch_is_a_logo_only_in_the_files_first_2_s(start_ms, logo):
    end_ms = start_ms + 12_000
    assert season_matching.opens_like_a_logo(start_ms / 1000, end_ms / 1000) is logo
    assert season_matching.told_like_a_logo((start_ms, end_ms)) is logo
