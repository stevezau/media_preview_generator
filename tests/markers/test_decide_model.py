"""Which answers are sane for a file (rule 2), its limits, and fitting markers to it."""

import itertools
from dataclasses import replace

import pytest

from media_preview_generator.marker_types import (
    EOF_CLAMP_MS,
    Candidate,
    FileLimits,
    Marker,
    fit_markers_to_end,
    unusable_server_marker,
)
from media_preview_generator.markers import decide_model, decide_sources
from media_preview_generator.markers.audio import fingerprint, season_matching
from media_preview_generator.markers.decide import (
    UNCONFIRMED_OPENING_REASON,
    decide,
)
from media_preview_generator.markers.decide_agreement import (
    file_clock_may_matter,
)
from media_preview_generator.markers.decide_model import (
    DecisionContext,
    DecisionStatus,
    TypeDecision,
    credits_limits_ms,
    earliest_credits_start_ms,
    episode_parts,
    fit_to_readable_end,
    fits_anywhere,
    heard_after_a_scene,
    overlap_ms,
    part_edges_ms,
    read_season_support,
    sanity_problem,
    season_support_label,
    support_of,
)
from media_preview_generator.markers.decision_rules import Rule
from tests.markers.decision_helpers import DUR, MOVIE_DUR, ORDER, SHORT_DUR, S, T, credits, ctx, intro, the_marker


class TestSanity:
    def test_season_audio_listens_up_to_where_an_intro_may_start(self):
        assert fingerprint.WINDOW_FRACTION * 100 == decide_model.LATEST_INTRO_START_PERCENT

    def test_the_stored_reasons_built_from_the_limits_keep_their_wording(self):
        assert decide_sources.LATE_NEEDS_PROOF_REASON == "an intro after 35% of the file needs a second proof"
        assert UNCONFIRMED_OPENING_REASON == (
            "only season audio found an intro, 10 to 20 s at the very start of the file, which can be a logo; the show's"
            " name on screen, IntroDB, TheIntroDB or the show's other episodes need to confirm it"
        )
        logo = sanity_problem(intro(S.INTRODB, 0, 7_000), DecisionContext(DUR, False, frozenset({T.INTRO}), ()))
        assert logo == "online intro shorter than 20 s from the file's first 2 s: a logo at the start of the file"

    @pytest.mark.parametrize(
        ("cand", "is_movie", "duration", "problem"),
        [
            (intro(S.SKIPDB, 0, 30_000), False, DUR, None),
            (intro(S.SKIPDB, 462_000, 490_000), False, DUR, None),  # exactly 35% is allowed
            (intro(S.SKIPDB, 462_001, 490_000), False, DUR, "after 35%"),
            (intro(S.SKIPDB, 10_000, 12_000), False, DUR, "too short"),
            (intro(S.SKIPDB, 10_000, 320_000), False, DUR, "too long"),
            (intro(S.SKIPDB, -1, 20_000), False, DUR, "negative"),
            (credits(S.SKIPDB, 990_000), False, DUR, None),
            (credits(S.SKIPDB, 989_999), False, DUR, "before the last 25%"),
            (credits(S.SKIPDB, 1_300_000, 1_302_500), False, DUR, "too short"),  # 2.5s -- too short, any type
            (credits(S.SKIPDB, 5_100_000), True, MOVIE_DUR, None),  # exactly 900 s from the end is allowed
            (credits(S.SKIPDB, 5_099_999), True, MOVIE_DUR, "more than 900 s"),
            (credits(S.SKIPDB, 4_000_000), False, MOVIE_DUR, "before the last 25%"),
            (credits(S.SKIPDB, 1_380_000, 1_410_534), False, DUR, "starts past the end"),
            (credits(S.SKIPDB, 1_300_000, 1_322_000), False, DUR, None),  # end ≤ 2 s past EOF is clamped
            (credits(S.SKIPDB, 1_300_000, 1_322_001), False, DUR, "ends past the end"),
            (Candidate(T.RECAP, 0, 60_000, S.THEINTRODB), False, DUR, None),
            (Candidate(T.PREVIEW, 1_300_000, 1_320_000, S.THEINTRODB), False, DUR, None),
            # -- preview has the credits 10s start tolerance and no 900s movie limit --
            (Candidate(T.PREVIEW, 4_600_000, 5_000_000, S.THEINTRODB), True, MOVIE_DUR, None),
            # -- boundary cells --
            (intro(S.SKIPDB, 10_000, 13_000), False, DUR, None),  # length exactly 3_000 is allowed
            (intro(S.SKIPDB, 10_000, 12_999), False, DUR, "too short"),  # length 2_999 is rejected
            (intro(S.SKIPDB, 10_000, 310_000), False, DUR, None),  # length exactly 300_000 is allowed
            (intro(S.SKIPDB, 10_000, 310_001), False, DUR, "too long"),  # length 300_001 is rejected
            (intro(S.SKIPDB, DUR, DUR + 1000), False, DUR, "past the end"),  # start exactly at duration
            (intro(S.SKIPDB, 0, 20_000), False, 0, "duration unknown"),  # zero duration
            (intro(S.SKIPDB, 0, 20_000), False, -100, "duration unknown"),  # negative duration
            (intro(S.SKIPDB, 50_000, 40_000), False, DUR, "ends before it starts"),  # end before start
            (credits(S.SKIPDB, 1_300_000, 1_290_000), False, DUR, "ends before it starts"),
            # -- intro/recap must not run to the end of the file --
            (intro(S.SKIPDB, 0, SHORT_DUR - 2_000), False, SHORT_DUR, "runs to end of file"),
            (intro(S.SKIPDB, 0, SHORT_DUR - 2_001), False, SHORT_DUR, None),
            (Candidate(T.RECAP, 0, SHORT_DUR, S.THEINTRODB), False, SHORT_DUR, "runs to end of file"),  # explicit end
            # -- an online intro in the first 2 s shorter than 20 s is a logo (The Fixers: Netflix's "N", 0-7 s) --
            (intro(S.INTRODB, 0, 7_000), False, DUR, "logo at the start of the file"),
            (intro(S.THEINTRODB, 0, 7_000), False, DUR, "logo at the start of the file"),
            (intro(S.INTRODB, 0, 15_000), False, DUR, "logo at the start of the file"),  # FX's rating card and logo
            (intro(S.INTRODB, 1_999, 21_998), False, DUR, "logo at the start of the file"),  # 19_999 long
            (intro(S.INTRODB, 1_999, 21_999), False, DUR, None),  # exactly 20 s long
            (intro(S.INTRODB, 2_000, 9_000), False, DUR, None),  # starts at 2 s
            (intro(S.SKIPDB, 0, 7_000), False, DUR, None),  # SkipDB matches this file's duration
            (intro(S.CHAPTERS, 0, 7_000), False, DUR, None),  # the file's own chapters
            (intro(S.SERVER_MARKERS, 0, 7_000), False, DUR, None),
            # an importer plugin's copy of IntroDB is the same logo; a copy of SkipDB matches this file's duration
            (Candidate(T.INTRO, 0, 7_000, S.SERVER_MARKERS_IMPORTED, copied_from="introdb"), False, DUR, "logo"),
            (Candidate(T.INTRO, 0, 7_000, S.SERVER_MARKERS_IMPORTED, copied_from="skipdb"), False, DUR, None),
            (Candidate(T.RECAP, 0, 7_000, S.THEINTRODB), False, DUR, None),  # a short "previously on" is a recap
            # -- a preview starts in the last 25 % --
            (Candidate(T.PREVIEW, 990_000, None, S.SKIPDB), False, DUR, None),
            (Candidate(T.PREVIEW, 989_999, None, S.SKIPDB), False, DUR, "before the last 25%"),
        ],
    )
    def test_matrix(self, cand, is_movie, duration, problem):
        found = sanity_problem(cand, ctx(is_movie=is_movie, duration=duration))
        if problem is None:
            assert found is None
        else:
            assert found is not None and problem in found

    @pytest.mark.parametrize(
        ("start_b", "expected"),
        [
            (1_300_000, DecisionStatus.DECIDED),
            (1_305_000, DecisionStatus.DECIDED),
            (1_305_001, DecisionStatus.NO_EVIDENCE),
        ],
    )
    def test_preview_agreement_uses_the_10s_start_tolerance(self, start_b, expected):
        # Ends differ by 10s (> the 5s intro/recap tolerance) to prove preview's agreement check
        # is purely start-based, not end-based.
        cands = [
            Candidate(T.PREVIEW, 1_295_000, 1_310_000, S.THEINTRODB),
            Candidate(T.PREVIEW, start_b, 1_320_000, S.SKIPDB),
        ]
        d = decide(cands, ctx(types=(T.PREVIEW,)), {})[T.PREVIEW]
        assert d.status is expected
        if expected is DecisionStatus.DECIDED:
            assert (the_marker(d).start_ms, the_marker(d).end_ms) == (1_295_000, 1_310_000)
            assert the_marker(d).decided_by == ("theintrodb", "skipdb")
        else:
            assert the_marker(d) is None
            assert d.proposed is not None
            assert (d.proposed.start_ms, d.proposed.end_ms) == (1_295_000, 1_310_000)

    def test_clamped_end_is_used_in_marker(self):
        d = decide([credits(S.CHAPTERS, 1_300_000, 1_321_500)], ctx(), {})[T.CREDITS]
        assert the_marker(d).end_ms == DUR

    @pytest.mark.parametrize(
        ("cand", "rule"),
        [
            (intro(S.SEASON_AUDIO, 123_000, 143_000), Rule.LATE_NEEDS_PROOF),
            (intro(S.SEASON_AUDIO, 96_000, 98_000), Rule.SANITY_FAILED),  # late, and 2 s long as well
            (intro(S.SEASON_AUDIO, 10_000, 12_000), Rule.SANITY_FAILED),  # too short, not late
            (credits(S.CREDITS_TEXT, 100_000), Rule.SANITY_FAILED),
        ],
        ids=["only-late", "late-and-short", "short", "early-credits"],
    )
    def test_an_intro_refused_only_for_starting_late_says_it_needs_a_second_proof(self, cand, rule):
        d = decide([cand], ctx(duration=SHORT_DUR), {})[cand.type]
        assert (d.status, d.rule) == (DecisionStatus.NO_EVIDENCE, rule)

    def test_the_reason_counts_the_answers_that_failed(self):
        cands = [intro(S.THEINTRODB, 0, 13_000), intro(S.INTRODB, 0, 14_000)]
        d = decide(cands, ctx(), {})[T.INTRO]
        assert d.reason == "2 answers failed the sanity checks: their times can't be right for this file"


class TestOnlineLogoAtTheFileStart:
    """The Fixers (Netflix): IntroDB gives 0-7 s, the "N" logo, for all 10 episodes, and season audio finds the theme
    (E01 263.0-284.8 s, E07 205.0-227.2 s). Prod left every episode in Needs review ("sources disagree"), proposing
    the logo. An IntroDB or TheIntroDB intro starting in the first 2 s and shorter than 20 s is now dropped as a logo,
    the rule season audio applies to itself (``audio.season_matching.FILE_START_S``), so season audio decides alone."""

    @pytest.mark.parametrize(
        ("duration", "audio"),
        [(2_694_464, (263_036, 284_831)), (2_668_736, (204_955, 227_246))],
        ids=["E01", "E07"],
    )
    @pytest.mark.parametrize("online", [S.INTRODB, S.THEINTRODB])
    def test_season_audio_decides_over_an_online_logo(self, duration, audio, online):
        cands = [intro(online, 0, 7_000), Candidate(T.INTRO, *audio, S.SEASON_AUDIO, 1.0, "9/9")]
        d = decide(cands, ctx(duration=duration), {})[T.INTRO]
        assert (d.status, d.reason) == (DecisionStatus.DECIDED, "single source (season_audio)")
        assert the_marker(d) == Marker(T.INTRO, *audio, ("season_audio",))

    @pytest.mark.parametrize("copied_from", ["introdb", "skipdb"])
    def test_an_importer_plugins_copy_of_the_logo_doesnt_hold_season_audio_back(self, copied_from):
        # A Jellyfin or Emby server whose importer plugin copied IntroDB's 0-7 s: without the rule the copy, a server's
        # marker, is a logo too. A SkipDB copy at 0-7 s is timed on this file: it still disagrees, and it
        # shares nothing with season audio's intro.
        copy = Candidate(T.INTRO, 0, 7_000, S.SERVER_MARKERS_IMPORTED, origin="jf-1", copied_from=copied_from)
        cands = [intro(S.INTRODB, 0, 7_000), copy, Candidate(T.INTRO, 263_036, 284_831, S.SEASON_AUDIO, 1.0, "9/9")]
        d = decide(cands, ctx(duration=2_694_464), {})[T.INTRO]
        if copied_from == "introdb":
            assert (d.status, d.reason) == (DecisionStatus.DECIDED, "single source (season_audio)")
            assert (the_marker(d), d.proposed) == (
                Marker(T.INTRO, 263_036, 284_831, ("season_audio",)),
                None,
            )
        else:
            assert (d.status, the_marker(d)) == (DecisionStatus.NO_EVIDENCE, None)
            assert d.proposed == Marker(T.INTRO, 263_036, 284_831, ("season_audio",))  # season audio ranks first
            assert d.reason == "sources disagree: season audio, SkipDB"

    def test_an_online_logo_alone_is_no_evidence_not_a_proposal(self):
        d = decide([intro(S.INTRODB, 0, 7_000)], ctx(duration=2_694_464), {})[T.INTRO]
        assert (d.status, the_marker(d), d.proposed) == (DecisionStatus.NO_EVIDENCE, None, None)

    def test_a_20_s_online_intro_at_the_start_still_counts(self):
        # Kept, it disagrees with season audio, which the reason says; the two share nothing.
        cands = [intro(S.INTRODB, 0, 20_000), Candidate(T.INTRO, 263_036, 284_831, S.SEASON_AUDIO, 1.0, "9/9")]
        d = decide(cands, ctx(duration=2_694_464), {})[T.INTRO]
        assert (d.status, the_marker(d)) == (DecisionStatus.NO_EVIDENCE, None)
        assert d.proposed == Marker(T.INTRO, 0, 20_000, ("introdb",))
        assert d.reason == "sources disagree: IntroDB/TheIntroDB, season audio"

    def test_a_marker_composed_from_a_kept_online_intro_is_not_judged_as_a_logo(self):
        # IntroDB's 20 s (kept), ranked first, gives the end; Plex's later start makes the marker 18.5 s long.
        order = ("introdb", *(o for o in ORDER if o != "introdb"))
        cands = [intro(S.INTRODB, 0, 20_000), intro(S.SERVER_MARKERS, 1_500, 20_000, "plex")]
        d = decide(cands, ctx(order=order), {})[T.INTRO]
        assert (d.status, d.reason) == (DecisionStatus.DECIDED, "sources agree: introdb, server_markers")
        assert the_marker(d) == Marker(T.INTRO, 1_500, 20_000, ("introdb", "server_markers"))

    def test_the_limits_are_season_audios_own(self):
        assert decide_sources.MIN_SHORT_OPENING_MS == round(season_matching.MIN_SHORT_OPENING_S * 1000)
        assert decide_model.ONLINE_LOGO_BEFORE_MS == round(season_matching.FILE_START_S * 1000)
        assert decide_model.MIN_ONLINE_INTRO_AT_START_MS == round(season_matching.MIN_FILE_START_LENGTH_S * 1000)


class TestMovieCreditsCapFollowsTheWindow:
    """A movie credits start is refused more than the cap before the end; the credits window raises the cap."""

    LONG_MOVIE_MS = 10_800_000  # 3 h: the last-25% rule stays out of the way of a 30 min window

    @pytest.mark.parametrize(
        ("cap_ms", "from_end_ms", "expected"),
        [
            (900_000, 900_000, None),
            (900_000, 900_001, "movie credits start more than 900 s before the end"),
            (1_200_000, 1_200_000, None),
            (1_200_000, 1_200_001, "movie credits start more than 1200 s before the end"),
            (1_800_000, 1_500_000, None),
            (1_800_000, 1_800_001, "movie credits start more than 1800 s before the end"),
        ],
    )
    def test_cap(self, cap_ms, from_end_ms, expected):
        ctx = DecisionContext(
            self.LONG_MOVIE_MS, True, frozenset({T.CREDITS}), (), movie_credits_max_from_end_ms=cap_ms
        )
        candidate = Candidate(T.CREDITS, self.LONG_MOVIE_MS - from_end_ms, None, S.CREDITS_TEXT)
        assert sanity_problem(candidate, ctx) == expected

    def test_an_episode_is_never_capped_by_it(self):
        ctx = DecisionContext(1_320_000, False, frozenset({T.CREDITS}), (), movie_credits_max_from_end_ms=1)
        assert sanity_problem(Candidate(T.CREDITS, 1_000_000, None, S.CREDITS_TEXT), ctx) is None


class TestChosenWindowLetsCreditsStartBeforeTheLast25Percent:
    """The last-25% rule refuses a credits start; a window the user chose overrides it, and Automatic doesn't."""

    EPISODE_MS = 45 * 60_000  # last 25% = 11.25 min
    MOVIE_MS = 100 * 60_000  # last 25% = 25 min

    @pytest.mark.parametrize(
        ("duration_ms", "is_movie", "window_ms", "from_end_ms", "expected"),
        [
            # Automatic (0): unchanged from before the setting existed.
            (EPISODE_MS, False, 0, 12 * 60_000, "credits starts before the last 25% of the file"),
            (EPISODE_MS, False, 0, 11 * 60_000, None),
            # A 20 min TV window: a start 12 min out is fine, 21 min out is past the window.
            (EPISODE_MS, False, 20 * 60_000, 12 * 60_000, None),
            (EPISODE_MS, False, 20 * 60_000, 20 * 60_000, None),
            (EPISODE_MS, False, 20 * 60_000, 20 * 60_000 + 1, "credits starts before the last 25% of the file"),
            # A 30 min movie window on a 100 min film (27 min out is 27% of the file): needs both the cap and this.
            (MOVIE_MS, True, 30 * 60_000, 27 * 60_000, None),
            (MOVIE_MS, True, 30 * 60_000, 30 * 60_000 + 1, "credits starts before the last 25% of the file"),
            (MOVIE_MS, True, 0, 27 * 60_000, "credits starts before the last 25% of the file"),
        ],
    )
    def test_credits_start(self, duration_ms, is_movie, window_ms, from_end_ms, expected):
        ctx = DecisionContext(
            duration_ms,
            is_movie,
            frozenset({T.CREDITS}),
            (),
            movie_credits_max_from_end_ms=max(900_000, window_ms) if is_movie else 900_000,
            credits_window_ms=window_ms,
        )
        candidate = Candidate(T.CREDITS, duration_ms - from_end_ms, None, S.CREDITS_TEXT)
        assert sanity_problem(candidate, ctx) == expected

    def test_a_preview_still_needs_the_last_25_percent(self):
        # The window is about credits; a preview that starts earlier is still refused.
        ctx = DecisionContext(self.EPISODE_MS, False, frozenset({T.PREVIEW}), (), credits_window_ms=30 * 60_000)
        candidate = Candidate(T.PREVIEW, self.EPISODE_MS - 20 * 60_000, None, S.CHAPTERS)
        assert sanity_problem(candidate, ctx) == "preview starts before the last 25% of the file"

    @pytest.mark.parametrize(
        ("from_end_ms", "expected"),
        [
            (10 * 60_000, None),  # the middle of a 20 min episode
            (10 * 60_000 + 1, "credits starts before the last 25% of the file"),
            (18 * 60_000, "credits starts before the last 25% of the file"),  # a mislabelled chapter at 2:00
        ],
    )
    def test_a_window_longer_than_the_file_still_needs_the_second_half(self, from_end_ms, expected):
        episode_ms = 20 * 60_000
        ctx = DecisionContext(episode_ms, False, frozenset({T.CREDITS}), (), credits_window_ms=30 * 60_000)
        candidate = Candidate(T.CREDITS, episode_ms - from_end_ms, None, S.CREDITS_TEXT)
        assert sanity_problem(candidate, ctx) == expected


class TestEarliestCreditsStart:
    """The one earliest credits start both sides read: ``sanity_problem`` refuses exactly the starts before it, and the
    credit text detector never reads further back for one (``detector.find_credits``)."""

    DURATIONS = (999_999, 1_320_000, 1_321_472, 2_700_000, 6_000_003, 10_800_000)
    WINDOWS = (0, 300_000, 600_000, 1_200_000, 1_800_000)

    @staticmethod
    def _ctx(duration_ms, is_movie, window_ms, types=frozenset({T.CREDITS})):
        return DecisionContext(duration_ms, is_movie, types, (), movie_credits_max_from_end_ms=max(
            900_000, window_ms), credits_window_ms=window_ms)  # fmt: skip

    def test_sanity_refuses_exactly_the_credits_starts_before_it(self):
        for duration_ms, is_movie, window_ms in itertools.product(self.DURATIONS, (False, True), self.WINDOWS):
            ctx = self._ctx(duration_ms, is_movie, window_ms)
            earliest = earliest_credits_start_ms(duration_ms, is_movie=is_movie, credits_window_ms=window_ms,
                                                 movie_credits_max_from_end_ms=ctx.movie_credits_max_from_end_ms)  # fmt: skip
            for start in (earliest - 1, earliest, earliest + 1):
                problem = sanity_problem(Candidate(T.CREDITS, start, None, S.CREDITS_TEXT), ctx)
                assert (problem is None) is (start >= earliest), (duration_ms, is_movie, window_ms, start, problem)

    @pytest.mark.parametrize(
        ("duration_ms", "is_movie", "window_ms", "expected_ms"),
        [
            (2_700_000, False, 0, 2_025_000),  # a 45 min episode on Automatic: the last 25 %
            (2_700_000, False, 300_000, 2_025_000),  # a 5 min window reaches less far than the last 25 %
            (2_700_000, False, 1_200_000, 1_500_000),  # a 20 min window reaches further
            (2_700_000, False, 1_800_000, 1_350_000),  # ... but never before the middle
            (7_200_000, True, 0, 6_300_000),  # a 2 h movie on Automatic: the 900 s cap
            (7_200_000, True, 300_000, 6_300_000),  # a small window never lowers the cap
            (7_200_000, True, 1_800_000, 5_400_000),  # a 30 min window raises it, and the last 25 % agrees
            (7_200_000, False, 0, 5_400_000),  # a file of unknown kind isn't capped
        ],
    )
    def test_the_earliest_start(self, duration_ms, is_movie, window_ms, expected_ms):
        cap_ms = max(900_000, window_ms) if is_movie else 900_000
        assert earliest_credits_start_ms(duration_ms, is_movie=is_movie, credits_window_ms=window_ms,
                                         movie_credits_max_from_end_ms=cap_ms) == expected_ms  # fmt: skip

    @pytest.mark.parametrize(
        ("is_episode", "tv_s", "movie_s", "expected"),
        [
            (True, None, None, (0, 900_000)),
            (False, None, None, (0, 900_000)),
            (True, 300, 1800, (300_000, 1_800_000)),  # the movie cap follows the movie window whatever the kind
            (False, 300, 1800, (1_800_000, 1_800_000)),
            (False, 1200, 600, (600_000, 900_000)),  # never below 900 s
        ],
    )
    def test_the_limits_from_the_users_windows(self, is_episode, tv_s, movie_s, expected):
        assert credits_limits_ms(is_episode=is_episode, tv_window_s=tv_s, movie_window_s=movie_s) == expected


class TestUnusableServerMarker:
    """A server's own marker is kept ("Keep Plex's") and stands in for our detection unless it can't be right for this
    file at all: only the impossible cases, never the placement rules our own answers must also pass."""

    BONES_DUR = 2_498_304  # Bones S07E01

    @pytest.mark.parametrize(
        ("candidate", "problem"),
        [
            # Plex's credits on Bones S07E01 start and end after the file does: they can never fire.
            (Candidate(T.CREDITS, 2_578_083, 2_615_648, S.SERVER_MARKERS), "starts past the end of the file"),
            (Candidate(T.CREDITS, 2_400_000, 2_615_648, S.SERVER_MARKERS), "ends past the end of the file"),
            (Candidate(T.CREDITS, 2_450_000, 2_450_000, S.SERVER_MARKERS), "segment too short"),
            (Candidate(T.CREDITS, 2_450_000, 2_440_000, S.SERVER_MARKERS), "ends before it starts"),
            (Candidate(T.INTRO, -1, 30_000, S.SERVER_MARKERS), "negative start"),
            (Candidate(T.CREDITS, BONES_DUR - 2_000, None, S.SERVER_MARKERS), "segment too short"),
        ],
        ids=["starts-past-end", "ends-past-end", "zero-length", "negative-length", "negative-start", "to-the-end-2s"],
    )
    def test_a_marker_that_cant_be_right_says_why(self, candidate, problem):
        assert unusable_server_marker(candidate, FileLimits(self.BONES_DUR)) == problem

    @pytest.mark.parametrize(
        "candidate",
        [
            Candidate(T.CREDITS, 2_464_000, None, S.SERVER_MARKERS),
            Candidate(T.CREDITS, 2_464_000, BONES_DUR + 1_500, S.SERVER_MARKERS),  # within the 2 s end clamp
            Candidate(T.INTRO, 60_000, 95_000, S.SERVER_MARKERS),
            # Placement rules are for our own answers only: Plex may know better, so these are kept.
            Candidate(T.INTRO, 1_500_000, 1_530_000, S.SERVER_MARKERS),  # after 35% of the file
            Candidate(T.INTRO, 10_000, 400_000, S.SERVER_MARKERS),  # longer than 5 minutes
            Candidate(T.CREDITS, 500_000, None, S.SERVER_MARKERS),  # before the last 25%
        ],
        ids=[
            "credits-to-the-end",
            "credits-a-moment-past-the-end",
            "intro",
            "late-intro",
            "long-intro",
            "early-credits",
        ],
    )
    def test_a_marker_that_can_be_right_is_usable(self, candidate):
        assert unusable_server_marker(candidate, FileLimits(self.BONES_DUR)) is None

    def test_plexs_movie_credits_twenty_minutes_before_the_end_are_usable(self):
        # Our own answer would fail the 900 s movie cap; Plex's is kept.
        movie_credits = Candidate(T.CREDITS, MOVIE_DUR - 1_200_000, None, S.SERVER_MARKERS)
        assert unusable_server_marker(movie_credits, FileLimits(MOVIE_DUR)) is None

    @pytest.mark.parametrize("duration_ms", [0, -1])
    def test_a_file_of_unknown_length_leaves_every_marker_usable(self, duration_ms):
        # Nothing to check against: Plex's marker is kept as before.
        marker = Candidate(T.CREDITS, 2_578_083, 2_615_648, S.SERVER_MARKERS)
        assert unusable_server_marker(marker, FileLimits(duration_ms)) is None


class TestAnOnlineCreditsEndJustPastTheFile:
    """IntroDB's and TheIntroDB's times come from another release,
    so credits running to that release's end can end a few seconds past this file's. Game of Thrones S03E08/E09 and
    S05E06: IntroDB's credits agree with credit text within 1 s but end 3.5-4.7 s past the file, so the whole answer was
    dropped and a lone SkipDB answer 30-530 s early held credit text in review. Up to 5 s past the end such an answer
    is now clamped; further (The Big Bang Theory S12E15: 9.8 s past, starting 8 s after the file's credits) it still
    fails."""

    @pytest.mark.parametrize(
        ("duration", "introdb", "text_at", "skipdb"),
        [
            (3_379_712, (3_300_000, 3_384_000), 3_301_000, (2_702_812, 3_379_712)),
            (3_046_304, (2_968_000, 3_051_000), 2_968_000, (2_436_104, 3_046_304)),
            (3_218_528, (3_139_000, 3_222_000), 3_140_000, (3_114_228, 3_218_528)),
        ],
        ids=["got-s03e08", "got-s03e09", "got-s05e06"],
    )
    def test_game_of_thrones_credits_decide_with_introdb_and_credit_text(self, duration, introdb, text_at, skipdb):
        chapter_past_the_end = Candidate(T.CREDITS, duration + 32_613, duration + 32_613, S.CHAPTERS, origin="Credits")
        cands = [
            chapter_past_the_end,
            credits(S.INTRODB, *introdb),
            credits(S.SKIPDB, *skipdb),
            credits(S.CREDITS_TEXT, text_at),
        ]
        x = ctx(duration=duration, types=(T.CREDITS,))
        for order in (cands, cands[::-1]):
            d = decide(order, x, {})[T.CREDITS]
            assert (d.status, d.reason) == (DecisionStatus.DECIDED, "sources agree: introdb, credits_text")
            assert the_marker(d) == Marker(T.CREDITS, introdb[0], duration, ("introdb", "credits_text"))

    @pytest.mark.parametrize(
        ("source", "copied_from", "allowed_ms"),
        [
            (S.INTRODB, "", 5_000),
            (S.THEINTRODB, "", 5_000),
            (S.SERVER_MARKERS_IMPORTED, "introdb", 5_000),
            (S.SKIPDB, "", 2_000),
            (S.CHAPTERS, "", 2_000),
            (S.CREDITS_TEXT, "", 2_000),
            (S.SERVER_MARKERS, "", 2_000),
            (S.SERVER_MARKERS_IMPORTED, "skipdb", 2_000),
            (S.SERVER_MARKERS_IMPORTED, "", 2_000),
        ],
        ids=[
            "introdb",
            "theintrodb",
            "introdb-copy",
            "skipdb",
            "chapters",
            "credits_text",
            "server",
            "skipdb-copy",
            "unknown-copy",
        ],  # fmt: skip
    )
    @pytest.mark.parametrize("mtype", [T.CREDITS, T.PREVIEW], ids=lambda t: t.value)
    def test_how_far_past_the_end_a_credits_or_preview_answer_may_end(self, source, copied_from, allowed_ms, mtype):
        x = ctx(types=(mtype,))
        at_limit = Candidate(mtype, 1_250_000, DUR + allowed_ms, source, copied_from=copied_from)
        past_it = replace(at_limit, end_ms=DUR + allowed_ms + 1)
        assert sanity_problem(at_limit, x) is None
        assert sanity_problem(past_it, x) == "ends past the end of the file"

    def test_an_intro_is_never_allowed_past_the_end(self):
        x = ctx(duration=SHORT_DUR, types=(T.INTRO,))
        assert sanity_problem(intro(S.INTRODB, 60_000, SHORT_DUR + 3_000), x) == "ends past the end of the file"

    @pytest.mark.parametrize(("past_ms", "may_matter"), [(4_000, False), (5_000, False), (5_001, True)])
    def test_the_frame_rate_is_read_only_for_an_answer_still_outside_the_file(self, past_ms, may_matter):
        cands = [credits(S.INTRODB, 1_250_000, DUR + past_ms), credits(S.CREDITS_TEXT, 1_252_000)]
        assert file_clock_may_matter(cands, DUR) is may_matter


class TestSupportOfASeasonAudioAnswer:
    """How many other episodes share the sound, which season audio writes into the answer's label."""

    @pytest.mark.parametrize(
        ("label", "support"),
        [
            ("8/9", 8),
            ("1/1", 1),
            ("12/23", 12),
            ("", 0),
            ("3", 0),
            ("Title Sequence", 0),
            ("a/b", 0),
            ("/9", 0),
            ("x/9", 0),
        ],
    )
    def test_it_is_read_from_the_label_and_0_without_one(self, label, support):
        assert support_of(intro(S.SEASON_AUDIO, 60_000, 90_000, label)) == support

    def test_the_label_written_is_the_one_read(self):
        assert season_support_label(8, 9) == "8/9"  # stored in markers.db: another text would read every season again
        assert read_season_support(season_support_label(8, 9)) == (8, 9)

    @pytest.mark.parametrize(("label", "outweighs"), [("3/9", True), ("2/9", False), ("", False), ("Titles", False)])
    def test_titles_outweigh_a_listing_only_where_three_others_play_them(self, label, outweighs):
        audio = replace(intro(S.SEASON_AUDIO, 60_000, 90_000, label), shows_name=False)
        listed = [intro(S.INTRODB, 200_000, 230_000)]
        assert heard_after_a_scene(audio, listed, DUR) is outweighs


class TestFitToReadableEnd:
    READABLE = 600_000  # a file stating 22:00 whose video stops at 10:00

    def test_fit_drops_start_past_readable_end(self):
        past = credits(S.INTRODB, 1_200_000, 1_320_000)
        at_end = credits(S.CHAPTERS, self.READABLE, None)
        inside = credits(S.CREDITS_TEXT, 500_000, 590_000)

        fitted = fit_to_readable_end([past, at_end, inside], self.READABLE)

        assert fitted.candidates == [inside]
        assert fitted.dropped == [past, at_end]
        assert fitted.trimmed == []

    @pytest.mark.parametrize("end", [None, 1_320_000])
    def test_fit_clamps_end_past_readable_end(self, end):
        cut = credits(S.INTRODB, 500_000, end)

        fitted = fit_to_readable_end([cut], self.READABLE)

        assert fitted.candidates == [replace(cut, end_ms=self.READABLE)]
        assert fitted.trimmed == [cut]
        assert fitted.dropped == []

    def test_fit_leaves_inside_markers(self):
        inside = [intro(S.CHAPTERS, 30_000, 90_000), credits(S.CREDITS_TEXT, 500_000, 590_000)]

        fitted = fit_to_readable_end(inside, self.READABLE)

        assert fitted.candidates == inside
        assert fitted.dropped == fitted.trimmed == []

    def test_fit_changes_nothing_without_a_readable_end(self):
        cands = [credits(S.INTRODB, 1_200_000, None)]

        fitted = fit_to_readable_end(cands, None)

        assert fitted.candidates == cands
        assert fitted.dropped == fitted.trimmed == []


class TestFitMarkersToEnd:
    """What a server's publisher writes for a file whose video its server can only play to ``END``."""

    END = 1_129_000

    def test_a_credits_marker_starting_past_the_end_is_dropped(self):
        past = Marker(T.CREDITS, 3_000_000, 3_361_000, ("credits_text",))

        assert fit_markers_to_end([past], self.END) == []

    def test_a_credits_marker_ending_past_the_end_ends_there(self):
        runs_over = Marker(T.CREDITS, 1_000_000, 3_361_000, ("credits_text",))

        assert fit_markers_to_end([runs_over], self.END) == [replace(runs_over, end_ms=self.END)]

    def test_a_marker_inside_the_end_is_untouched(self):
        inside = Marker(T.CREDITS, 1_000_000, 1_100_000, ("credits_text",))

        assert fit_markers_to_end([inside], self.END) == [inside]

    def test_no_end_changes_nothing(self):
        marker = Marker(T.CREDITS, 3_000_000, 3_361_000, ("credits_text",))

        assert fit_markers_to_end([marker], None) == [marker]


class TestAServersMarkerThatCantBeForThisFile:
    """A file of 100 s; anything shorter than 3 s is nothing to skip."""

    @pytest.mark.parametrize(
        ("start", "end", "usable"),
        [
            (0, 30_000, True),
            (-1, 30_000, False),
            (96_999, None, True),
            (97_001, None, False),  # under 3 s left
            (100_000, None, False),
            (50_000, 100_000 + EOF_CLAMP_MS, True),
            (50_000, 100_000 + EOF_CLAMP_MS + 1, False),
            (50_000, 53_000, True),
            (50_000, 52_999, False),
        ],
    )
    def test_its_limits(self, start, end, usable):
        limits = DecisionContext(100_000, False, frozenset({T.CREDITS}), ORDER)
        assert (unusable_server_marker(credits(S.SERVER_MARKERS, start, end), limits) is None) is usable


class TestWhereOneEpisodeOfSeveralEnds:
    @pytest.mark.parametrize(("duration", "parts"), [(0, 2), (-1, 2), (1_400_000, 1), (1_400_000, 0)])
    def test_an_unknown_length_or_a_single_episode_has_no_edge(self, duration, parts):
        assert part_edges_ms(duration, parts) == []

    def test_a_length_of_one_millisecond_still_has_its_edge(self):
        assert len(part_edges_ms(1, 2)) == 1

    @pytest.mark.parametrize(("name", "parts"), [("S01E01-E06", 6), ("S01E01-E07", 1)])
    def test_a_file_holds_at_most_6_episodes(self, name, parts):
        assert episode_parts(f"/tv/show/{name}.mkv") == parts


class TestWhatTwoAnswersOverlapBy:
    def _answer(self, mtype, *spans):
        markers = tuple(Marker(mtype, a, b, ("chapters",)) for a, b in spans)
        return TypeDecision(mtype, DecisionStatus.DECIDED, markers, None, "given")

    def test_it_is_the_most_any_two_spans_share(self):
        a = self._answer(T.INTRO, (0, 30_000), (100_000, 130_000))
        b = self._answer(T.RECAP, (20_000, 40_000))
        assert overlap_ms(a, b) == 10_000

    def test_spans_apart_or_no_spans_share_nothing(self):
        a = self._answer(T.INTRO, (0, 30_000))
        assert overlap_ms(a, self._answer(T.RECAP, (30_000, 40_000))) == 0
        assert overlap_ms(a, self._answer(T.RECAP)) == 0


@pytest.mark.parametrize(
    ("shows_name", "audio_start", "listed", "outweighs"),
    [
        (False, 60_000, (90_000, 120_000), True),
        (False, 60_000, (30_000, 60_000), True),
        (False, 60_000, (89_999, 120_000), False),
        (False, 60_000, (30_000, 60_001), False),
        (True, 60_000, (200_000, 230_000), False),
        (False, 19_999, (200_000, 230_000), False),
        (False, 20_000, (200_000, 230_000), True),
    ],
    ids=[
        "listing-starts-where-the-titles-end",
        "listing-ends-where-they-start",
        "listing-holds-their-end",
        "listing-holds-their-start",
        "the-name-is-on-screen",
        "no-scene-before-them",
        "a-scene-before-them",
    ],
)
def test_which_heard_titles_outweigh_a_listing(shows_name, audio_start, listed, outweighs):
    """Only titles without the show's name, after a scene, that no listing holds a part of: touching is no part."""
    audio = replace(intro(S.SEASON_AUDIO, audio_start, 90_000, "3/9"), shows_name=shows_name)
    assert heard_after_a_scene(audio, [intro(S.INTRODB, *listed)], DUR) is outweighs


def test_only_an_intro_may_start_anywhere_in_the_file():
    anywhere = replace(ctx(types=(T.INTRO, T.RECAP)), intro_anywhere=True)
    late_recap = Candidate(T.RECAP, 900_000, 930_000, S.SKIPDB)
    assert sanity_problem(intro(S.SKIPDB, 900_000, 930_000), anywhere) is None
    assert sanity_problem(late_recap, anywhere) == "recap starts after 35% of the file"


def test_a_credits_answer_never_passes_for_a_late_intro_listing():
    """Season audio's lookup hands every online answer to this check, credits included."""
    assert fits_anywhere(intro(S.INTRODB, 900_000, 930_000), DUR)
    assert not fits_anywhere(credits(S.INTRODB, 1_200_000), DUR)
