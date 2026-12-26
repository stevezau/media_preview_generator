"""The decision for a type the file has chapters for (rule 3)."""

import itertools
from dataclasses import replace

import pytest

from media_preview_generator.markers import decide_chapters
from media_preview_generator.markers.decide import (
    decide,
)
from media_preview_generator.markers.decide_chapters import (
    AUDIO_OVER_CHAPTER_REASON,
    TEXT_CHECKS_CHAPTER_REASON,
    chapter_hint,
    chapter_over_story,
    credits_chapter_start_ms,
    decide_from_chapters,
    without_story_chapters,
)
from media_preview_generator.markers.decide_model import (
    DecisionContext,
    DecisionStatus,
    intro_chapter_length_ms,
    intro_chapter_limit_ms,
)
from media_preview_generator.markers.decide_sources import (
    SHARED_PART_REASON,
)
from media_preview_generator.markers.decision_rules import Rule
from media_preview_generator.markers.models import (
    Candidate,
    Marker,
)
from tests.markers.decision_helpers import DUR, ORDER, SHORT_DUR, S, T, credits, ctx, intro, the_marker
from tests.markers.pipeline_helpers import SOURCE_ORDER


class TestChapters:
    def test_a_chapter_alone_decides(self):
        d = decide([intro(S.CHAPTERS, 11000, 37000, "Title Sequence")], ctx(), {})[T.INTRO]
        assert d.status is DecisionStatus.DECIDED
        assert (the_marker(d).start_ms, the_marker(d).end_ms, the_marker(d).decided_by) == (11000, 37000, ("chapters",))

    def test_first_intro_chapter_and_last_credits_chapter(self):
        cands = [
            intro(S.CHAPTERS, 5000, 30000),
            intro(S.CHAPTERS, 60000, 90000),
            credits(S.CHAPTERS, 1_200_000, 1_250_000),
            credits(S.CHAPTERS, 1_290_000, None),
        ]
        out = decide(cands, ctx(), {})
        assert the_marker(out[T.INTRO]).start_ms == 5000
        assert (the_marker(out[T.CREDITS]).start_ms, the_marker(out[T.CREDITS]).end_ms) == (1_290_000, DUR)

    def test_chapter_failing_sanity_is_not_used(self):
        # "Opening" scene chapter of 8 minutes is not an intro
        d = decide([intro(S.CHAPTERS, 0, 480_000)], ctx(), {})[T.INTRO]
        assert d.status is DecisionStatus.NO_EVIDENCE
        assert "sanity" in d.reason

    def test_intro_chapter_running_to_file_end_has_no_marker(self):
        # An "Intro" chapter from 0 with no end is a mis-detected scene, not a real intro -- must
        # fail sanity, not decide 0-to-end-of-file.
        d = decide([intro(S.CHAPTERS, 0, None)], ctx(duration=SHORT_DUR), {})[T.INTRO]
        assert d.status is DecisionStatus.NO_EVIDENCE and the_marker(d) is None

    def test_a_later_chapter_a_second_source_agrees_with_is_used_over_the_first(self):
        # A release labels a logo before the titles "Intro" too (Domina S02E04).
        cands = [intro(S.CHAPTERS, 0, 30_000), intro(S.CHAPTERS, 60_000, 100_000), intro(S.SKIPDB, 60_000, 100_000)]
        d = decide(cands, ctx(), {})[T.INTRO]
        assert (d.status, d.reason) == (DecisionStatus.DECIDED, "chapters")
        assert d.markers == (Marker(T.INTRO, 60_000, 100_000, ("chapters",)),)

    def test_a_second_chapter_alone_does_not_contradict_the_first(self):
        cands = [intro(S.CHAPTERS, 0, 30_000), intro(S.CHAPTERS, 60_000, 100_000)]
        d = decide(cands, ctx(), {})[T.INTRO]
        assert (d.status, the_marker(d)) == (
            DecisionStatus.DECIDED,
            Marker(T.INTRO, 0, 30_000, ("chapters",)),
        )

    def test_chapter_within_tolerance_of_two_disagreeing_groups_is_accepted(self):
        # Groups ending at 95 s and 105 s disagree with each other, but the chapter at 100 s is within 5 s of both.
        cands = [
            intro(S.CHAPTERS, 70_000, 100_000),
            intro(S.SKIPDB, 70_000, 95_000),
            intro(S.SEASON_AUDIO, 70_000, 95_000),
            intro(S.SERVER_MARKERS, 70_000, 105_000, "plex-1"),
            intro(S.THEINTRODB, 70_000, 105_000),
        ]
        d = decide(cands, ctx(), {})[T.INTRO]
        assert d.status is DecisionStatus.DECIDED and (the_marker(d).start_ms, the_marker(d).end_ms) == (
            70_000,
            100_000,
        )

    @pytest.mark.parametrize(
        ("chapter_start", "others", "marker"),
        [
            (
                10_000,
                [intro(S.SKIPDB, 80_000, 100_000), intro(S.SEASON_AUDIO, 80_000, 100_000)],
                Marker(T.INTRO, 80_000, 100_000, ("chapters", "skipdb", "season_audio")),
            ),
            # one agreeing source never changes chapters
            (10_000, [intro(S.SKIPDB, 80_000, 100_000)], Marker(T.INTRO, 10_000, 100_000, ("chapters",))),
            # markers from two servers are still one source
            (
                10_000,
                [
                    intro(S.SERVER_MARKERS, 80_000, 100_000, "plex-1"),
                    intro(S.SERVER_MARKERS, 80_000, 100_000, "emby-1"),
                ],
                Marker(T.INTRO, 10_000, 100_000, ("chapters",)),
            ),
            # SkipDB + server markers are two groups; only SkipDB supplies the start, the server
            # markers are credited as agreeing evidence
            (
                10_000,
                [
                    intro(S.SERVER_MARKERS, 80_000, 100_000, "plex-1"),
                    intro(S.SERVER_MARKERS, 80_000, 100_000, "emby-1"),
                    intro(S.SKIPDB, 80_000, 100_000),
                ],
                Marker(T.INTRO, 80_000, 100_000, ("chapters", "skipdb", "server_markers")),
            ),
            # a server marker's later start (90s) shortens the skip (rule 7: servers may shorten, never lengthen)
            (
                10_000,
                [intro(S.SERVER_MARKERS, 90_000, 100_000, "plex-1"), intro(S.SKIPDB, 80_000, 100_000)],
                Marker(T.INTRO, 90_000, 100_000, ("chapters", "skipdb", "server_markers")),
            ),
            # a server marker's earlier start (30s) never lengthens it: SkipDB's 80s stays
            (
                10_000,
                [intro(S.SERVER_MARKERS, 30_000, 100_000, "plex-1"), intro(S.SKIPDB, 80_000, 100_000)],
                Marker(T.INTRO, 80_000, 100_000, ("chapters", "skipdb", "server_markers")),
            ),
            # season_audio agrees on the end without supplying the start; it is still credited
            (
                10_000,
                [intro(S.SKIPDB, 80_000, 100_000), intro(S.SEASON_AUDIO, 60_000, 101_000)],
                Marker(T.INTRO, 80_000, 100_000, ("chapters", "skipdb", "season_audio")),
            ),
            # the chapter's own start (85s) is already the safer one
            (
                85_000,
                [intro(S.SKIPDB, 80_000, 100_000), intro(S.SEASON_AUDIO, 80_000, 100_000)],
                Marker(T.INTRO, 85_000, 100_000, ("chapters",)),
            ),
            # season_audio's end exactly 5s from the chapter's still agrees
            (
                10_000,
                [intro(S.SKIPDB, 80_000, 100_000), intro(S.SEASON_AUDIO, 80_000, 105_000)],
                Marker(T.INTRO, 80_000, 100_000, ("chapters", "skipdb", "season_audio")),
            ),
            # 1 ms further and only one source backs the chapter: its own start stays
            (
                10_000,
                [intro(S.SKIPDB, 80_000, 100_000), intro(S.SEASON_AUDIO, 80_000, 105_001)],
                Marker(T.INTRO, 10_000, 100_000, ("chapters",)),
            ),
            # an equal start is not safer, so nothing is replaced or credited
            (
                80_000,
                [intro(S.SKIPDB, 80_000, 100_000), intro(S.SEASON_AUDIO, 80_000, 100_000)],
                Marker(T.INTRO, 80_000, 100_000, ("chapters",)),
            ),
        ],
    )
    def test_agreeing_sources_give_a_chapter_a_safer_intro_start(self, chapter_start, others, marker):
        cands = [intro(S.CHAPTERS, chapter_start, 100_000), *others]
        for order in (cands, cands[::-1]):
            d = decide(order, ctx(), {})[T.INTRO]
            assert d.status is DecisionStatus.DECIDED
            assert (the_marker(d), d.proposed, d.reason) == (marker, None, "chapters")

    def test_agreeing_sources_give_a_chapter_an_earlier_credits_end(self):
        cands = [
            credits(S.CHAPTERS, 1_200_000),
            credits(S.SKIPDB, 1_205_000, 1_290_000),
            credits(S.THEINTRODB, 1_195_000, 1_300_000),
        ]
        d = decide(cands, ctx(), {})[T.CREDITS]
        assert d.status is DecisionStatus.DECIDED
        assert the_marker(d) == Marker(T.CREDITS, 1_200_000, 1_290_000, ("chapters", "theintrodb", "skipdb"))
        assert (d.proposed, d.reason) == (None, "chapters")

    @pytest.mark.parametrize(
        ("server_end", "end"),
        [
            # Plex's non-final credits end before the post-credits scene: the skip stops there
            (1_230_000, 1_230_000),
            # Plex's final credits run to the end: nothing to shorten, SkipDB's end stays
            (None, 1_290_000),
        ],
    )
    def test_an_agreeing_server_marker_can_end_chapter_credits_earlier(self, server_end, end):
        cands = [
            credits(S.CHAPTERS, 1_200_000),
            credits(S.SKIPDB, 1_205_000, 1_290_000),
            credits(S.SERVER_MARKERS, 1_201_000, server_end, "plex-1"),
        ]
        for order in (cands, cands[::-1]):
            d = decide(order, ctx(), {})[T.CREDITS]
            assert d.status is DecisionStatus.DECIDED
            assert the_marker(d) == Marker(T.CREDITS, 1_200_000, end, ("chapters", "skipdb", "server_markers"))
            assert (d.proposed, d.reason) == (None, "chapters")

    def test_chapter_with_a_safer_edge_failing_sanity_keeps_its_own_edges(self):
        # the agreeing sources' latest start (98s) and the chapter's end (100s) leave a 2s segment: the chapter stands
        # as it is, and the agreeing sources aren't credited
        cands = [
            intro(S.CHAPTERS, 10_000, 100_000),
            intro(S.SKIPDB, 98_000, 101_000),
            intro(S.SEASON_AUDIO, 98_000, 102_000),
        ]
        d = decide(cands, ctx(), {})[T.INTRO]
        assert d.status is DecisionStatus.DECIDED
        assert (the_marker(d), d.proposed) == (Marker(T.INTRO, 10_000, 100_000, ("chapters",)), None)
        assert d.reason == "chapters"

    def test_chapters_survive_a_single_contradicting_source(self):
        # A lone disagreeing source is never enough to override chapters.
        cands = [intro(S.CHAPTERS, 11_000, 37_000), intro(S.THEINTRODB, 127_000, 157_000)]
        d = decide(cands, ctx(), {})[T.INTRO]
        assert d.status is DecisionStatus.DECIDED
        assert (the_marker(d).start_ms, the_marker(d).end_ms, the_marker(d).decided_by) == (
            11_000,
            37_000,
            ("chapters",),
        )

    def test_chapters_contradicted_by_an_agreeing_cluster_are_left_undecided(self):
        cands = [
            intro(S.CHAPTERS, 11_000, 37_000),
            intro(S.THEINTRODB, 127_000, 157_000),
            intro(S.SKIPDB, 128_000, 158_000),
        ]
        d = decide(cands, ctx(), {})[T.INTRO]
        assert d.status is DecisionStatus.NO_EVIDENCE
        assert the_marker(d) is None
        assert d.proposed == Marker(T.INTRO, 11_000, 37_000, ("chapters",))
        assert d.reason == "chapters contradicted by agreeing sources: TheIntroDB, SkipDB"

    def test_credit_text_agreeing_with_the_chapter_keeps_it_against_a_contradicting_cluster(self):
        # Credit text starts where the chapter does; TheIntroDB and SkipDB agree on credits 60 s later. The chapter
        # stands with its own edges, credited with the file's own read.
        cands = [
            credits(S.CHAPTERS, 1_200_000),
            credits(S.CREDITS_TEXT, 1_201_000),
            credits(S.THEINTRODB, 1_260_000),
            credits(S.SKIPDB, 1_261_000),
        ]
        for order in (cands, cands[::-1]):
            d = decide(order, ctx(), {})[T.CREDITS]
            assert d.status is DecisionStatus.DECIDED
            assert (the_marker(d), d.proposed) == (
                Marker(T.CREDITS, 1_200_000, DUR, ("chapters", "credits_text")),
                None,
            )
            assert d.reason == (
                "chapters, credit text agrees; chapters contradicted by agreeing sources: TheIntroDB, SkipDB"
            )

    def test_chapters_contradicted_by_a_cluster_that_includes_a_server_marker(self):
        # A server marker may be one of the two groups in the contradicting cluster.
        cands = [
            intro(S.CHAPTERS, 11_000, 37_000),
            intro(S.THEINTRODB, 127_000, 157_000),
            intro(S.SERVER_MARKERS, 128_000, 158_000, "plex-1"),
        ]
        d = decide(cands, ctx(), {})[T.INTRO]
        assert d.status is DecisionStatus.NO_EVIDENCE
        assert the_marker(d) is None
        assert d.proposed == Marker(T.INTRO, 11_000, 37_000, ("chapters",))
        assert d.reason == "chapters contradicted by agreeing sources: TheIntroDB, a server's own marker"

    @pytest.mark.parametrize("mtype", [T.INTRO, T.RECAP])
    @pytest.mark.parametrize("reverse", [False, True])
    def test_start_segment_chapters_tied_on_start_pick_the_earlier_end(self, mtype, reverse):
        cands = [Candidate(mtype, 0, 30_000, S.CHAPTERS), Candidate(mtype, 0, 90_000, S.CHAPTERS)]
        if reverse:
            cands.reverse()
        d = decide(cands, ctx(types=(mtype,)), {})[mtype]
        assert d.status is DecisionStatus.DECIDED
        assert the_marker(d) == Marker(mtype, 0, 30_000, ("chapters",))
        assert d.proposed is None
        assert d.reason == "chapters"

    @pytest.mark.parametrize("mtype", [T.CREDITS, T.PREVIEW])
    @pytest.mark.parametrize("reverse", [False, True])
    def test_end_segment_chapters_tied_on_start_pick_the_earlier_end(self, mtype, reverse):
        cands = [Candidate(mtype, 1_300_000, 1_310_000, S.CHAPTERS), Candidate(mtype, 1_300_000, None, S.CHAPTERS)]
        if reverse:
            cands.reverse()
        d = decide(cands, ctx(types=(mtype,)), {})[mtype]
        assert d.status is DecisionStatus.DECIDED
        assert the_marker(d) == Marker(mtype, 1_300_000, 1_310_000, ("chapters",))
        assert d.proposed is None
        assert d.reason == "chapters"

    def test_chapters_contradicted_by_an_agreeing_pair_without_a_bridge(self):
        cands = [
            credits(S.CHAPTERS, 1_200_000),
            credits(S.SKIPDB, 1_220_000),
            credits(S.THEINTRODB, 1_220_000),
        ]
        d = decide(cands, ctx(), {})[T.CREDITS]
        assert (d.status, d.markers) == (
            DecisionStatus.DECIDED,
            (Marker(T.CREDITS, 1_220_000, DUR, ("chapters", "theintrodb", "skipdb")),),
        )
        assert d.reason == f"{Rule.LATEST_START.phrase}: chapters and TheIntroDB and SkipDB"
        # A server's own marker elsewhere stays as it is, so nothing is written and the reason says who disagrees.
        d = decide([*cands, credits(S.SERVER_MARKERS, 1_100_000, 1_150_000, "plex-1")], ctx(), {})[T.CREDITS]
        assert (d.status, d.markers) == (DecisionStatus.NO_EVIDENCE, ())
        assert d.proposed == Marker(T.CREDITS, 1_200_000, DUR, ("chapters",))
        assert d.reason == "chapters contradicted by agreeing sources: TheIntroDB, SkipDB"

    def test_chapters_contradicted_by_an_agreeing_pair_behind_a_bridging_source(self):
        # TheIntroDB (10s after the chapter) agrees with both the chapter and the pair, so the three non-chapter
        # sources form one cluster whose winner, TheIntroDB, doesn't contradict the chapter. SkipDB and the server's
        # marker still agree with each other 20s after it, so the chapter doesn't decide, and the server's own marker
        # stays as it is.
        cands = [
            credits(S.CHAPTERS, 1_200_000),
            credits(S.THEINTRODB, 1_210_000),
            credits(S.SKIPDB, 1_220_000),
            credits(S.SERVER_MARKERS, 1_220_000, origin="plex-1"),
        ]
        d = decide(cands, ctx(), {})[T.CREDITS]
        assert (d.status, d.markers) == (DecisionStatus.NO_EVIDENCE, ())
        assert d.proposed == Marker(T.CREDITS, 1_200_000, DUR, ("chapters",))
        assert d.reason == "agreeing sources contradict the result: a server's own marker, SkipDB"

    @pytest.mark.parametrize(
        ("pair_start", "decided_by", "reason"),
        [
            (1_210_000, ("chapters",), "chapters"),
            (
                1_210_001,
                ("chapters", "theintrodb", "skipdb"),
                f"{Rule.LATEST_START.phrase}: chapters and TheIntroDB and SkipDB",
            ),
        ],
    )
    def test_contradicting_pair_must_be_beyond_the_tolerance_of_the_chapter(self, pair_start, decided_by, reason):
        cands = [
            credits(S.CHAPTERS, 1_200_000),
            credits(S.THEINTRODB, pair_start),
            credits(S.SKIPDB, pair_start),
        ]
        d = decide(cands, ctx(), {})[T.CREDITS]
        start = 1_200_000 if decided_by == ("chapters",) else pair_start
        assert (d.markers, d.reason) == ((Marker(T.CREDITS, start, DUR, decided_by),), reason)

    @pytest.mark.parametrize(
        ("partner", "decided", "reason"),
        [
            # TheIntroDB + IntroDB are one source
            (S.INTRODB, Marker(T.CREDITS, 1_200_000, DUR, ("chapters",)), "chapters"),
            # nothing is settled where a server has its own marker
            (
                S.SERVER_MARKERS,
                None,
                "agreeing sources contradict the result: IntroDB/TheIntroDB, a server's own marker",
            ),
        ],
    )
    def test_pair_contradicting_the_chapter_behind_a_bridge_needs_two_independent_groups(
        self, partner, decided, reason
    ):
        # SkipDB ranks first, so it wins the non-chapter cluster and sits 10s from the chapter; the
        # far pair is TheIntroDB plus a partner 20s after the chapter.
        order = ("chapters", "skipdb", "theintrodb", "introdb", "season_audio", "credits_text", "server_markers")
        cands = [
            credits(S.CHAPTERS, 1_200_000),
            credits(S.SKIPDB, 1_210_000),
            credits(S.THEINTRODB, 1_220_000),
            credits(partner, 1_220_000, origin="plex-1"),
        ]
        d = decide(cands, ctx(order=order), {})[T.CREDITS]
        assert (the_marker(d), d.reason) == (decided, reason)
        assert d.proposed == (None if decided else Marker(T.CREDITS, 1_200_000, DUR, ("chapters",)))

    def test_a_cluster_left_with_one_source_never_overrules_a_chapter(self):
        # Credit text and the server's marker agree, but the server's ends before credit text starts, so only credit
        # text's own edges are left of them.
        cands = [credits(S.CHAPTERS, 1_230_000), credits(S.CREDITS_TEXT, 1_247_000)]
        cands.append(credits(S.SERVER_MARKERS, 1_240_000, 1_245_000, "plex"))
        d = decide(cands, ctx(), {})[T.CREDITS]
        assert (d.status, d.rule) == (DecisionStatus.NO_EVIDENCE, Rule.CHAPTERS_CONTRADICTED)

    def test_season_audio_keeps_a_chapter_it_is_not_credited_with(self):
        cands = [intro(S.CHAPTERS, 60_000, 90_000), intro(S.SEASON_AUDIO, 60_000, 95_000)]
        cands.append(intro(S.SERVER_MARKERS, 60_000, 130_000, "plex"))
        cands.append(replace(intro(S.SERVER_MARKERS_IMPORTED, 60_000, 130_000, "jf"), copied_from="skipdb"))
        d = decide(cands, ctx(), {})[T.INTRO]
        assert (d.rule, the_marker(d).decided_by) == (Rule.CHAPTERS, ("chapters",))

    def test_season_audio_backs_no_credits_chapter(self):
        cands = [credits(S.CHAPTERS, 1_250_000), credits(S.SEASON_AUDIO, 1_250_000)]
        d = decide([*cands, credits(S.INTRODB, 1_100_000), credits(S.SKIPDB, 1_100_000)], ctx(), {})[T.CREDITS]
        assert d.rule is Rule.LATEST_START

    def test_a_source_that_disagrees_with_the_chapter_start_doesnt_stop_the_frames_moving_it(self):
        moves = decide_chapters.chapter_hint(1_055_000, moves=True)
        cands = [
            credits(S.CHAPTERS, 1_055_000, 1_322_000),
            credits(S.SERVER_MARKERS, 1_095_000, origin="plex"),
            credits(S.CREDITS_TEXT, 995_000, origin=moves),
        ]
        d = decide(cands, ctx(), {})[T.CREDITS]
        assert "credits_text" in the_marker(d).decided_by


class TestSeasonIntroChapterLimit:
    """An intro chapter far longer than the season's other intro chapters is story, not
    an intro, so it needs an agreeing source."""

    REASON = "Intro chapter is much longer than the rest of the season's"

    @pytest.mark.parametrize(
        ("others", "limit"),
        [
            ((), None),
            ((14_000,), None),  # one other episode isn't a season's habit
            ((14_000, 14_000), 44_000),  # median + 30 s is the larger bound for short intros
            ((13_000, 14_000, 15_000), 44_000),
            ((60_000, 70_000, 80_000), 140_000),  # twice the median is the larger bound for long intros
            ((3_000, 6_931, 7_000, 86_545), 36_965),  # an even count takes the mean of the middle two (6_965.5)
        ],
    )
    def test_limit_needs_two_other_episodes(self, others, limit):
        assert intro_chapter_limit_ms(others) == limit

    def test_the_chosen_intro_chapter_length_uses_the_decision_rules(self):
        chapters = [
            intro(S.CHAPTERS, 60_000, 90_000),
            intro(S.CHAPTERS, 5_000, 30_000),  # the first intro chapter is the one decided
            intro(S.CHAPTERS, 0, 480_000),  # an 8-minute "Intro" fails sanity and never counts
            credits(S.CHAPTERS, 1_290_000),
            intro(S.SKIPDB, 1_000, 100_000),
        ]
        assert intro_chapter_length_ms(chapters, DUR) == 25_000
        assert intro_chapter_length_ms([intro(S.CHAPTERS, 0, None)], SHORT_DUR) is None
        assert intro_chapter_length_ms([], DUR) is None

    @pytest.mark.parametrize(
        ("length", "others"),
        [
            (88_000, (13_000, 14_000, 15_000)),  # Mr. Robot S04E01: 88 s against 14 s
            (125_834, (3_000, 6_931, 7_000, 86_545)),  # Reservation Dogs S01E05: 126 s of story
            (86_545, (3_000, 6_931, 7_000, 125_834)),  # Reservation Dogs S01E06: 87 s of story
        ],
        ids=["mr-robot-s04e01", "reservation-dogs-s01e05", "reservation-dogs-s01e06"],
    )
    def test_flagged_cells_decide_nothing_alone(self, length, others):
        chapter = intro(S.CHAPTERS, 30_000, 30_000 + length, "Intro")
        limit = intro_chapter_limit_ms(others)
        d = decide([chapter], _limited(limit), {})
        assert (d[T.INTRO].status, the_marker(d[T.INTRO]), d[T.INTRO].reason) == (
            DecisionStatus.NO_EVIDENCE,
            None,
            self.REASON,
        )
        assert d[T.INTRO].proposed == Marker(T.INTRO, 30_000, 30_000 + length, ("chapters",))

    @pytest.mark.parametrize(
        ("others", "span"),
        [
            ([intro(S.SEASON_AUDIO, 60_000, 100_000, "8/9")], (60_000, 100_000)),
            ([intro(S.SEASON_AUDIO, 60_000, 100_000, "8/9"), intro(S.INTRODB, 62_000, 110_000)], (62_000, 100_000)),
            ([intro(S.SKIPDB, 60_000, 100_000)], None),  # one database never decides alone
        ],
        ids=["season-audio", "season-audio-and-a-database", "a-database-alone"],
    )
    def test_a_flagged_chapter_doesnt_block_what_decides_without_it(self, others, span):
        d = decide([intro(S.CHAPTERS, 0, 126_000), *others], _limited(40_000), {})[T.INTRO]
        if span is None:
            assert (d.status, d.markers) == (DecisionStatus.NO_EVIDENCE, ())
        else:
            assert (the_marker(d).start_ms, the_marker(d).end_ms) == span

    def test_a_chapter_exactly_at_the_limit_is_not_flagged(self):
        d = decide([intro(S.CHAPTERS, 30_000, 74_000)], _limited(44_000), {})[T.INTRO]
        assert (d.status, d.reason) == (DecisionStatus.DECIDED, "chapters")
        d = decide([intro(S.CHAPTERS, 30_000, 74_001)], _limited(44_000), {})[T.INTRO]
        assert (d.status, the_marker(d), d.reason) == (DecisionStatus.NO_EVIDENCE, None, self.REASON)

    def test_no_limit_means_no_check(self):
        d = decide([intro(S.CHAPTERS, 30_000, 118_000)], ctx(types=(T.INTRO,)), {})[T.INTRO]
        assert (d.status, the_marker(d)) == (
            DecisionStatus.DECIDED,
            Marker(T.INTRO, 30_000, 118_000, ("chapters",)),
        )

    @pytest.mark.parametrize(
        ("other", "expected"),
        [
            # an online source agreeing on the end publishes; its later start shortens the suspect chapter
            (intro(S.SKIPDB, 100_000, 118_500), Marker(T.INTRO, 100_000, 118_000, ("chapters", "skipdb"))),
            # an agreeing source with an earlier start still confirms; the chapter keeps its own start
            (intro(S.INTRODB, 10_000, 116_000), Marker(T.INTRO, 30_000, 118_000, ("chapters", "introdb"))),
            # season audio counts as agreement too
            (intro(S.SEASON_AUDIO, 101_000, 117_000), Marker(T.INTRO, 101_000, 118_000, ("chapters", "season_audio"))),
            # a server marker may still shorten the skip once another source confirms
            (
                [intro(S.SKIPDB, 90_000, 118_500), intro(S.SERVER_MARKERS, 99_000, 119_000, "plex-1")],
                Marker(T.INTRO, 99_000, 118_000, ("chapters", "skipdb", "server_markers")),
            ),
        ],
        ids=["skipdb-later-start", "introdb-earlier-start", "season-audio", "skipdb-and-server-markers"],
    )
    def test_a_flagged_chapter_with_an_agreeing_source_publishes(self, other, expected):
        cands = [intro(S.CHAPTERS, 30_000, 118_000, "Intro"), *(other if isinstance(other, list) else [other])]
        for order in (cands, cands[::-1]):
            d = decide(order, _limited(44_000), {})[T.INTRO]
            assert (d.status, the_marker(d), d.reason) == (DecisionStatus.DECIDED, expected, "chapters")

    @pytest.mark.parametrize(
        "servers",
        [
            [intro(S.SERVER_MARKERS, 99_000, 119_000, "plex-1")],
            [intro(S.SERVER_MARKERS_IMPORTED, 99_000, 119_000, "jf-1")],
            [
                intro(S.SERVER_MARKERS, 99_000, 119_000, "plex-1"),
                intro(S.SERVER_MARKERS_IMPORTED, 98_000, 117_000, "jf-1"),
            ],
        ],
        ids=["server", "importer-copy", "both"],
    )
    def test_a_flagged_chapter_confirmed_only_by_markers_on_servers_decides_nothing(self, servers):
        # Rule 7: a chapter that markers already on servers alone confirm still counts as chapters alone.
        d = decide([intro(S.CHAPTERS, 30_000, 118_000, "Intro"), *servers], _limited(44_000), {})[T.INTRO]
        assert (d.status, the_marker(d), d.reason) == (DecisionStatus.NO_EVIDENCE, None, self.REASON)
        assert d.proposed == Marker(T.INTRO, 30_000, 118_000, ("chapters",))

    def test_a_flagged_chapter_with_a_source_that_disagrees_decides_nothing(self):
        cands = [intro(S.CHAPTERS, 30_000, 118_000, "Intro"), intro(S.SKIPDB, 90_000, 124_000)]
        d = decide(cands, _limited(44_000), {})[T.INTRO]
        assert (d.status, the_marker(d), d.reason) == (DecisionStatus.NO_EVIDENCE, None, self.REASON)
        assert d.proposed == Marker(T.INTRO, 30_000, 118_000, ("chapters",))

    def test_a_flagged_chapter_backed_by_a_start_that_leaves_too_little_keeps_its_own_edges(self):
        # SkipDB confirms the end, but its start (116 s) would leave 2 s: the chapter stands as it is, uncredited.
        cands = [intro(S.CHAPTERS, 30_000, 118_000, "Intro"), intro(S.SKIPDB, 116_000, 120_000)]
        d = decide(cands, _limited(44_000), {})[T.INTRO]
        assert (d.status, d.reason) == (DecisionStatus.DECIDED, "chapters")
        assert (the_marker(d), d.proposed) == (Marker(T.INTRO, 30_000, 118_000, ("chapters",)), None)

    def test_only_intro_chapters_are_checked(self):
        recap = Candidate(T.RECAP, 0, 100_000, S.CHAPTERS, origin="Recap")
        out = decide([recap], DecisionContext(DUR, False, frozenset({T.RECAP}), ORDER, 20_000), {})
        assert (out[T.RECAP].status, out[T.RECAP].reason) == (DecisionStatus.DECIDED, "chapters")

    def test_a_lock_still_wins(self):
        lock = Marker(T.INTRO, 30_000, 118_000, ("user",))
        d = decide([intro(S.CHAPTERS, 30_000, 118_000)], _limited(44_000), {T.INTRO: (lock,)})[T.INTRO]
        assert (d.status, d.reason) == (DecisionStatus.DECIDED, "locked by user")


def _limited(limit):
    return DecisionContext(DUR, False, frozenset({T.INTRO}), ORDER, limit)


def _text_wins(names):
    return "credit text and agreeing sources contradict the chapters: " + names


class TestSkipDbAgainstACreditsChapter:
    """Somebody Somewhere S03E02-E07's HMAX "Credits" chapters start
    40-70 s after the credits do; SkipDB (and Plex's marker, made for an earlier file) say so within 2 s. One source
    never overrides a chapter, but SkipDB's times are this file's (its duration matches), so its disagreement has credit
    text read the file's frames: until it answers nothing is decided for the credits; credit text agreeing with SkipDB
    (or another source, Plex's own marker included) outvotes the chapter, with credit text's start; agreeing with the
    chapter, the chapter stands."""

    DUR = 1_638_304  # Somebody Somewhere S03E05
    CHAPTER = Candidate(T.CREDITS, 1_620_243, 1_638_304, S.CHAPTERS, origin="Credits")
    SKIPDB = credits(S.SKIPDB, 1_559_200, 1_638_300)
    PLEX = credits(S.SERVER_MARKERS, 1_562_444, 1_638_272, origin="plex")

    def _decide(self, cands, order=ORDER):
        x = DecisionContext(self.DUR, False, frozenset({T.CREDITS}), order)
        results = [decide(list(p), x, {})[T.CREDITS] for p in itertools.permutations(cands)]
        assert all(r == results[0] for r in results)
        return results[0]

    def test_skipdb_against_the_chapter_waits_for_credit_text(self):
        d = self._decide([self.CHAPTER, self.SKIPDB])
        chapter = Marker(T.CREDITS, 1_620_243, 1_638_304, ("chapters",))
        assert (d.status, the_marker(d), d.proposed, d.reason) == (
            DecisionStatus.NO_EVIDENCE,
            None,
            chapter,
            TEXT_CHECKS_CHAPTER_REASON,
        )

    def test_credit_text_agreeing_with_skipdb_outvotes_the_chapter_with_its_own_start(self):
        d = self._decide([self.CHAPTER, self.SKIPDB, credits(S.CREDITS_TEXT, 1_560_000)])
        assert (d.status, d.reason) == (DecisionStatus.DECIDED, _text_wins("skipdb, credits_text"))
        assert the_marker(d) == Marker(T.CREDITS, 1_560_000, 1_638_300, ("skipdb", "credits_text"))

    def test_credit_text_agreeing_with_the_chapter_keeps_it(self):
        d = self._decide([self.CHAPTER, self.SKIPDB, credits(S.CREDITS_TEXT, 1_621_000)])
        assert (d.status, d.reason) == (DecisionStatus.DECIDED, "chapters")
        assert the_marker(d) == Marker(T.CREDITS, 1_620_243, 1_638_304, ("chapters",))

    def test_credit_text_agreeing_with_neither_leaves_the_chapter(self):
        d = self._decide([self.CHAPTER, self.SKIPDB, credits(S.CREDITS_TEXT, 1_590_000)])
        assert (d.status, d.reason) == (DecisionStatus.DECIDED, "chapters")

    def test_without_credit_text_among_the_sources_the_chapter_decides_as_before(self):
        order = tuple(s for s in ORDER if s != "credits_text")
        d = self._decide([self.CHAPTER, self.SKIPDB], order=order)
        assert (d.status, d.reason) == (DecisionStatus.DECIDED, "chapters")

    def test_another_source_agreeing_with_the_chapter_needs_no_check(self):
        plex_at_the_chapter = credits(S.SERVER_MARKERS, 1_622_000, None, origin="plex")
        d = self._decide([self.CHAPTER, self.SKIPDB, plex_at_the_chapter])
        assert (d.status, d.reason) == (DecisionStatus.DECIDED, "chapters")

    def test_a_skipdb_importer_copy_is_skipdb_again(self):
        copy = Candidate(T.CREDITS, 1_559_200, 1_638_300, S.SERVER_MARKERS_IMPORTED, origin="jf", copied_from="skipdb")
        d = self._decide([self.CHAPTER, copy])
        assert (d.status, the_marker(d), d.reason) == (
            DecisionStatus.NO_EVIDENCE,
            None,
            TEXT_CHECKS_CHAPTER_REASON,
        )

    def test_a_marker_made_for_an_earlier_file_confirms_nothing_either_way(self):
        stale = replace(self.PLEX, stale=True)
        waiting = self._decide([self.CHAPTER, self.SKIPDB, stale])
        assert (waiting.status, the_marker(waiting), waiting.reason) == (
            DecisionStatus.NO_EVIDENCE,
            None,
            TEXT_CHECKS_CHAPTER_REASON,
        )
        d = self._decide([self.CHAPTER, self.SKIPDB, stale, credits(S.CREDITS_TEXT, 1_560_000)])
        assert the_marker(d) == Marker(T.CREDITS, 1_560_000, 1_638_300, ("skipdb", "credits_text"))

    def test_a_fresh_server_marker_and_skipdb_still_contradict_the_chapter_until_credit_text_reads(self):
        d = self._decide([self.CHAPTER, self.SKIPDB, self.PLEX])
        assert (d.status, the_marker(d), d.reason) == (
            DecisionStatus.NO_EVIDENCE,
            None,
            "chapters contradicted by agreeing sources: SkipDB, a server's own marker",
        )
        assert d.proposed == Marker(T.CREDITS, 1_620_243, 1_638_304, ("chapters",))

    def test_credit_text_joining_skipdb_and_a_server_marker_decides_with_the_text_start(self):
        # Source order would give SkipDB's start (1559.2 s); the file's own frames say 1565.0 s.
        d = self._decide([self.CHAPTER, self.SKIPDB, self.PLEX, credits(S.CREDITS_TEXT, 1_565_000)])
        assert (d.status, d.reason) == (DecisionStatus.DECIDED, _text_wins("skipdb, credits_text, server_markers"))
        assert the_marker(d) == Marker(T.CREDITS, 1_565_000, 1_638_272, ("skipdb", "credits_text", "server_markers"))

    def test_credit_text_agreeing_with_plexs_own_marker_outvotes_the_chapter(self):
        d = self._decide([self.CHAPTER, self.PLEX, credits(S.CREDITS_TEXT, 1_560_000)])
        assert (d.status, d.reason) == (DecisionStatus.DECIDED, _text_wins("credits_text, server_markers"))
        assert (the_marker(d).start_ms, set(the_marker(d).decided_by)) == (
            1_560_000,
            {"credits_text", "server_markers"},
        )

    def test_an_intro_chapter_skipdb_contradicts_still_decides(self):
        cands = [intro(S.CHAPTERS, 60_000, 90_000), intro(S.SKIPDB, 150_000, 200_000)]
        d = decide(cands, ctx(types=(T.INTRO,)), {})[T.INTRO]
        assert (d.status, d.reason) == (DecisionStatus.DECIDED, "chapters")


class TestSeasonAudioChecksAnIntroChapter:
    """Rule 3 (Spring of the Blade S01E14: an "Intro" chapter 0-134 s, IntroDB 0-103 s, the opening
    ending at 106 s): an online answer ending inside an intro chapter has season audio read the file, and season audio
    agreeing with it ends the intro there."""

    CHAPTER = intro(S.CHAPTERS, 0, 134_000, "Intro")

    def test_an_online_answer_ending_inside_the_chapter_waits_for_season_audio(self):
        d = decide([self.CHAPTER, intro(S.INTRODB, 0, 103_000)], ctx(), {})[T.INTRO]
        assert (d.status, the_marker(d), d.reason) == (
            DecisionStatus.NO_EVIDENCE,
            None,
            Rule.AUDIO_CHECKS_CHAPTER.phrase,
        )
        assert d.proposed == Marker(T.INTRO, 0, 134_000, ("chapters",))

    def test_without_season_audio_to_ask_the_chapter_decides_as_before(self):
        # The pipeline leaves season audio out of the order once it has read the file and found nothing, can't run
        # here, or failed to read the file (``LocalDetectorSpec.failed_here``); one source never overrides a chapter.
        order = tuple(s for s in ORDER if s != "season_audio")
        d = decide([self.CHAPTER, intro(S.INTRODB, 0, 103_000)], ctx(order=order), {})[T.INTRO]
        assert (d.status, the_marker(d)) == (
            DecisionStatus.DECIDED,
            Marker(T.INTRO, 0, 134_000, ("chapters",)),
        )

    @pytest.mark.parametrize(
        ("online", "waits"),
        [
            (intro(S.INTRODB, 0, 129_000), False),  # agrees with the chapter's end (5 s)
            (intro(S.INTRODB, 0, 128_999), True),
            (intro(S.INTRODB, 0, 150_000), False),  # ends after the chapter, the shorter skip
            (intro(S.SKIPDB, 0, 103_000), True),
            (intro(S.SERVER_MARKERS_IMPORTED, 0, 103_000, "jellyfin-1"), True),  # an importer's copy of one
            (intro(S.SERVER_MARKERS, 0, 103_000, "plex-1"), False),  # a server's own detection is no online answer
        ],
        ids=["agrees", "just-inside", "after", "skipdb", "imported", "server"],
    )
    def test_which_answers_have_season_audio_check_the_chapter(self, online, waits):
        d = decide([self.CHAPTER, online], ctx(), {})[T.INTRO]
        if waits:
            assert (d.status, d.markers, d.reason) == (
                DecisionStatus.NO_EVIDENCE,
                (),
                Rule.AUDIO_CHECKS_CHAPTER.phrase,
            )
        else:
            assert [(m.start_ms, m.end_ms, m.decided_by) for m in d.markers] == [(0, 134_000, ("chapters",))]

    def test_an_online_answer_ending_before_the_chapter_starts_is_another_segment(self):
        chapter = intro(S.CHAPTERS, 159_500, 196_500, "Intro")
        d = decide([chapter, intro(S.INTRODB, 0, 15_000)], ctx(), {})[T.INTRO]
        assert (d.status, the_marker(d).start_ms) == (DecisionStatus.DECIDED, 159_500)

    def test_season_audio_agreeing_with_the_online_answer_ends_the_intro_there(self):
        cands = [self.CHAPTER, intro(S.INTRODB, 0, 103_000), intro(S.SEASON_AUDIO, 0, 104_211)]
        d = decide(cands, ctx(), {})[T.INTRO]
        assert d.status is DecisionStatus.DECIDED
        assert the_marker(d) == Marker(T.INTRO, 0, 104_211, ("introdb", "season_audio"))
        assert d.reason == decide_chapters.AUDIO_OVER_CHAPTER_REASON + "introdb, season_audio"

    def test_season_audio_agreeing_with_the_chapter_keeps_it(self):
        cands = [self.CHAPTER, intro(S.INTRODB, 0, 103_000), intro(S.SEASON_AUDIO, 5_000, 132_000)]
        d = decide(cands, ctx(), {})[T.INTRO]
        assert (d.status, the_marker(d).end_ms) == (DecisionStatus.DECIDED, 134_000)

    def test_a_chapter_ending_partway_through_the_titles_gives_way_to_season_audio_and_the_online_answers(self):
        # Issue #629, Silo S03E04: the chapter stops before the title card and five sources share its start.
        cands = [
            intro(S.CHAPTERS, 197_800, 295_500, "Intro"),
            intro(S.INTRODB, 198_100, 306_800),
            intro(S.SKIPDB, 197_800, 310_000),
            intro(S.THEINTRODB, 200_000, 311_000),
            intro(S.SEASON_AUDIO, 200_600, 309_600, "7/9"),
        ]
        for order in (cands, cands[::-1]):
            d = decide(order, ctx(duration=2_867_000), {})[T.INTRO]
            assert d.status is DecisionStatus.DECIDED
            assert d.markers == (
                Marker(T.INTRO, 200_600, 310_000, ("theintrodb", "introdb", "skipdb", "season_audio")),
            )
            assert d.reason == decide_chapters.AUDIO_OVER_CHAPTER_REASON + "theintrodb, introdb, skipdb, season_audio"

    @pytest.mark.parametrize(
        "chapter",
        [
            intro(S.CHAPTERS, 120_000, 194_999),
            intro(S.CHAPTERS, 10_000, 60_000),
            intro(S.CHAPTERS, 260_000, 320_000),
            intro(S.CHAPTERS, 60_000, 194_000),
        ],
        ids=["ends-partway", "wholly-before", "wholly-after", "starts-in-the-story"],
    )
    @pytest.mark.parametrize("online", [S.INTRODB, S.THEINTRODB, S.SKIPDB])
    def test_season_audio_and_one_online_answer_beat_the_chapter_wherever_it_lies(self, chapter, online):
        cands = [chapter, intro(online, 120_000, 201_000), intro(S.SEASON_AUDIO, 121_000, 200_000, "8/9")]
        d = decide(cands, ctx(), {})[T.INTRO]
        assert d.status is DecisionStatus.DECIDED
        assert d.reason.startswith(decide_chapters.AUDIO_OVER_CHAPTER_REASON)
        assert the_marker(d).start_ms == 121_000
        assert the_marker(d).end_ms == (201_000 if online is S.SKIPDB else 200_000)
        assert set(the_marker(d).decided_by) == {online.value, "season_audio"}

    @pytest.mark.parametrize(
        "agreeing",
        [
            (intro(S.THEINTRODB, 60_000, 82_000), intro(S.SKIPDB, 60_000, 78_900)),
            (intro(S.SKIPDB, 60_000, 78_900), intro(S.SERVER_MARKERS, 60_000, 79_000, "plex-1")),
            (intro(S.SKIPDB, 60_000, 78_900), intro(S.SEASON_AUDIO_PREVIOUS, 60_000, 79_000)),
        ],
        ids=["online", "with-a-server", "with-the-previous-season"],
    )
    def test_agreeing_answers_without_this_seasons_audio_never_beat_the_chapter(self, agreeing):
        # As on Curb Your Enthusiasm S07E01: the titles end where the chapter does, TheIntroDB and SkipDB run on into
        # the episode.
        d = decide([intro(S.CHAPTERS, 65_000, 72_000), *agreeing], ctx(), {})[T.INTRO]
        assert (d.status, d.markers) == (DecisionStatus.NO_EVIDENCE, ())
        assert d.proposed == Marker(T.INTRO, 65_000, 72_000, ("chapters",))
        assert d.reason.startswith("chapters contradicted by agreeing sources: ")

    @pytest.mark.parametrize("server", [S.SERVER_MARKERS, S.SERVER_MARKERS_IMPORTED])
    def test_season_audio_and_a_servers_marker_never_beat_the_chapter(self, server):
        # Neither is an independent second opinion for season audio (rule 7), so nothing outvotes the chapter.
        cands = [
            intro(S.CHAPTERS, 120_000, 190_000),
            intro(server, 120_000, 201_000, "plex-1"),
            intro(S.SEASON_AUDIO, 121_000, 200_000, "8/9"),
        ]
        d = decide(cands, ctx(), {})[T.INTRO]
        assert (d.status, d.markers) == (DecisionStatus.NO_EVIDENCE, ())
        assert d.proposed == Marker(T.INTRO, 120_000, 190_000, ("chapters",))

    def test_the_cluster_season_audio_is_in_decides_over_the_chapter_and_the_other_cluster(self):
        # Silo S02E09: season audio and IntroDB end 15 s after TheIntroDB and SkipDB do, the chapter 100 s later.
        cands = [
            intro(S.CHAPTERS, 415_500, 492_600),
            intro(S.INTRODB, 314_000, 406_000),
            intro(S.SEASON_AUDIO, 317_700, 405_400, "9/9"),
            intro(S.THEINTRODB, 314_200, 391_200),
            intro(S.SKIPDB, 314_200, 390_900),
        ]
        d = decide(cands, ctx(), {})[T.INTRO]
        assert d.markers == (Marker(T.INTRO, 317_700, 405_400, ("introdb", "season_audio")),)
        assert d.reason.startswith(AUDIO_OVER_CHAPTER_REASON)

    @pytest.mark.parametrize(
        ("audio_end", "kept"), [(251_999, False), (252_000, True), (262_000, True), (262_001, False)]
    )
    def test_season_audio_agreeing_with_the_chapter_keeps_it_against_agreeing_online_answers(self, audio_end, kept):
        # Star Trek: The Next Generation S07E18: the titles end where the chapter and season audio do; IntroDB and
        # SkipDB run on into the episode.
        cands = [
            intro(S.CHAPTERS, 151_000, 257_000, "Intro"),
            intro(S.SEASON_AUDIO, 152_000, audio_end, "24/24"),
            intro(S.INTRODB, 152_000, 297_000),
            intro(S.SKIPDB, 153_000, 293_000),
        ]
        for order in (cands, cands[::-1]):
            d = decide(order, ctx(), {})[T.INTRO]
            if kept:
                assert d.status is DecisionStatus.DECIDED
                assert d.markers == (Marker(T.INTRO, 151_000, 257_000, ("chapters", "season_audio")),)
                assert d.reason == (
                    "chapters, season audio agrees; chapters contradicted by agreeing sources: IntroDB, SkipDB"
                )
            else:
                # Season audio agrees with neither side: only the part all of them share.
                by = ("chapters", "introdb", "skipdb", "season_audio")
                assert d.markers == (Marker(T.INTRO, 153_000, min(257_000, audio_end), by),)
                assert d.reason.startswith(SHARED_PART_REASON)

    def test_season_audio_keeps_the_chapter_when_the_contradicting_pair_hides_behind_a_bridge(self):
        # TheIntroDB agrees with the chapter and with SkipDB, so its cluster doesn't contradict the chapter; SkipDB and
        # the IntroDB answer still agree with each other beyond it.
        cands = [
            intro(S.CHAPTERS, 10_000, 100_000),
            intro(S.SEASON_AUDIO, 10_000, 98_000, "8/9"),
            intro(S.THEINTRODB, 10_000, 105_000),
            intro(S.SKIPDB, 10_000, 106_000),
            intro(S.INTRODB, 10_000, 107_000),
        ]
        d = decide(cands, ctx(), {})[T.INTRO]
        assert d.status is DecisionStatus.DECIDED
        assert the_marker(d).end_ms == 100_000

    def test_the_previous_seasons_audio_doesnt_keep_a_contradicted_chapter(self):
        cands = [
            intro(S.CHAPTERS, 11_000, 37_000),
            intro(S.SEASON_AUDIO_PREVIOUS, 12_000, 38_000),
            intro(S.THEINTRODB, 127_000, 157_000),
            intro(S.SKIPDB, 128_000, 158_000),
        ]
        d = decide(cands, ctx(), {})[T.INTRO]
        assert (d.status, d.markers) == (DecisionStatus.NO_EVIDENCE, ())

    @pytest.mark.parametrize(
        ("audio_end", "skipdb_end", "expected"),
        [(104_000, 108_000, 100_000), (96_000, 92_000, 92_000)],
        ids=["the-agreed-end-is-later", "the-agreed-end-is-earlier"],
    )
    def test_season_audio_agreeing_with_both_sides_takes_the_one_that_ends_first(self, audio_end, skipdb_end, expected):
        cands = [
            intro(S.CHAPTERS, 10_000, 100_000),
            intro(S.SEASON_AUDIO, 10_000, audio_end, "8/9"),
            intro(S.SKIPDB, 10_000, skipdb_end),
        ]
        d = decide(cands, ctx(), {})[T.INTRO]
        assert d.status is DecisionStatus.DECIDED
        assert the_marker(d).end_ms == expected

    def test_season_audio_and_a_database_ending_past_an_unconfirmed_chapter_overrule_it(self):
        cands = [intro(S.CHAPTERS, 76_250, 106_250), intro(S.SEASON_AUDIO, 70_000, 115_000)]
        d = decide([*cands, intro(S.INTRODB, 53_750, 113_750)], ctx(), {})[T.INTRO]
        assert (d.status, d.rule) == (DecisionStatus.DECIDED, Rule.AUDIO_OVER_CHAPTER)

    def test_an_online_answer_agreeing_with_the_chapter_end_keeps_it_from_waiting_for_season_audio(self):
        cands = [intro(S.CHAPTERS, 33_750, 93_750), intro(S.INTRODB, 23_750, 83_750)]
        d = decide([*cands, intro(S.THEINTRODB, 35_000, 95_000)], ctx(), {})[T.INTRO]
        assert (d.status, d.rule) == (DecisionStatus.DECIDED, Rule.CHAPTERS)

    def test_an_overruled_chapter_stays_overruled_when_the_intro_then_meets_a_recap(self):
        cands = [intro(S.CHAPTERS, 76_000, 106_000), intro(S.SEASON_AUDIO, 70_000, 115_000)]
        cands += [intro(S.INTRODB, 54_000, 114_000)]
        cands += [Candidate(T.RECAP, 81_000, 111_000, S.THEINTRODB)]
        cands += [Candidate(T.RECAP, 84_000, 114_000, S.SERVER_MARKERS_IMPORTED, origin="plex", copied_from="skipdb")]
        d = decide(cands, ctx(types=(T.INTRO, T.RECAP)), {})[T.INTRO]
        assert (d.rule, d.proposed.start_ms, d.proposed.end_ms) == (Rule.INTRO_RECAP_OVERLAP, 70_000, 115_000)


class TestCreditsChapterEdges:
    START = 1_200_000
    CHAPTER = credits(S.CHAPTERS, START)

    def _decide(self, *others):
        return decide([self.CHAPTER, *others], ctx(), {})[T.CREDITS]

    def test_a_contradicting_pair_with_credit_text_is_weighed_at_credit_texts_start(self):
        others = [credits(S.INTRODB, self.START + 8_000), credits(S.CREDITS_TEXT, self.START + 14_000)]
        d = decide_from_chapters(T.CREDITS, [self.CHAPTER], others, ctx())
        assert (d.rule, the_marker(d).start_ms) == (Rule.TEXT_OVER_CHAPTER, self.START + 14_000)

    def test_contradicting_pairs_that_disagree_with_each_other_leave_the_chapter_contradicted(self):
        others = (
            credits(S.CREDITS_TEXT, 1_100_000),
            credits(S.INTRODB, 1_100_000),
            credits(S.CREDITS_TEXT, 1_260_000),
            credits(S.SKIPDB, 1_260_000),
        )
        d = decide_from_chapters(T.CREDITS, [self.CHAPTER], list(others), ctx())
        assert d.rule is Rule.CHAPTERS_CONTRADICTED

    def test_a_chapter_a_read_confirms_is_confirmed_by_the_read_alone(self):
        d = self._decide(
            credits(S.CREDITS_TEXT, self.START), credits(S.INTRODB, 1_100_000), credits(S.SKIPDB, 1_100_000)
        )
        assert (d.rule, d.confirmed_by) == (Rule.CHAPTERS_CONFIRMED, ("credits_text",))

    def test_credit_texts_own_other_section_doesnt_keep_a_chapter_it_moved(self):
        hint = chapter_hint(self.START, moves=True)
        d = self._decide(credits(S.CREDITS_TEXT, self.START + 30_000, origin=hint), credits(S.CREDITS_TEXT, self.START))
        assert d.rule is Rule.TEXT_MOVES_CHAPTER

    def test_a_source_exactly_10_s_from_the_chapter_keeps_it_from_being_moved(self):
        hint = chapter_hint(self.START, moves=True)
        d = self._decide(
            credits(S.CREDITS_TEXT, self.START + 30_000, origin=hint), credits(S.SKIPDB, self.START + 10_000)
        )
        assert d.rule is Rule.CHAPTERS

    def test_a_chapter_isnt_moved_to_where_no_credits_would_fit(self):
        hint = chapter_hint(self.START, moves=True, to_ms=DUR - 1_000)
        d = self._decide(credits(S.CREDITS_TEXT, self.START + 30_000, origin=hint))
        assert d.rule is Rule.CHAPTERS


class TestIntroChapterWaitingForSeasonAudio:
    @staticmethod
    def _decide(*others):
        chapter = intro(S.CHAPTERS, 60_000, 150_000)
        return decide([chapter, *others], ctx(order=SOURCE_ORDER), {})[T.INTRO]

    def test_an_answer_ending_exactly_5_s_before_the_chapters_end_agrees_with_it(self):
        d = self._decide(intro(S.SKIPDB, 60_000, 145_000), intro(S.INTRODB, 60_000, 120_000))
        assert d.rule is Rule.CHAPTERS

    def test_an_answer_ending_where_the_chapter_starts_isnt_inside_it(self):
        assert self._decide(intro(S.INTRODB, 20_000, 60_000)).rule is Rule.CHAPTERS

    def test_season_audio_pairs_that_disagree_with_each_other_leave_the_chapter_contradicted(self):
        others = [
            intro(S.SEASON_AUDIO, 180_000, 240_000),
            intro(S.INTRODB, 180_000, 240_000),
            intro(S.SEASON_AUDIO, 300_000, 360_000),
            intro(S.SKIPDB, 300_000, 360_000),
        ]
        chapter = intro(S.CHAPTERS, 60_000, 150_000)
        d = decide_from_chapters(T.INTRO, [chapter], others, ctx(order=SOURCE_ORDER))
        assert d.rule is Rule.CHAPTERS_CONTRADICTED


def test_a_hint_that_keeps_the_chapter_names_no_new_start():
    assert chapter_hint(5_000, moves=False, to_ms=9_000) == chapter_hint(5_000, moves=False)


@pytest.mark.parametrize(
    "answer",
    [intro(S.CHAPTERS, 60_000, 150_000), credits(S.CHAPTERS, 100_000)],
    ids=["an-intro-chapter", "a-credits-chapter-too-early"],
)
def test_only_a_sane_credits_chapter_is_the_one_credit_text_reads_against(answer):
    assert credits_chapter_start_ms([answer], duration_ms=DUR, is_movie=False) is None


def test_only_the_chapters_credit_text_read_as_story_are_left_out():
    story = chapter_over_story(1_200_000, DUR)
    sane = [credits(S.CHAPTERS, 1_200_000), credits(S.SKIPDB, 1_200_000)]
    assert without_story_chapters([story, *sane], sane) == sane[1:]
