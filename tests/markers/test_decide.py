"""Decision rules as a full matrix."""

import collections
import functools
import itertools
import math
import random
from dataclasses import replace
from unittest.mock import patch

import pytest

from media_preview_generator.markers import decide as decide_module
from media_preview_generator.markers.audio import fingerprint, season
from media_preview_generator.markers.decide import (
    AUDIO_OVER_CHAPTER_REASON,
    COPIED_OPENING_REASON,
    HEARD_OPENING_REASON,
    LATEST_START_REASON,
    LISTED_PAST_REASON,
    LISTING_MOVED_REASON,
    MIN_SEGMENT_MS,
    NAME_SHOWN_REASON,
    PLAYS_LATER_REASON,
    SEASON_CONFIRMED_REASON,
    SEASON_CONFIRMED_REASONS,
    SHARED_PART_REASON,
    TEXT_CHECKS_CHAPTER_REASON,
    TEXT_OVER_CHAPTER_REASON,
    UNCONFIRMED_OPENING_REASON,
    DecisionContext,
    DecisionStatus,
    FileLimits,
    TypeDecision,
    chapter_over_story,
    copied_opening,
    credits_limits_ms,
    decide,
    earliest_credits_start_ms,
    file_clock_may_matter,
    fit_markers_to_end,
    fit_to_readable_end,
    heard_after_a_scene,
    intro_chapter_length_ms,
    intro_chapter_limit_ms,
    listing_shift_ms,
    rests_on_a_disagreement,
    sanity_problem,
    shortened_by,
    support_of,
    unusable_server_marker,
)
from media_preview_generator.markers.models import SERVER_SOURCES, Candidate, Marker, MarkerType, Source, spans_problem
from tests.markers.pipeline_helpers import SOURCE_ORDER

T = MarkerType
S = Source
DUR = 1_320_000  # 22:00 episode
SHORT_DUR = 240_000  # 4:00 episode -- big enough for a real intro, small enough that "near the end" is reachable
MOVIE_DUR = 6_000_000  # 100:00 movie
# The seeded draws of TestMatchesReference reach every reason with this order; the classes below that read the previous
# season's audio use the full SOURCE_ORDER.
ORDER = tuple(o for o in SOURCE_ORDER if o != "season_audio_previous")


def ctx(publish_when="medium", is_movie=False, duration=DUR, types=(T.INTRO, T.CREDITS), order=ORDER):
    return DecisionContext(duration, is_movie, publish_when, frozenset(types), order)


def intro(src, start, end, origin=""):
    return Candidate(T.INTRO, start, end, src, origin=origin)


def credits(src, start, end=None, origin=""):
    return Candidate(T.CREDITS, start, end, src, origin=origin)


class TestLockAndDisabled:
    def test_locked_marker_wins_over_everything(self):
        locked = {T.INTRO: (Marker(T.INTRO, 1000, 30000, ("user",), locked=True),)}
        cands = [intro(S.CHAPTERS, 50000, 80000)]
        d = decide(cands, ctx(), locked)[T.INTRO]
        assert d.status is DecisionStatus.DECIDED and d.markers == locked[T.INTRO]

    def test_locked_marker_wins_even_when_its_type_is_disabled(self):
        locked = {T.INTRO: (Marker(T.INTRO, 1000, 30000, ("user",), locked=True),)}
        d = decide([], ctx(types=(T.CREDITS,)), locked)[T.INTRO]
        assert d.status is DecisionStatus.DECIDED and d.markers == locked[T.INTRO]

    def test_lock_with_two_credits_spans_is_returned_whole(self):
        locked = {T.CREDITS: (Marker(T.CREDITS, 5000, 5100, ("user",)), Marker(T.CREDITS, 5200, 6000, ("user",)))}
        d = decide([], ctx(), locked)[T.CREDITS]
        assert d.status is DecisionStatus.DECIDED
        assert [(m.start_ms, m.end_ms) for m in d.markers] == [(5000, 5100), (5200, 6000)]
        assert all(m.locked for m in d.markers)

    def test_a_lock_that_fails_the_span_rules_is_ignored(self):
        overlapping = (Marker(T.CREDITS, 5000, 5300, ("user",)), Marker(T.CREDITS, 5200, 6000, ("user",)))
        d = decide([], ctx(), {T.CREDITS: overlapping})[T.CREDITS]
        assert d.status is DecisionStatus.NO_EVIDENCE

    def test_disabled_type_is_disabled_even_with_chapters(self):
        d = decide([intro(S.CHAPTERS, 0, 30000)], ctx(types=(T.CREDITS,)), {})[T.INTRO]
        assert d.status is DecisionStatus.DISABLED and next(iter(d.markers), None) is None

    def test_locked_value_of_wrong_type_is_ignored_not_treated_as_a_lock(self):
        # A corrupt/legacy value under the key must not crash or silently "decide" with garbage --
        # fall through to the normal candidate-based decision as if nothing were locked.
        locked = {T.INTRO: "not-a-marker"}
        d = decide([intro(S.CHAPTERS, 11000, 37000)], ctx(), locked)[T.INTRO]
        assert d.status is DecisionStatus.DECIDED
        assert d.markers[0].decided_by == ("chapters",)
        assert d.markers[0].start_ms == 11000

    def test_locked_value_with_mismatched_type_for_its_key_is_ignored(self):
        # The value under T.INTRO is itself a real Marker, just the wrong type -- must not be
        # treated as an intro lock either.
        locked = {T.INTRO: (Marker(T.CREDITS, 1000, 30000, ("user",), locked=True),)}
        d = decide([intro(S.CHAPTERS, 11_000, 37_000)], ctx(), locked)[T.INTRO]
        assert d.status is DecisionStatus.DECIDED
        assert d.markers[0].decided_by == ("chapters",)

    def test_all_four_types_always_present_in_result(self):
        assert set(decide([], ctx(), {})) == set(T)


class TestChapters:
    def test_a_chapter_alone_decides(self):
        d = decide([intro(S.CHAPTERS, 11000, 37000, "Title Sequence")], ctx(), {})[T.INTRO]
        assert d.status is DecisionStatus.DECIDED
        assert (d.markers[0].start_ms, d.markers[0].end_ms, d.markers[0].decided_by) == (11000, 37000, ("chapters",))

    def test_first_intro_chapter_and_last_credits_chapter(self):
        cands = [
            intro(S.CHAPTERS, 5000, 30000),
            intro(S.CHAPTERS, 60000, 90000),
            credits(S.CHAPTERS, 1_200_000, 1_250_000),
            credits(S.CHAPTERS, 1_290_000, None),
        ]
        out = decide(cands, ctx(), {})
        assert out[T.INTRO].markers[0].start_ms == 5000
        assert (out[T.CREDITS].markers[0].start_ms, out[T.CREDITS].markers[0].end_ms) == (1_290_000, DUR)

    def test_chapter_failing_sanity_is_not_used(self):
        # "Opening" scene chapter of 8 minutes is not an intro
        d = decide([intro(S.CHAPTERS, 0, 480_000)], ctx(), {})[T.INTRO]
        assert d.status is DecisionStatus.NO_EVIDENCE
        assert "sanity" in d.reason

    def test_intro_chapter_running_to_file_end_has_no_marker(self):
        # An "Intro" chapter from 0 with no end is a mis-detected scene, not a real intro -- must
        # fail sanity, not decide 0-to-end-of-file.
        d = decide([intro(S.CHAPTERS, 0, None)], ctx(duration=SHORT_DUR), {})[T.INTRO]
        assert d.status is DecisionStatus.NO_EVIDENCE and next(iter(d.markers), None) is None

    def test_a_later_chapter_a_second_source_agrees_with_is_used_over_the_first(self):
        # A release labels a logo before the titles "Intro" too (Domina S02E04).
        cands = [intro(S.CHAPTERS, 0, 30_000), intro(S.CHAPTERS, 60_000, 100_000), intro(S.SKIPDB, 60_000, 100_000)]
        d = decide(cands, ctx(), {})[T.INTRO]
        assert (d.status, d.reason) == (DecisionStatus.DECIDED, "chapters")
        assert d.markers == (Marker(T.INTRO, 60_000, 100_000, ("chapters",)),)

    def test_a_second_chapter_alone_does_not_contradict_the_first(self):
        cands = [intro(S.CHAPTERS, 0, 30_000), intro(S.CHAPTERS, 60_000, 100_000)]
        d = decide(cands, ctx(), {})[T.INTRO]
        assert (d.status, next(iter(d.markers), None)) == (
            DecisionStatus.DECIDED,
            Marker(T.INTRO, 0, 30_000, ("chapters",)),
        )

    def test_chapter_within_tolerance_of_two_disagreeing_groups_is_accepted(self):
        # Groups ending at 95 s and 105 s disagree with each other, but the chapter at 100 s is within 5 s of both.
        cands = [
            intro(S.CHAPTERS, 70_000, 100_000),
            intro(S.SKIPDB, 70_000, 95_000),
            intro(S.SEASON_AUDIO, 70_000, 95_000),
            intro(S.CREDITS_TEXT, 70_000, 105_000),
            intro(S.THEINTRODB, 70_000, 105_000),
        ]
        d = decide(cands, ctx(), {})[T.INTRO]
        assert d.status is DecisionStatus.DECIDED and (d.markers[0].start_ms, d.markers[0].end_ms) == (70_000, 100_000)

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
            assert (next(iter(d.markers), None), d.proposed, d.reason) == (marker, None, "chapters")

    def test_agreeing_sources_give_a_chapter_an_earlier_credits_end(self):
        cands = [
            credits(S.CHAPTERS, 1_200_000),
            credits(S.SKIPDB, 1_205_000, 1_290_000),
            credits(S.SEASON_AUDIO, 1_195_000, 1_300_000),
        ]
        d = decide(cands, ctx(), {})[T.CREDITS]
        assert d.status is DecisionStatus.DECIDED
        assert next(iter(d.markers), None) == Marker(
            T.CREDITS, 1_200_000, 1_290_000, ("chapters", "skipdb", "season_audio")
        )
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
            assert next(iter(d.markers), None) == Marker(
                T.CREDITS, 1_200_000, end, ("chapters", "skipdb", "server_markers")
            )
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
        assert (next(iter(d.markers), None), d.proposed) == (Marker(T.INTRO, 10_000, 100_000, ("chapters",)), None)
        assert d.reason == "chapters"

    def test_chapters_survive_a_single_contradicting_source(self):
        # A lone disagreeing source is never enough to override chapters.
        cands = [intro(S.CHAPTERS, 11_000, 37_000), intro(S.THEINTRODB, 127_000, 157_000)]
        d = decide(cands, ctx(), {})[T.INTRO]
        assert d.status is DecisionStatus.DECIDED
        assert (d.markers[0].start_ms, d.markers[0].end_ms, d.markers[0].decided_by) == (11_000, 37_000, ("chapters",))

    def test_chapters_contradicted_by_an_agreeing_cluster_are_left_undecided(self):
        cands = [
            intro(S.CHAPTERS, 11_000, 37_000),
            intro(S.THEINTRODB, 127_000, 157_000),
            intro(S.SKIPDB, 128_000, 158_000),
        ]
        d = decide(cands, ctx(), {})[T.INTRO]
        assert d.status is DecisionStatus.NO_EVIDENCE
        assert next(iter(d.markers), None) is None
        assert d.proposed == Marker(T.INTRO, 11_000, 37_000, ("chapters",))
        assert d.reason == "chapters contradicted by agreeing sources: theintrodb, skipdb"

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
            assert (next(iter(d.markers), None), d.proposed) == (
                Marker(T.CREDITS, 1_200_000, DUR, ("chapters", "credits_text")),
                None,
            )
            assert d.reason == (
                "chapters, credit text agrees; chapters contradicted by agreeing sources: theintrodb, skipdb"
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
        assert next(iter(d.markers), None) is None
        assert d.proposed == Marker(T.INTRO, 11_000, 37_000, ("chapters",))
        assert d.reason == "chapters contradicted by agreeing sources: theintrodb, server_markers"

    @pytest.mark.parametrize("mtype", [T.INTRO, T.RECAP])
    @pytest.mark.parametrize("reverse", [False, True])
    def test_start_segment_chapters_tied_on_start_pick_the_earlier_end(self, mtype, reverse):
        cands = [Candidate(mtype, 0, 30_000, S.CHAPTERS), Candidate(mtype, 0, 90_000, S.CHAPTERS)]
        if reverse:
            cands.reverse()
        d = decide(cands, ctx(types=(mtype,)), {})[mtype]
        assert d.status is DecisionStatus.DECIDED
        assert next(iter(d.markers), None) == Marker(mtype, 0, 30_000, ("chapters",))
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
        assert next(iter(d.markers), None) == Marker(mtype, 1_300_000, 1_310_000, ("chapters",))
        assert d.proposed is None
        assert d.reason == "chapters"

    def test_chapters_contradicted_by_an_agreeing_pair_without_a_bridge(self):
        cands = [
            credits(S.CHAPTERS, 1_200_000),
            credits(S.SKIPDB, 1_220_000),
            credits(S.SEASON_AUDIO, 1_220_000),
        ]
        d = decide(cands, ctx(), {})[T.CREDITS]
        assert (d.status, d.markers) == (
            DecisionStatus.DECIDED,
            (Marker(T.CREDITS, 1_220_000, DUR, ("chapters", "skipdb", "season_audio")),),
        )
        assert d.reason == f"{LATEST_START_REASON}: chapters and SkipDB and season audio"
        # A server's own marker elsewhere stays as it is, so nothing is written and the reason says who disagrees.
        d = decide([*cands, credits(S.SERVER_MARKERS, 1_100_000, 1_150_000, "plex-1")], ctx(), {})[T.CREDITS]
        assert (d.status, d.markers) == (DecisionStatus.NO_EVIDENCE, ())
        assert d.proposed == Marker(T.CREDITS, 1_200_000, DUR, ("chapters",))
        assert d.reason == "chapters contradicted by agreeing sources: skipdb, season_audio"

    def test_chapters_contradicted_by_an_agreeing_pair_behind_a_bridging_source(self):
        # TheIntroDB (10s after the chapter) agrees with both the chapter and the pair, so the
        # three non-chapter sources form one cluster whose winner, TheIntroDB, doesn't contradict
        # the chapter. SkipDB and season_audio still agree with each other 20s after it, so the chapter doesn't decide:
        # the latest start does.
        cands = [
            credits(S.CHAPTERS, 1_200_000),
            credits(S.THEINTRODB, 1_210_000),
            credits(S.SKIPDB, 1_220_000),
            credits(S.SEASON_AUDIO, 1_220_000),
        ]
        d = decide(cands, ctx(), {})[T.CREDITS]
        everyone = ("chapters", "theintrodb", "skipdb", "season_audio")
        assert (d.status, d.markers) == (DecisionStatus.DECIDED, (Marker(T.CREDITS, 1_220_000, DUR, everyone),))
        assert d.reason == f"{LATEST_START_REASON}: chapters and TheIntroDB and SkipDB and season audio"

    @pytest.mark.parametrize(
        ("pair_start", "decided_by", "reason"),
        [
            (1_210_000, ("chapters",), "chapters"),
            (
                1_210_001,
                ("chapters", "theintrodb", "skipdb", "season_audio"),
                f"{LATEST_START_REASON}: chapters and TheIntroDB and SkipDB and season audio",
            ),
        ],
    )
    def test_contradicting_pair_must_be_beyond_the_tolerance_of_the_chapter(self, pair_start, decided_by, reason):
        cands = [
            credits(S.CHAPTERS, 1_200_000),
            credits(S.THEINTRODB, 1_205_000),
            credits(S.SKIPDB, pair_start),
            credits(S.SEASON_AUDIO, pair_start),
        ]
        d = decide(cands, ctx(), {})[T.CREDITS]
        start = 1_200_000 if decided_by == ("chapters",) else pair_start
        assert (d.markers, d.reason) == ((Marker(T.CREDITS, start, DUR, decided_by),), reason)

    @pytest.mark.parametrize(
        ("partner", "decided", "reason"),
        [
            # TheIntroDB + IntroDB are one source
            (S.INTRODB, Marker(T.CREDITS, 1_200_000, DUR, ("chapters",)), "chapters"),
            (
                S.SEASON_AUDIO,
                Marker(T.CREDITS, 1_220_000, DUR, ("chapters", "skipdb", "theintrodb", "season_audio")),
                f"{LATEST_START_REASON}: chapters and SkipDB and TheIntroDB and season audio",
            ),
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
        assert (next(iter(d.markers), None), d.reason) == (decided, reason)
        assert d.proposed == (None if decided else Marker(T.CREDITS, 1_200_000, DUR, ("chapters",)))


class TestAgreement:
    @pytest.mark.parametrize(
        ("a", "b", "expected", "detail"),
        [
            # "a" always precedes "b" in ORDER, so a's own end (checked edge) wins -- unless "b" reads this file and
            # "a" is timed on another release (TheIntroDB): then b's end does. The start (unchecked edge) is the
            # later/safer of the two, a server marker's included: it may shorten the skip. `detail` is (start, end)
            # when decided, the start of the reason otherwise.
            (S.THEINTRODB, S.SKIPDB, DecisionStatus.DECIDED, (128_000, 157_000)),
            (S.THEINTRODB, S.SEASON_AUDIO, DecisionStatus.DECIDED, (128_000, 160_000)),
            (S.SKIPDB, S.SERVER_MARKERS, DecisionStatus.DECIDED, (128_000, 157_000)),
            # dependent pair = one source
            (S.THEINTRODB, S.INTRODB, DecisionStatus.NO_EVIDENCE, "only TheIntroDB and IntroDB have the intro"),
            # an importer plugin's copy on a server is the crowd answer again
            (
                S.INTRODB,
                S.SERVER_MARKERS_IMPORTED,
                DecisionStatus.NO_EVIDENCE,
                "only IntroDB and a server's imported marker have the intro",
            ),
            (
                S.THEINTRODB,
                S.SERVER_MARKERS_IMPORTED,
                DecisionStatus.NO_EVIDENCE,
                "only TheIntroDB and a server's imported marker have the intro",
            ),
            (S.SKIPDB, S.SERVER_MARKERS_IMPORTED, DecisionStatus.DECIDED, (128_000, 157_000)),
        ],
    )
    def test_intro_pairs(self, a, b, expected, detail):
        cands = [intro(a, 127_000, 157_000), intro(b, 128_000, 160_000)]
        d = decide(cands, ctx(), {})[T.INTRO]
        assert d.status is expected
        if expected is DecisionStatus.DECIDED:
            assert (d.markers[0].start_ms, d.markers[0].end_ms) == detail
            assert set(d.markers[0].decided_by) == {a.value, b.value}
            assert d.proposed is None
        else:
            assert next(iter(d.markers), None) is None
            assert d.proposed is not None
            assert d.proposed.start_ms == 127_000  # "a" outranks "b"
            assert d.reason == f"{detail}; an online answer needs a check against the file"

    def test_dependent_pair_plus_local_source_decides(self):
        cands = [
            intro(S.THEINTRODB, 127_000, 157_000),
            intro(S.INTRODB, 128_000, 160_000),
            intro(S.SEASON_AUDIO, 126_000, 158_000),
        ]
        d = decide(cands, ctx(), {})[T.INTRO]
        assert d.status is DecisionStatus.DECIDED
        assert d.markers[0].decided_by == ("theintrodb", "introdb", "season_audio")

    def test_two_server_markers_from_different_servers_are_one_source(self):
        cands = [
            intro(S.SERVER_MARKERS, 127_000, 157_000, "plex-1"),
            intro(S.SERVER_MARKERS, 127_500, 157_200, "emby-1"),
        ]
        d = decide(cands, ctx(), {})[T.INTRO]
        assert d.status is DecisionStatus.NO_EVIDENCE
        assert next(iter(d.markers), None) is None
        assert d.proposed == Marker(T.INTRO, 127_000, 157_000, ("server_markers",))
        assert d.reason == "only a server's own marker has the intro; a server's marker needs another source to agree"

    @pytest.mark.parametrize(
        ("end_b", "expected"), [(162_000, DecisionStatus.DECIDED), (162_001, DecisionStatus.NO_EVIDENCE)]
    )
    def test_intro_end_tolerance_is_5s(self, end_b, expected):
        cands = [intro(S.THEINTRODB, 127_000, 157_000), intro(S.SKIPDB, 120_000, end_b)]
        d = decide(cands, ctx(), {})[T.INTRO]
        assert d.status is expected
        if expected is DecisionStatus.DECIDED:
            assert (d.markers[0].start_ms, d.markers[0].end_ms) == (127_000, 157_000)
            assert d.markers[0].decided_by == ("theintrodb", "skipdb")
        else:
            assert next(iter(d.markers), None) is None
            assert d.proposed == Marker(T.INTRO, 127_000, 157_000, ("theintrodb",))
            assert d.reason == "sources disagree: introdb/theintrodb, skipdb"

    @pytest.mark.parametrize(
        ("start_b", "expected"), [(1_305_000, DecisionStatus.DECIDED), (1_305_001, DecisionStatus.NO_EVIDENCE)]
    )
    def test_credits_start_tolerance_is_10s(self, start_b, expected):
        cands = [credits(S.THEINTRODB, 1_295_000), credits(S.SKIPDB, start_b, 1_320_000)]
        d = decide(cands, ctx(), {})[T.CREDITS]
        assert d.status is expected
        if expected is DecisionStatus.DECIDED:
            assert (d.markers[0].start_ms, d.markers[0].end_ms) == (1_295_000, DUR)
            assert d.markers[0].decided_by == ("theintrodb", "skipdb")
        else:
            assert next(iter(d.markers), None) is None
            assert d.proposed == Marker(T.CREDITS, 1_295_000, DUR, ("theintrodb",))
            assert d.reason == "sources disagree: introdb/theintrodb, skipdb"

    def test_checked_edge_comes_from_highest_precedence_confirming_source(self):
        cands = [intro(S.SKIPDB, 129_000, 157_800), intro(S.THEINTRODB, 127_894, 156_824)]
        d = decide(cands, ctx(), {})[T.INTRO]
        # end (checked) is TheIntroDB's own -- it wins on precedence; start (unchecked) is the
        # later/safer of the two starts, which happens to be SkipDB's.
        assert (d.markers[0].start_ms, d.markers[0].end_ms) == (129_000, 156_824)
        assert d.markers[0].decided_by == ("theintrodb", "skipdb")

    def test_user_source_order_changes_precedence(self):
        order = ("skipdb", "theintrodb", "introdb", "chapters", "season_audio", "credits_text", "server_markers")
        cands = [intro(S.SKIPDB, 129_000, 157_800), intro(S.THEINTRODB, 127_894, 156_824)]
        d = decide(cands, ctx(order=order), {})[T.INTRO]
        assert d.markers[0].end_ms == 157_800  # skipdb now outranks theintrodb, so its own end wins

    def test_source_missing_from_user_order_falls_back_to_lowest_precedence(self):
        # season_audio is intentionally left out of the order below; it must still be usable,
        # just sorted after every source the user did rank.
        order = ("theintrodb", "skipdb")
        cands = [intro(S.THEINTRODB, 127_000, 157_000), intro(S.SEASON_AUDIO, 126_000, 158_000)]
        d = decide(cands, ctx(order=order), {})[T.INTRO]
        assert d.status is DecisionStatus.DECIDED
        assert d.markers[0].decided_by == ("theintrodb", "season_audio")

    def test_agreeing_clusters_compose_checked_and_safer_edges(self):
        # start (unchecked) comes from SkipDB, the later of the two starts; end (checked)
        # comes from TheIntroDB, the source-order winner.
        cands = [intro(S.THEINTRODB, 0, 157_000), intro(S.SKIPDB, 120_000, 158_000)]
        d = decide(cands, ctx(), {})[T.INTRO]
        assert d.status is DecisionStatus.DECIDED
        assert (d.markers[0].start_ms, d.markers[0].end_ms) == (120_000, 157_000)
        assert d.markers[0].decided_by == ("theintrodb", "skipdb")
        assert d.proposed is None
        assert "sources agree" in d.reason

    def test_agreeing_clusters_compose_checked_and_safer_edges_for_credits(self):
        # start (checked) from TheIntroDB; end (unchecked) is the earlier of the two ends,
        # which is SkipDB's -- TheIntroDB's own end is None (runs to EOF).
        cands = [credits(S.THEINTRODB, 1_295_000), credits(S.SKIPDB, 1_296_000, 1_310_000)]
        d = decide(cands, ctx(), {})[T.CREDITS]
        assert d.status is DecisionStatus.DECIDED
        assert (d.markers[0].start_ms, d.markers[0].end_ms) == (1_295_000, 1_310_000)
        assert d.markers[0].decided_by == ("theintrodb", "skipdb")
        assert d.proposed is None
        assert "sources agree" in d.reason

    def test_credits_time_must_come_from_a_confirmed_candidate(self):
        # TheIntroDB's own start (1251s) is 15s from the nearest independent source (Plex, 1266s)
        # -- outside the 10s tolerance -- so it must not win just because it has the highest
        # source precedence. IntroDB's credits end at 1269s, so neither server start is far enough
        # inside the skip to shorten it (rule 7) and the start stays the one the sources decided.
        cands = [
            credits(S.THEINTRODB, 1_251_000),
            credits(S.INTRODB, 1_257_000, 1_269_000),
            credits(S.SERVER_MARKERS, 1_266_000, origin="plex-1"),
            credits(S.SERVER_MARKERS, 1_272_000, origin="jellyfin-1"),
        ]
        d = decide(cands, ctx(), {})[T.CREDITS]
        assert d.status is DecisionStatus.DECIDED
        assert (d.markers[0].start_ms, d.markers[0].end_ms) == (1_257_000, 1_269_000)
        assert d.markers[0].decided_by == ("introdb", "server_markers")

    def test_intro_time_must_come_from_a_confirmed_candidate(self):
        # TheIntroDB's own end (152s) is 6s from the nearest independent source (158s) -- outside
        # the 5s tolerance.
        cands = [
            intro(S.THEINTRODB, 120_000, 152_000),
            intro(S.INTRODB, 120_000, 153_000),
            intro(S.SERVER_MARKERS, 120_000, 158_000, "plex-1"),
            intro(S.SERVER_MARKERS, 120_000, 161_000, "jellyfin-1"),
        ]
        d = decide(cands, ctx(), {})[T.INTRO]
        assert d.status is DecisionStatus.DECIDED
        assert (d.markers[0].start_ms, d.markers[0].end_ms) == (120_000, 153_000)
        assert d.markers[0].decided_by == ("introdb", "server_markers")

    def test_unchecked_edge_supplier_is_credited_in_decided_by(self):
        # A server's marker supplies neither the checked edge (TheIntroDB wins on precedence, and a server marker
        # never does) nor does it directly agree with the winner (diff 8s > 5s tolerance) -- but it DOES supply the
        # published (safer, latest) start, so it must still be credited. (Season audio here would read the file,
        # and then SkipDB's end would be the agreed one: TestTheFilesOwnIntroEnd.)
        cands = [
            intro(S.THEINTRODB, 10_000, 40_000),
            intro(S.SKIPDB, 20_000, 44_000),
            intro(S.SERVER_MARKERS, 30_000, 48_000, origin="plex-1"),
        ]
        d = decide(cands, ctx(), {})[T.INTRO]
        assert d.status is DecisionStatus.DECIDED
        assert (d.markers[0].start_ms, d.markers[0].end_ms) == (30_000, 40_000)
        assert d.markers[0].decided_by == ("theintrodb", "skipdb", "server_markers")

    def test_unchecked_credits_end_comes_from_every_confirming_candidate_and_credits_its_supplier(self):
        # TheIntroDB wins the start; season_audio (16s later, so not agreeing with TheIntroDB
        # directly) is confirmed through SkipDB and supplies the earliest end.
        cands = [
            credits(S.THEINTRODB, 1_000_000),
            credits(S.SKIPDB, 1_008_000, 1_300_000),
            credits(S.SEASON_AUDIO, 1_016_000, 1_280_000),
        ]
        d = decide(cands, ctx(), {})[T.CREDITS]
        assert d.status is DecisionStatus.DECIDED
        assert next(iter(d.markers), None) == Marker(
            T.CREDITS, 1_000_000, 1_280_000, ("theintrodb", "skipdb", "season_audio")
        )
        assert d.proposed is None
        assert d.reason == "sources agree: theintrodb, skipdb, season_audio"

    # Season audio with a server's own markers alone doesn't decide : TestSeasonAudioSources.
    @pytest.mark.parametrize(("first", "partner"), [(S.SEASON_AUDIO, S.CREDITS_TEXT), (S.SKIPDB, S.SERVER_MARKERS)])
    def test_agreeing_pair_without_a_bridge_decides(self, first, partner):
        cands = [intro(first, 60_000, 100_000), intro(partner, 60_000, 100_000, "plex-1")]
        d = decide(cands, ctx(), {})[T.INTRO]
        assert d.status is DecisionStatus.DECIDED
        assert next(iter(d.markers), None) == Marker(T.INTRO, 60_000, 100_000, (first.value, partner.value))
        assert d.proposed is None
        assert d.reason == f"sources agree: {first.value}, {partner.value}"

    @pytest.mark.parametrize(
        ("partner", "groups"),
        [(S.CREDITS_TEXT, "credit text, season audio"), (S.SERVER_MARKERS, "season audio, a server's own marker")],
    )
    def test_season_audio_ends_an_intro_whose_result_it_only_gave_the_start_of(self, partner, groups):
        # TheIntroDB (104s) agrees with both SkipDB (108s) and the pair (100s), so SkipDB wins the merged cluster.
        # Season audio is credited there for the start alone; its own end is 8 s from the result's. The pair undoes that
        # result, and the answers season audio agrees with decide.
        cands = [
            intro(S.SEASON_AUDIO, 60_000, 100_000),
            intro(partner, 60_000, 100_000, "plex-1"),
            intro(S.THEINTRODB, 60_000, 104_000),
            intro(S.SKIPDB, 60_000, 108_000),
        ]
        d = decide(cands, ctx(), {})[T.INTRO]
        assert d.markers == (Marker(T.INTRO, 60_000, 100_000, ("theintrodb", "season_audio", partner.value)),)
        assert d.reason == (
            f"sources agree: theintrodb, season_audio, {partner.value}; agreeing sources contradict the result: "
            f"{groups}, the side season audio agrees with is used"
        )

    @pytest.mark.parametrize(
        ("pair_end", "expected"), [(103_000, DecisionStatus.DECIDED), (102_999, DecisionStatus.NO_EVIDENCE)]
    )
    def test_contradicting_pair_must_be_beyond_the_tolerance_of_the_result(self, pair_end, expected):
        # SkipDB ranks first and wins at 108s; TheIntroDB (104s) bridges it to IntroDB and a server's marker at
        # `pair_end`. Nothing here read the file, so an agreeing pair outside the tolerance still undoes the result.
        order = ("skipdb", "theintrodb", "introdb", "chapters", "season_audio", "credits_text", "server_markers")
        cands = [
            intro(S.SKIPDB, 60_000, 108_000),
            intro(S.THEINTRODB, 60_000, 104_000),
            intro(S.INTRODB, 60_000, pair_end),
            intro(S.SERVER_MARKERS, 60_000, pair_end, "plex-1"),
        ]
        d = decide(cands, ctx(order=order), {})[T.INTRO]
        marker = Marker(T.INTRO, 60_000, 108_000, ("skipdb", "theintrodb", "introdb", "server_markers"))
        assert d.status is expected
        if expected is DecisionStatus.DECIDED:
            assert (next(iter(d.markers), None), d.proposed) == (marker, None)
            assert d.reason == "sources agree: skipdb, theintrodb, introdb, server_markers"
        else:
            assert (next(iter(d.markers), None), d.proposed) == (None, marker)
            assert d.reason == "agreeing sources contradict the result: IntroDB/TheIntroDB, a server's own marker"

    @pytest.mark.parametrize("partner", [S.INTRODB, S.CREDITS_TEXT])
    def test_a_pair_behind_a_bridge_does_not_undo_an_intro_season_audio_agrees_with(self, partner):
        # SkipDB ranks first and wins at 108s; season_audio (104s) bridges it to TheIntroDB and a partner at 100s.
        # Season audio read this file and agrees with the result, so the pair at 100s doesn't undo it.
        order = ("skipdb", "season_audio", "theintrodb", "introdb", "chapters", "credits_text", "server_markers")
        cands = [
            intro(S.SKIPDB, 60_000, 108_000),
            intro(S.SEASON_AUDIO, 60_000, 104_000),
            intro(S.THEINTRODB, 60_000, 100_000),
            intro(partner, 60_000, 100_000),
        ]
        d = decide(cands, ctx(order=order), {})[T.INTRO]
        assert d.status is DecisionStatus.DECIDED
        assert d.markers == (Marker(T.INTRO, 60_000, 108_000, ("skipdb", "season_audio", "theintrodb", partner.value)),)

    def test_the_intro_cluster_that_holds_season_audio_wins_a_conflict(self):
        cands = [
            intro(S.THEINTRODB, 60_000, 90_000),
            intro(S.SERVER_MARKERS, 60_000, 90_000, "plex-1"),
            intro(S.SEASON_AUDIO, 120_000, 150_000),
            intro(S.SKIPDB, 120_000, 150_000),
        ]
        d = decide(cands, ctx(), {})[T.INTRO]
        assert d.status is DecisionStatus.DECIDED
        assert d.markers == (Marker(T.INTRO, 120_000, 150_000, ("skipdb", "season_audio")),)
        assert d.reason == (
            "sources agree: skipdb, season_audio; agreeing sources conflict: IntroDB/TheIntroDB vs SkipDB, "
            "the side season audio agrees with is used"
        )

    def test_composed_marker_failing_sanity_decides_nothing(self):
        # The checked edge (end=50_000) and the safer unchecked edge (start=49_000, the later of
        # the two starts) combine into a 1 s segment -- too short to publish, and nothing here read the file.
        cands = [intro(S.THEINTRODB, 10_000, 50_000), intro(S.SKIPDB, 49_000, 52_000)]
        d = decide(cands, ctx(), {})[T.INTRO]
        assert d.status is DecisionStatus.NO_EVIDENCE
        assert next(iter(d.markers), None) is None
        assert d.proposed == Marker(T.INTRO, 10_000, 50_000, ("theintrodb",))  # the winner's own edges
        assert d.reason == "agreeing sources disagree on the other edge"

    @pytest.mark.parametrize(
        ("source", "level"),
        [(S.SEASON_AUDIO, "medium"), (S.SEASON_AUDIO, "high"), (S.SEASON_AUDIO_PREVIOUS, "medium")],
        ids=["season-audio-medium", "season-audio-high", "hint-medium"],
    )
    def test_composed_intro_marker_failing_sanity_decides_nothing_whatever_audio_read_the_file(self, source, level):
        # The audio source ranks first and wins the end (50 s); with SkipDB's later start (49 s) the composed marker
        # is 1 s long. Season audio's own 10-50 s is sane, but an intro disagreement writes nothing: the winner's own
        # marker is proposed.
        order = (source.value, *(o for o in ORDER if o != source.value))
        own = Marker(T.INTRO, 10_000, 50_000, (source.value,))
        cands = [intro(source, 10_000, 50_000), intro(S.SKIPDB, 49_000, 52_000)]
        for given in (cands, cands[::-1]):
            d = decide(given, ctx(level, order=order), {})[T.INTRO]
            assert (d.status, next(iter(d.markers), None), d.proposed) == (DecisionStatus.NO_EVIDENCE, None, own)
            assert d.reason == "agreeing sources disagree on the other edge"

    @pytest.mark.parametrize(("level", "decides"), [("medium", True), ("high", False)])
    def test_composed_credits_marker_failing_sanity_gives_way_to_credit_texts_own_edges(self, level, decides):
        # Credit text's start (1290 s, over 5 s from SkipDB's, so it supplies the start) with SkipDB's earlier end
        # (1292 s) is a 2 s marker. Credit text's own 1290 s to the end is sane: at "medium" it decides with its own
        # edges; at "high" nothing is decided and the winner's own marker is proposed.
        own = Marker(T.CREDITS, 1_290_000, DUR, ("credits_text",))
        cands = [credits(S.CREDITS_TEXT, 1_290_000), credits(S.SKIPDB, 1_284_000, 1_292_000)]
        for given in (cands, cands[::-1]):
            d = decide(given, ctx(level), {})[T.CREDITS]
            if decides:
                assert (d.status, next(iter(d.markers), None), d.proposed) == (DecisionStatus.DECIDED, own, None)
                assert d.reason == "single source (credits_text); agreeing sources disagree on the other edge"
            else:
                assert (d.status, next(iter(d.markers), None), d.proposed) == (DecisionStatus.NO_EVIDENCE, None, own)
                assert d.reason == "agreeing sources disagree on the other edge"

    @pytest.mark.parametrize("with_audio", [True, False])
    def test_two_conflicting_intro_clusters_need_season_audio_in_one(self, with_audio):
        # Two pairs far apart. Season audio read this file, so its pair decides; without it neither does.
        cands = [
            intro(S.THEINTRODB, 10_000, 40_000),
            intro(S.SKIPDB, 11_000, 41_000),
            intro(S.INTRODB, 81_000, 111_000),
            intro(S.SERVER_MARKERS, 82_000, 112_000),
        ]
        if with_audio:
            cands.append(intro(S.SEASON_AUDIO, 80_000, 110_000))
        d = decide(cands, ctx(), {})[T.INTRO]
        if with_audio:
            # Season audio supplies the end: IntroDB is timed on another release.
            assert d.markers == (Marker(T.INTRO, 82_000, 110_000, ("introdb", "season_audio", "server_markers")),)
        else:
            assert (d.status, d.markers) == (DecisionStatus.NO_EVIDENCE, ())
            assert d.reason == "agreeing sources conflict: IntroDB/TheIntroDB"

    def test_two_conflicting_clusters_decide_with_the_one_that_holds_credit_text(self):
        # Credit text read this file's frames: its cluster decides, composed as it would be alone (the server's later
        # start shortens the skip).
        cands = [
            credits(S.THEINTRODB, 1_251_000),
            credits(S.SKIPDB, 1_255_000),
            credits(S.CREDITS_TEXT, 1_290_000),
            credits(S.SERVER_MARKERS, 1_295_000, origin="plex-1"),
        ]
        d = decide(cands, ctx(), {})[T.CREDITS]
        assert d.status is DecisionStatus.DECIDED
        assert (next(iter(d.markers), None), d.proposed) == (
            Marker(T.CREDITS, 1_290_000, DUR, ("credits_text", "server_markers")),
            None,
        )
        assert d.reason == (
            "sources agree: credits_text, server_markers; agreeing sources conflict (IntroDB/TheIntroDB vs "
            "credit text), the side credit text agrees with is used"
        )

    def test_conflicting_clusters_that_all_hold_credit_text_start_at_its_start(self):
        # Black Mirror S01E03: IntroDB and TheIntroDB start 10 s apart, credit text agrees with both.
        cands = [
            credits(S.INTRODB, 1_248_000),
            credits(S.CREDITS_TEXT, 1_249_000),
            credits(S.THEINTRODB, 1_258_300),
            credits(S.SKIPDB, 1_264_000, 1_321_000),
        ]
        d = decide(cands, ctx(), {})[T.CREDITS]
        assert d.status is DecisionStatus.DECIDED
        assert next(iter(d.markers)).start_ms == 1_249_000
        assert "the side credit text agrees with is used" in d.reason

    def test_duplicate_candidates_from_one_source_alone_do_not_fake_independence(self):
        cands = [intro(S.THEINTRODB, 127_000, 157_000), intro(S.THEINTRODB, 127_500, 157_500)]
        d = decide(cands, ctx(), {})[T.INTRO]
        assert d.status is DecisionStatus.NO_EVIDENCE and next(iter(d.markers), None) is None

    def test_duplicate_candidates_from_one_source_count_as_one_vote(self):
        cands = [
            intro(S.THEINTRODB, 127_000, 157_000),
            intro(S.THEINTRODB, 127_500, 157_500),
            intro(S.SKIPDB, 127_800, 157_800),
        ]
        d = decide(cands, ctx(), {})[T.INTRO]
        assert d.status is DecisionStatus.DECIDED
        assert d.markers[0].decided_by == ("theintrodb", "skipdb")  # the duplicate is counted once

    def test_confidence_breaks_tie_among_same_precedence_candidates(self):
        # Two candidates from the same source (tied precedence and tied Source-enum order) but
        # different confidence, plus a corroborating independent source so the cluster decides.
        # Confidence is the only thing that picks between the tied pair.
        low_confidence = Candidate(T.INTRO, 127_000, 157_000, S.THEINTRODB, confidence=0.5)
        high_confidence = Candidate(T.INTRO, 127_500, 157_500, S.THEINTRODB, confidence=0.9)
        corroborating = intro(S.SKIPDB, 127_800, 157_800)
        d = decide([low_confidence, high_confidence, corroborating], ctx(), {})[T.INTRO]
        assert d.status is DecisionStatus.DECIDED
        assert d.markers[0].end_ms == 157_500  # the higher-confidence candidate wins the tie

    @pytest.mark.parametrize(
        ("odd_confidence", "odd_end", "zero_end"),
        [
            (math.nan, 103_000, 100_000),
            (math.inf, 103_000, 100_000),
            (-math.inf, 100_000, 103_000),
            (math.nan, 100_000, 103_000),
        ],
    )
    def test_non_finite_confidence_ranks_as_zero(self, odd_confidence, odd_end, zero_end):
        # Counted as 0.0, the odd candidate ties with the 0.0 one on confidence, so the shorter skip
        # (end 100s) wins in both input orders.
        odd = Candidate(T.INTRO, 60_000, odd_end, S.SKIPDB, confidence=odd_confidence)
        zero = Candidate(T.INTRO, 60_000, zero_end, S.SKIPDB, confidence=0.0)
        corroborating = intro(S.SEASON_AUDIO, 60_000, 101_000)
        for cands in ([odd, zero, corroborating], [corroborating, zero, odd]):
            d = decide(cands, ctx(), {})[T.INTRO]
            assert d.status is DecisionStatus.DECIDED
            assert next(iter(d.markers), None) == Marker(T.INTRO, 60_000, 100_000, ("skipdb", "season_audio"))

    def test_source_precedence_tie_breaks_by_enum_order_before_confidence(self):
        # season_audio and credits_text are both absent from this order -> tied fallback
        # precedence. season_audio comes first in the Source enum, so it must win the tie even
        # though it has far lower confidence.
        order = ("theintrodb",)
        season_audio = Candidate(T.INTRO, 10_000, 40_000, S.SEASON_AUDIO, confidence=0.1)
        credits_text = Candidate(T.INTRO, 10_500, 40_500, S.CREDITS_TEXT, confidence=0.99)
        d = decide([season_audio, credits_text], ctx(order=order), {})[T.INTRO]
        assert d.status is DecisionStatus.DECIDED
        assert d.markers[0].end_ms == 40_000  # season_audio's own end, not credits_text's
        assert d.markers[0].decided_by == ("season_audio", "credits_text")

    def test_season_audio_and_credits_text_are_independent_of_each_other(self):
        cands = [intro(S.SEASON_AUDIO, 10_000, 40_000), intro(S.CREDITS_TEXT, 10_500, 40_500)]
        d = decide(cands, ctx(), {})[T.INTRO]
        assert d.status is DecisionStatus.DECIDED
        assert d.markers[0].decided_by == ("season_audio", "credits_text")

    def test_transitive_agreement_does_not_credit_a_member_that_supplies_no_edge_and_never_agrees_with_the_winner(self):
        # A agrees with B, B agrees with C, but A does not agree with C. C must not be credited
        # in decided_by just because it reached the merged evidence pool via B -- unless it also
        # happens to supply the published (unchecked) edge, which is a separate rule and not
        # the case here: C's own end (1_320_000) is later than the winner's (1_310_000), so it
        # does not supply the earliest-end edge either.
        a = Candidate(T.CREDITS, 1_000_000, 1_310_000, S.THEINTRODB)
        b = Candidate(T.CREDITS, 1_008_000, 1_312_000, S.SKIPDB)
        c = Candidate(T.CREDITS, 1_016_000, 1_320_000, S.SEASON_AUDIO)
        d = decide([a, b, c], ctx(), {})[T.CREDITS]
        assert d.status is DecisionStatus.DECIDED
        assert (d.markers[0].start_ms, d.markers[0].end_ms) == (1_000_000, 1_310_000)
        assert d.markers[0].decided_by == ("theintrodb", "skipdb")  # season_audio excluded

    def test_server_marker_ranked_first_never_supplies_the_time(self):
        # Even when the user's own order ranks server markers first, they still can't supply a
        # time -- only confirm one.
        order = ("server_markers", "theintrodb", "introdb", "skipdb", "season_audio", "credits_text", "chapters")
        cands = [intro(S.SERVER_MARKERS, 127_000, 157_000, "plex-1"), intro(S.THEINTRODB, 127_500, 157_500)]
        d = decide(cands, ctx(order=order), {})[T.INTRO]
        assert d.status is DecisionStatus.DECIDED
        assert (d.markers[0].start_ms, d.markers[0].end_ms) == (127_500, 157_500)  # theintrodb's own edges
        assert d.markers[0].decided_by == ("server_markers", "theintrodb")  # decided_by still follows the order

    @pytest.mark.parametrize("reverse", [False, True])
    @pytest.mark.parametrize(
        ("crowd_end", "server_end", "marker"),
        [
            # R&M S01E07 shape: the crowd's credits run to the end of the file; Plex's non-final credits end 28s
            # after they start, before the post-credits scene -- the agreeing server marker shortens the skip.
            (None, 1_267_413, Marker(T.CREDITS, 1_239_000, 1_267_413, ("theintrodb", "server_markers"))),
            # Plex's final credits run to the end as well: nothing shorter, the end of the file stays
            (None, None, Marker(T.CREDITS, 1_239_000, DUR, ("theintrodb", "server_markers"))),
            # a server marker that ends later never lengthens the crowd's skip
            (1_280_000, None, Marker(T.CREDITS, 1_239_000, 1_280_000, ("theintrodb", "server_markers"))),
        ],
    )
    def test_an_agreeing_server_marker_shortens_crowd_credits_but_never_lengthens_them(
        self, crowd_end, server_end, marker, reverse
    ):
        # Plex's start (0.4s later) agrees, but the start is the checked edge and a server marker never supplies it.
        cands = [credits(S.THEINTRODB, 1_239_000, crowd_end), credits(S.SERVER_MARKERS, 1_239_413, server_end, "p")]
        d = decide(cands[:: -1 if reverse else 1], ctx(), {})[T.CREDITS]
        assert d.status is DecisionStatus.DECIDED
        assert (next(iter(d.markers), None), d.proposed) == (marker, None)

    @pytest.mark.parametrize("reverse", [False, True])
    def test_an_agreeing_server_marker_gives_a_crowd_intro_over_a_cold_open_a_later_start(self, reverse):
        cands = [intro(S.INTRODB, 0, 95_000), intro(S.SERVER_MARKERS, 62_000, 94_500, "plex-1")]
        d = decide(cands[:: -1 if reverse else 1], ctx(), {})[T.INTRO]
        assert next(iter(d.markers), None) == Marker(T.INTRO, 62_000, 95_000, ("introdb", "server_markers"))

    def test_server_markers_alone_never_supply_both_edges(self):
        # Plex and an imported copy agree, but neither is a source that may publish: nothing is decided, with no crash
        # on a cluster that has no non-server member.
        cands = [
            intro(S.SERVER_MARKERS, 62_000, 95_000, "plex-1"),
            intro(S.SERVER_MARKERS_IMPORTED, 62_000, 95_500, "jellyfin-1"),
        ]
        for publish_when in ("high", "medium"):
            d = decide(cands, ctx(publish_when), {})[T.INTRO]
            assert d.status is DecisionStatus.NO_EVIDENCE
            assert next(iter(d.markers), None) is None
            assert d.proposed == Marker(T.INTRO, 62_000, 95_000, ("server_markers",))
            assert d.reason == (
                "only a server's own marker and a server's imported marker have the intro; a server's marker needs "
                "another source to agree"
            )

    def test_an_imported_server_copy_does_not_confirm_its_crowd_source_but_plex_does(self):
        cands = [
            intro(S.INTRODB, 24_046, 114_105),
            intro(S.SERVER_MARKERS_IMPORTED, 24_046, 114_105, "jellyfin-1"),
            intro(S.SERVER_MARKERS, 30_000, 113_900, "plex-1"),
        ]
        d = decide(cands, ctx(), {})[T.INTRO]
        assert d.status is DecisionStatus.DECIDED
        assert next(iter(d.markers), None) == Marker(
            T.INTRO, 30_000, 114_105, ("introdb", "server_markers", "server_markers_imported")
        )

    @pytest.mark.parametrize(
        ("order", "reason"),
        [
            (tuple(s for s in ORDER if s != "season_audio"), "agreeing sources contradict the result: "
             "IntroDB/TheIntroDB, a server's own marker"),
            # The imported copy ends inside the chapter: season audio, among the sources, checks it first (rule 3).
            (ORDER, "chapters contradicted by an online answer; waiting for season audio to check them"),
        ],
        ids=["no-season-audio", "season-audio"],
    )  # fmt: skip
    def test_plex_and_an_imported_copy_agreeing_against_a_chapter_leave_it_undecided(self, order, reason):
        cands = [
            intro(S.CHAPTERS, 105_272, 194_986),
            intro(S.SERVER_MARKERS, 24_500, 113_900, "plex-1"),
            intro(S.SERVER_MARKERS_IMPORTED, 24_046, 114_105, "jellyfin-1"),
        ]
        d = decide(cands, ctx(order=order), {})[T.INTRO]
        assert (d.status, next(iter(d.markers), None)) == (DecisionStatus.NO_EVIDENCE, None)
        assert d.proposed == Marker(T.INTRO, 105_272, 194_986, ("chapters",))
        assert d.reason == reason


class TestSingleSource:
    @pytest.mark.parametrize(
        ("cands", "medium", "reason"),
        [
            # SkipDB's duration match proves the cut, not the edges: an online answer like IntroDB's
            (
                [intro(S.SKIPDB, 127_000, 157_000)],
                DecisionStatus.NO_EVIDENCE,
                "only SkipDB has the intro; an online answer needs a check against the file",
            ),
            # credit text reads the file. Only "high" (never set by the app, which decides at "medium") holds it back.
            (
                [intro(S.CREDITS_TEXT, 127_000, 157_000)],
                DecisionStatus.DECIDED,
                'only credit text found the intro; at "high" a second source must agree',
            ),
            # season audio decides an intro alone; the previous season's is a hint
            (
                [intro(S.SEASON_AUDIO, 127_000, 157_000)],
                DecisionStatus.DECIDED,
                'only season audio found the intro; at "high" a second source must agree',
            ),
            (
                [intro(S.SEASON_AUDIO_PREVIOUS, 127_000, 157_000)],
                DecisionStatus.NO_EVIDENCE,
                "only the previous season's audio found the intro; matching audio needs another source to agree",
            ),
            (
                [intro(S.SEASON_AUDIO, 127_000, 157_000), intro(S.SEASON_AUDIO_PREVIOUS, 126_500, 157_200)],
                DecisionStatus.DECIDED,
                'only season audio and the previous season\'s audio found the intro; at "high" a second source must '
                "agree",
            ),
            # chapters are rule 3, the same at both levels
            ([intro(S.CHAPTERS, 127_000, 157_000)], DecisionStatus.DECIDED, None),
            # IntroDB takes no duration and TheIntroDB answers its closest stored cut: agreement only
            (
                [intro(S.THEINTRODB, 127_000, 157_000)],
                DecisionStatus.NO_EVIDENCE,
                "only TheIntroDB has the intro; an online answer needs a check against the file",
            ),
            (
                [intro(S.INTRODB, 127_000, 157_000)],
                DecisionStatus.NO_EVIDENCE,
                "only IntroDB has the intro; an online answer needs a check against the file",
            ),
            (
                [intro(S.THEINTRODB, 127_000, 157_000), intro(S.INTRODB, 127_500, 157_200)],
                DecisionStatus.NO_EVIDENCE,
                "only TheIntroDB and IntroDB have the intro; an online answer needs a check against the file",
            ),
            # markers already on servers never decide alone
            (
                [intro(S.SERVER_MARKERS, 127_000, 157_000, "plex-1")],
                DecisionStatus.NO_EVIDENCE,
                "only a server's own marker has the intro; a server's marker needs another source to agree",
            ),
            (
                [intro(S.SERVER_MARKERS_IMPORTED, 127_000, 157_000, "jf-1")],
                DecisionStatus.NO_EVIDENCE,
                "only a server's imported marker has the intro; a server's marker needs another source to agree",
            ),
            (
                [intro(S.INTRODB, 127_000, 157_000), intro(S.SERVER_MARKERS_IMPORTED, 127_000, 157_000, "jf-1")],
                DecisionStatus.NO_EVIDENCE,
                "only IntroDB and a server's imported marker have the intro; an online answer needs a check against "
                "the file",
            ),
        ],
    )
    def test_single_source_matrix(self, cands, medium, reason):
        high = DecisionStatus.DECIDED if cands[0].source is S.CHAPTERS else DecisionStatus.NO_EVIDENCE
        for publish_when, expected in (("high", high), ("medium", medium)):
            for order in (cands, cands[::-1]):
                d = decide(order, ctx(publish_when), {})[T.INTRO]
                assert d.status is expected, publish_when
                shown = next(iter(d.markers), None) if expected is DecisionStatus.DECIDED else d.proposed
                assert (shown.start_ms, shown.end_ms, shown.decided_by) == (127_000, 157_000, (cands[0].source.value,))
                if expected is DecisionStatus.NO_EVIDENCE:
                    assert (next(iter(d.markers), None), d.reason) == (None, reason)

    def test_no_candidates(self):
        d = decide([], ctx(), {})[T.CREDITS]
        assert d.status is DecisionStatus.NO_EVIDENCE and next(iter(d.markers), None) is None and d.proposed is None

    def test_medium_single_candidate_failing_sanity_has_no_marker(self):
        d = decide([intro(S.SKIPDB, 10_000, 12_000)], ctx("medium"), {})[T.INTRO]  # 2s, too short
        assert d.status is DecisionStatus.NO_EVIDENCE and next(iter(d.markers), None) is None


class TestMediumContradiction:
    """At medium a source that read this file decides alone even where another source contradicts it; sources that don't read the file still decide nothing on their own."""

    @pytest.mark.parametrize("other", [S.THEINTRODB, S.SEASON_AUDIO, S.SERVER_MARKERS, S.SERVER_MARKERS_IMPORTED])
    def test_a_contradicting_source_doesnt_stop_credit_text_at_medium(self, other):
        # Credit text wins a credits disagreement and decides with its own edges; the other
        # answer starts before it, so rule 7 has no later server start to shorten the skip to.
        cands = [credits(S.CREDITS_TEXT, 1_250_000), credits(other, 1_200_000, origin="plex-1")]
        d = decide(cands, ctx("medium"), {})[T.CREDITS]
        assert d.status is DecisionStatus.DECIDED
        assert (next(iter(d.markers), None), d.proposed) == (Marker(T.CREDITS, 1_250_000, DUR, ("credits_text",)), None)
        crowd = other in (S.THEINTRODB, S.SERVER_MARKERS_IMPORTED)
        groups = sorted({"credits_text", "introdb/theintrodb" if crowd else other.value})
        assert d.reason == f"single source (credits_text); sources disagree: {', '.join(groups)}"

    @pytest.mark.parametrize("other", [S.THEINTRODB, S.SKIPDB, S.SERVER_MARKERS, S.SERVER_MARKERS_IMPORTED])
    def test_a_contradicting_source_stops_season_audio_at_medium(self, other):
        # An intro disagreement writes nothing (both sides were wrong 6/10); the best-ranked
        # answer is proposed. The other intro is 10 s longer, so it isn't read as another release's (rule 14).
        cands = [intro(S.SEASON_AUDIO, 10_000, 40_000), intro(other, 100_000, 140_000, "plex-1")]
        d = decide(cands, ctx("medium"), {})[T.INTRO]
        assert (d.status, next(iter(d.markers), None)) == (DecisionStatus.NO_EVIDENCE, None)
        first = min(cands, key=lambda c: ORDER.index(c.source.value))
        assert d.proposed == Marker(T.INTRO, first.start_ms, first.end_ms, (first.source.value,))
        crowd = other in (S.THEINTRODB, S.SERVER_MARKERS_IMPORTED)
        groups = sorted({"season_audio", "introdb/theintrodb" if crowd else other.value})
        assert d.reason == f"sources disagree: {', '.join(groups)}"

    @pytest.mark.parametrize("other", [S.THEINTRODB, S.SERVER_MARKERS])
    def test_a_contradicting_source_still_stops_a_source_that_doesnt_read_the_file_at_medium(self, other):
        cands = [intro(S.SKIPDB, 10_000, 40_000), intro(other, 100_000, 130_000, "plex-1")]
        d = decide(cands, ctx("medium"), {})[T.INTRO]
        assert (d.status, next(iter(d.markers), None)) == (DecisionStatus.NO_EVIDENCE, None)
        first = min(cands, key=lambda c: ORDER.index(c.source.value))
        assert d.proposed == Marker(T.INTRO, first.start_ms, first.end_ms, (first.source.value,))
        groups = sorted({"skipdb", "introdb/theintrodb" if other is S.THEINTRODB else other.value})
        assert d.reason == f"sources disagree: {', '.join(groups)}"

    def test_agreeing_server_marker_decides_with_any_source(self):
        # Two groups agree, so this is rule 4 at both levels, not the single-source rule.
        cands = [intro(S.THEINTRODB, 127_000, 157_000), intro(S.SERVER_MARKERS, 127_500, 157_200, "plex-1")]
        for publish_when in ("high", "medium"):
            d = decide(cands, ctx(publish_when), {})[T.INTRO]
            assert d.status is DecisionStatus.DECIDED
            assert next(iter(d.markers), None) == Marker(T.INTRO, 127_500, 157_000, ("theintrodb", "server_markers"))

    @pytest.mark.parametrize(
        ("low_end", "high_end", "expected", "reason"),
        [
            (98_000, 102_000, DecisionStatus.DECIDED, "single source (season_audio)"),
            # each other season audio end is within 5s of the first's, but 8s from the other one
            (96_000, 104_000, DecisionStatus.NO_EVIDENCE, "source disagrees with itself"),
        ],
    )
    def test_every_pair_of_a_single_sources_candidates_must_agree_at_medium(self, low_end, high_end, expected, reason):
        cands = [
            Candidate(T.INTRO, 60_000, 100_000, S.SEASON_AUDIO, confidence=1.0),
            Candidate(T.INTRO, 60_000, low_end, S.SEASON_AUDIO, confidence=0.5),
            Candidate(T.INTRO, 60_000, high_end, S.SEASON_AUDIO, confidence=0.5),
        ]
        d = decide(cands, ctx("medium"), {})[T.INTRO]
        own = Marker(T.INTRO, 60_000, 100_000, ("season_audio",))
        assert d.status is expected
        assert d.reason == reason
        if expected is DecisionStatus.DECIDED:
            assert (next(iter(d.markers), None), d.proposed) == (own, None)
        else:
            assert (next(iter(d.markers), None), d.proposed) == (None, own)

    @pytest.mark.parametrize("reverse", [False, True])
    @pytest.mark.parametrize(
        ("longer", "shorter"),
        [
            # SkipDB never decides alone (rule 6), so the sources that read the file stand in
            (intro(S.SEASON_AUDIO, 10_000, 100_000), intro(S.SEASON_AUDIO, 80_000, 100_000)),
            (credits(S.CREDITS_TEXT, 1_300_000), credits(S.CREDITS_TEXT, 1_300_000, 1_310_000)),
        ],
    )
    def test_same_source_pair_at_medium_publishes_the_safer_other_edge(self, longer, shorter, reverse):
        cands = [shorter, longer] if reverse else [longer, shorter]
        d = decide(cands, ctx("medium", types=(longer.type,)), {})[longer.type]
        name = longer.source.value
        assert d.status is DecisionStatus.DECIDED
        assert next(iter(d.markers), None) == Marker(shorter.type, shorter.start_ms, shorter.end_ms, (name,))
        assert d.proposed is None
        assert d.reason == f"single source ({name})"

    @pytest.mark.parametrize("reverse", [False, True])
    @pytest.mark.parametrize(
        ("longer", "shorter"),
        [
            (intro(S.SKIPDB, 10_000, 100_000), intro(S.SKIPDB, 80_000, 100_000)),
            (credits(S.SKIPDB, 1_300_000), credits(S.SKIPDB, 1_300_000, 1_310_000)),
        ],
    )
    def test_same_source_tie_on_the_checked_edge_proposes_the_shorter_skip(self, longer, shorter, reverse):
        # Nothing is decided, so the proposal is one candidate's own marker: the tie-break after confidence prefers the
        # shorter skip.
        cands = [shorter, longer] if reverse else [longer, shorter]
        d = decide(cands, ctx(types=(longer.type,)), {})[longer.type]
        assert d.status is DecisionStatus.NO_EVIDENCE
        assert next(iter(d.markers), None) is None
        assert d.proposed == Marker(shorter.type, shorter.start_ms, shorter.end_ms, ("skipdb",))
        # SkipDB never decides alone (rule 6), whatever the type
        why = f"only SkipDB has the {longer.type.value}; an online answer needs a check against the file"
        assert d.reason == why

    @pytest.mark.parametrize(
        ("cands", "marker"),
        [
            # the other answer says the intro starts 70s later: that later start wins
            (
                [
                    Candidate(T.INTRO, 10_000, 100_000, S.SEASON_AUDIO),
                    Candidate(T.INTRO, 80_000, 100_000, S.SEASON_AUDIO, 0.5),
                ],
                Marker(T.INTRO, 80_000, 100_000, ("season_audio",)),
            ),
            (
                [
                    Candidate(T.CREDITS, 1_300_000, None, S.CREDITS_TEXT),
                    Candidate(T.CREDITS, 1_302_000, 1_310_000, S.CREDITS_TEXT, 0.5),
                ],
                Marker(T.CREDITS, 1_300_000, 1_310_000, ("credits_text",)),
            ),
        ],
    )
    def test_medium_other_edge_is_the_safer_value_across_the_sources_candidates(self, cands, marker):
        for order in (cands, cands[::-1]):
            d = decide(order, ctx("medium", types=(marker.type,)), {})[marker.type]
            assert d.status is DecisionStatus.DECIDED
            assert (next(iter(d.markers), None), d.proposed) == (marker, None)
            assert d.reason == f"single source ({marker.decided_by[0]})"

    def test_medium_composed_intro_marker_failing_sanity_decides_nothing(self):
        # the other answer's later start (98s) with the first's end (100s) leaves a 2s segment; season audio's own
        # edges don't settle an intro disagreement
        cands = [
            Candidate(T.INTRO, 60_000, 100_000, S.SEASON_AUDIO),
            Candidate(T.INTRO, 98_000, 101_000, S.SEASON_AUDIO, 0.5),
        ]
        d = decide(cands, ctx("medium"), {})[T.INTRO]
        assert (d.status, next(iter(d.markers), None)) == (DecisionStatus.NO_EVIDENCE, None)
        assert d.proposed == Marker(T.INTRO, 60_000, 100_000, ("season_audio",))
        assert d.reason == "sources disagree on the other edge"

    def test_medium_composed_credits_marker_failing_sanity_publishes_credit_texts_own_edges(self):
        # two readings of the frames: the first's start (1290 s) with the second's earlier end (1292 s) leaves a 2 s
        # segment; credit text decides with its own edges
        cands = [
            Candidate(T.CREDITS, 1_290_000, None, S.CREDITS_TEXT),
            Candidate(T.CREDITS, 1_289_000, 1_292_000, S.CREDITS_TEXT, 0.5),
        ]
        d = decide(cands, ctx("medium"), {})[T.CREDITS]
        assert d.status is DecisionStatus.DECIDED
        assert (next(iter(d.markers), None), d.proposed) == (Marker(T.CREDITS, 1_290_000, DUR, ("credits_text",)), None)
        assert d.reason == "single source (credits_text); sources disagree on the other edge"

    def test_single_source_disagreeing_with_its_own_duplicate_does_not_decide_at_medium(self):
        cands = [intro(S.SEASON_AUDIO, 10_000, 40_000), intro(S.SEASON_AUDIO, 100_000, 130_000)]
        d = decide(cands, ctx("medium"), {})[T.INTRO]
        assert (d.status, next(iter(d.markers), None)) == (DecisionStatus.NO_EVIDENCE, None)
        assert d.proposed == Marker(T.INTRO, 10_000, 40_000, ("season_audio",))  # the shorter skip ranks first
        assert d.reason == "source disagrees with itself"

    def test_high_is_unaffected_by_the_contradiction_rule(self):
        cands = [intro(S.THEINTRODB, 10_000, 40_000), intro(S.SKIPDB, 100_000, 130_000)]
        d = decide(cands, ctx("high"), {})[T.INTRO]
        assert (d.status, next(iter(d.markers), None)) == (DecisionStatus.NO_EVIDENCE, None)
        assert d.proposed == Marker(T.INTRO, 10_000, 40_000, ("theintrodb",))
        assert d.reason == "sources disagree: introdb/theintrodb, skipdb"


class TestMediumSkipDbWithAnotherSource:
    """Rule 6: SkipDB alone never decides (on a scale run every lone SkipDB credits answer started early, Battlestar
    Galactica S04E05 by 6.7 min; lone intros missed their edges, ``TestALoneSkipDbAnswerNeverDecides``),
    but it still decides with an agreeing independent source."""

    def test_skipdb_credits_still_decide_with_an_agreeing_independent_source_at_medium(self):
        cands = [credits(S.SKIPDB, 1_239_000), credits(S.CREDITS_TEXT, 1_243_000, 1_300_000)]
        for order in (cands, cands[::-1]):
            d = decide(order, ctx("medium"), {})[T.CREDITS]
            assert d.status is DecisionStatus.DECIDED
            assert next(iter(d.markers), None) == Marker(T.CREDITS, 1_243_000, 1_300_000, ("skipdb", "credits_text"))


def _permutations(cands):
    return [list(p) for p in itertools.permutations(cands)]


class TestServerMarkersShortenTheDecidedEdge:
    """Rule 7: once credits or a preview are decided, the servers' own markers pull the start later, toward a shorter
    skip. Intros and recaps never move (frame check on a scale run: every intro end was already right)."""

    PLEX_CREDITS = credits(S.SERVER_MARKERS, 1_255_500, None, "plex-1")  # 16.5 s after 1_239_000

    @pytest.mark.parametrize(
        ("decided", "server", "marker", "reason"),
        [
            # Avatar (2009): the "End Credits" chapter starts on the last story shot; Plex's own credits start 16.5 s
            # later, on the roll
            (
                [credits(S.CHAPTERS, 5_500_000)],
                credits(S.SERVER_MARKERS, 5_516_500, None, "plex-1"),
                Marker(T.CREDITS, 5_516_500, MOVIE_DUR, ("chapters", "server_markers")),
                "chapters; start shortened to the server's own marker (plex-1)",
            ),
            (
                [credits(S.CHAPTERS, 1_239_000)],
                PLEX_CREDITS,
                Marker(T.CREDITS, 1_255_500, DUR, ("chapters", "server_markers")),
                "chapters; start shortened to the server's own marker (plex-1)",
            ),
            (
                [credits(S.THEINTRODB, 1_239_000), credits(S.SKIPDB, 1_241_000)],
                PLEX_CREDITS,
                Marker(T.CREDITS, 1_255_500, DUR, ("theintrodb", "skipdb", "server_markers")),
                "sources agree: theintrodb, skipdb; start shortened to the server's own marker (plex-1)",
            ),
            # a Jellyfin server's own preview segment starts 15 s after a "Preview" chapter
            (
                [Candidate(T.PREVIEW, 1_280_000, None, S.CHAPTERS)],
                Candidate(T.PREVIEW, 1_295_000, None, S.SERVER_MARKERS, origin="jf-1"),
                Marker(T.PREVIEW, 1_295_000, DUR, ("chapters", "server_markers")),
                "chapters; start shortened to the server's own marker (jf-1)",
            ),
        ],
        ids=["movie-chapter-credits", "chapter-credits", "agreed-credits", "chapter-preview"],
    )
    def test_the_start_moves_to_the_servers_own_marker(self, decided, server, marker, reason):
        movie = decided[0].start_ms >= 5_000_000
        x = ctx(is_movie=movie, duration=MOVIE_DUR if movie else DUR, types=(marker.type,))
        for order in _permutations([*decided, server]):
            d = decide(order, x, {})[marker.type]
            assert d.status is DecisionStatus.DECIDED
            assert (next(iter(d.markers), None), d.proposed, d.reason) == (marker, None, reason)
        assert shortened_by(d.reason) == (server.origin,)
        # Without the server's marker the same sources decide the longer skip.
        d = decide(decided, x, {})[marker.type]
        assert d.status is DecisionStatus.DECIDED
        assert d.markers[0].start_ms < marker.start_ms
        assert "server_markers" not in d.markers[0].decided_by

    @pytest.mark.parametrize(
        ("decided", "servers", "marker", "reason"),
        [
            # Plex's intro ends 7 s before the chapter's (it stops partway through the opening)
            (
                [intro(S.CHAPTERS, 126_771, 157_000)],
                [intro(S.SERVER_MARKERS, 127_000, 150_000, "plex-1")],
                Marker(T.INTRO, 126_771, 157_000, ("chapters",)),
                "chapters",
            ),
            (
                [intro(S.THEINTRODB, 126_000, 157_000), intro(S.SKIPDB, 126_500, 158_000)],
                [
                    intro(S.SERVER_MARKERS, 127_000, 150_000, "plex-1"),
                    intro(S.SERVER_MARKERS, 127_000, 146_000, "jf-1"),
                ],
                Marker(T.INTRO, 126_500, 157_000, ("theintrodb", "skipdb")),
                "sources agree: theintrodb, skipdb",
            ),
            (
                [Candidate(T.RECAP, 20_000, 60_000, S.CHAPTERS)],
                [Candidate(T.RECAP, 20_000, 45_000, S.SERVER_MARKERS, origin="jf-1")],
                Marker(T.RECAP, 20_000, 60_000, ("chapters",)),
                "chapters",
            ),
        ],
        ids=["chapter-intro", "agreed-intro-two-servers", "chapter-recap"],
    )
    def test_an_intro_or_recap_is_never_shortened_by_an_earlier_server_end(self, decided, servers, marker, reason):
        x = ctx(types=(marker.type,))
        for order in _permutations([*decided, *servers]):
            d = decide(order, x, {})[marker.type]
            assert d.status is DecisionStatus.DECIDED
            assert (next(iter(d.markers), None), d.proposed, d.reason) == (marker, None, reason)

    @pytest.mark.parametrize(
        ("server_start", "end", "shortened"),
        [
            (1_244_000, None, False),  # exactly 5 s after the start: online times that close are nearly always right
            (1_244_001, None, True),
            (
                1_249_000,
                None,
                True,
            ),  # Guardians of the Galaxy S01E07, 1923 S01E05: the online start cuts the last scene
            (1_230_000, None, False),  # an earlier start would lengthen the skip
            (1_249_000, 1_254_000, False),  # exactly 5 s before the end: the skip would all but vanish
            (1_249_000, 1_254_001, True),
        ],
    )
    @pytest.mark.parametrize("online", [S.THEINTRODB, S.INTRODB, S.SKIPDB])
    def test_credits_only_online_databases_timed_move_from_5_s(self, online, server_start, end, shortened):
        cands = [credits(online, 1_239_000, end), credits(S.SERVER_MARKERS, server_start, None, "plex-1")]
        d = decide(cands, ctx(), {})[T.CREDITS]
        assert d.status is DecisionStatus.DECIDED
        assert d.markers[0].start_ms == (server_start if shortened else 1_239_000)
        assert ("shortened" in d.reason) is shortened

    @pytest.mark.parametrize(
        ("plex", "jellyfin", "start"),
        [
            (1_246_000, 1_269_000, 1_246_000),  # Plex nearly agrees: Jellyfin's far later start doesn't outrank it
            (1_246_000, 1_248_000, 1_248_000),  # both nearly agree: the later one
        ],
    )
    def test_a_server_that_nearly_agrees_outranks_a_far_later_one(self, plex, jellyfin, start):
        cands = [
            credits(S.SKIPDB, 1_239_000),
            credits(S.SERVER_MARKERS, plex, None, "plex-1"),
            credits(S.SERVER_MARKERS, jellyfin, None, "jf-1"),
        ]
        assert decide(cands, ctx(), {})[T.CREDITS].markers[0].start_ms == start

    def test_a_movies_online_credits_still_move_from_10_s(self):
        # Batman Returns, Flight: the online start is at the cut to black, the server's a few seconds into the roll.
        start = MOVIE_DUR - 400_000
        cands = [credits(S.SKIPDB, start), credits(S.SERVER_MARKERS, start + 9_000, None, "plex-1")]
        assert decide(cands, ctx(is_movie=True, duration=MOVIE_DUR), {})[T.CREDITS].markers[0].start_ms == start

    @pytest.mark.parametrize("read", [S.CHAPTERS, S.CREDITS_TEXT])
    def test_credits_read_from_the_file_still_move_from_10_s(self, read):
        # The server's own detection is often a few seconds late, and a read of this file isn't early.
        cands = [
            credits(read, 1_239_000),
            credits(S.THEINTRODB, 1_239_000),
            credits(S.SERVER_MARKERS, 1_248_000, None, "plex-1"),
        ]
        d = decide(cands, ctx(), {})[T.CREDITS]
        assert d.markers[0].start_ms == 1_239_000

    @pytest.mark.parametrize(
        ("server_start", "shortened"),
        [
            (1_249_000, False),  # exactly the 10 s tolerance after the start
            (1_249_001, True),
            (1_290_000, False),  # exactly 10 s before the end: the skip would all but vanish
            (1_289_999, True),
            (1_230_000, False),  # an earlier start would lengthen the skip
            (1_200_000, False),
            (1_310_000, False),  # starts after the decided credits end
        ],
    )
    def test_credits_bounds(self, server_start, shortened):
        chapter = credits(S.CHAPTERS, 1_239_000, 1_300_000)
        server = credits(S.SERVER_MARKERS, server_start, None, "plex-1")
        d = decide([chapter, server], ctx(), {})[T.CREDITS]
        assert d.status is DecisionStatus.DECIDED
        if shortened:
            assert next(iter(d.markers), None) == Marker(
                T.CREDITS, server_start, 1_300_000, ("chapters", "server_markers")
            )
            assert d.reason == "chapters; start shortened to the server's own marker (plex-1)"
        else:
            assert (next(iter(d.markers), None), d.reason) == (
                Marker(T.CREDITS, 1_239_000, 1_300_000, ("chapters",)),
                "chapters",
            )

    @pytest.mark.parametrize(
        ("servers", "marker", "reason"),
        [
            # the latest start wins, whichever server it came from
            (
                [
                    credits(S.SERVER_MARKERS, 1_255_000, None, "plex-1"),
                    credits(S.SERVER_MARKERS, 1_262_000, None, "jf-1"),
                ],
                Marker(T.CREDITS, 1_262_000, DUR, ("chapters", "server_markers")),
                "chapters; start shortened to the server's own marker (jf-1)",
            ),
            (
                [
                    credits(S.SERVER_MARKERS, 1_262_000, None, "plex-1"),
                    credits(S.SERVER_MARKERS, 1_262_000, None, "jf-1"),
                ],
                Marker(T.CREDITS, 1_262_000, DUR, ("chapters", "server_markers")),
                "chapters; start shortened to the server's own marker (jf-1, plex-1)",
            ),
            # servers that split their credits: each offers its first piece inside the skip, the latest offer wins
            # (the latest piece overall, 1290 s, would skip Jellyfin's gap)
            (
                [
                    credits(S.SERVER_MARKERS, 1_255_000, 1_275_000, "plex-1"),
                    credits(S.SERVER_MARKERS, 1_280_000, None, "plex-1"),
                    credits(S.SERVER_MARKERS, 1_262_000, 1_285_000, "jf-1"),
                    credits(S.SERVER_MARKERS, 1_290_000, None, "jf-1"),
                ],
                Marker(T.CREDITS, 1_262_000, DUR, ("chapters", "server_markers")),
                "chapters; start shortened to the server's own marker (jf-1)",
            ),
            # a server whose own credits agree with the decided start blocks it, whatever another server says
            (
                [
                    credits(S.SERVER_MARKERS, 1_242_000, None, "plex-1"),
                    credits(S.SERVER_MARKERS, 1_262_000, None, "jf-1"),
                ],
                Marker(T.CREDITS, 1_239_000, DUR, ("chapters",)),
                "chapters",
            ),
            # an open-ended own marker (Emby's CreditsStart, Plex's final credits) that started 19 s before the decided
            # start covers it: that server says the credits are running, so another server's later start is ignored
            (
                [
                    credits(S.SERVER_MARKERS, 1_220_000, None, "emby-1"),
                    credits(S.SERVER_MARKERS, 1_262_000, None, "plex-1"),
                ],
                Marker(T.CREDITS, 1_239_000, DUR, ("chapters",)),
                "chapters",
            ),
            # an importer plugin's copy is crowd data, not checked against this cut: it never shortens
            (
                [credits(S.SERVER_MARKERS_IMPORTED, 1_265_000, None, "jf-1")],
                Marker(T.CREDITS, 1_239_000, DUR, ("chapters",)),
                "chapters",
            ),
            (
                [
                    credits(S.SERVER_MARKERS, 1_252_000, None, "plex-1"),
                    credits(S.SERVER_MARKERS_IMPORTED, 1_265_000, None, "jf-1"),
                ],
                Marker(T.CREDITS, 1_252_000, DUR, ("chapters", "server_markers")),
                "chapters; start shortened to the server's own marker (plex-1)",
            ),
        ],
        ids=[
            "latest-start",
            "tied-start",
            "split-credits-latest-first-piece",
            "one-server-agrees",
            "open-ended-own-marker-covers",
            "imported-credits-never",
            "imported-beside-own",
        ],
    )
    def test_several_servers_give_the_shortest_skip_whatever_the_order(self, servers, marker, reason):
        for order in _permutations([credits(S.CHAPTERS, 1_239_000), *servers]):
            d = decide(order, ctx(), {})[marker.type]
            assert d.status is DecisionStatus.DECIDED
            assert (next(iter(d.markers), None), d.proposed, d.reason) == (marker, None, reason)

    # Avengers Infinity War's shape in a 100-minute movie: Plex splits its credits around a gap (a non-final piece,
    # then the final 12 s), and the chapter's credits run to the end of the file.
    AVENGERS_PLEX = (
        credits(S.SERVER_MARKERS, 5_293_500, 5_897_500, "plex-1"),
        credits(S.SERVER_MARKERS, 5_987_500, None, "plex-1"),
    )

    @pytest.mark.parametrize(
        ("chapter_start", "plex", "start", "reason"),
        [
            # Plex's first piece starts 4.5 s after the chapter: Plex agrees the credits have begun
            (5_289_000, AVENGERS_PLEX, 5_289_000, "chapters"),
            # the chapter starts 33.5 s before Plex's first piece: that piece, not the final 12 s, is the new start
            (
                5_260_000,
                AVENGERS_PLEX,
                5_293_500,
                "chapters; start shortened to the server's own marker (plex-1)",
            ),
            # a piece that covers the chapter's start blocks it
            (
                5_289_000,
                (credits(S.SERVER_MARKERS, 5_250_000, 5_897_500, "plex-1"), AVENGERS_PLEX[1]),
                5_289_000,
                "chapters",
            ),
        ],
        ids=["first-piece-agrees", "first-piece-later", "piece-covers-start"],
    )
    def test_a_server_that_splits_its_credits_never_pulls_the_start_to_its_last_piece(
        self, chapter_start, plex, start, reason
    ):
        x = ctx(is_movie=True, duration=MOVIE_DUR)
        for order in _permutations([credits(S.CHAPTERS, chapter_start), *plex]):
            d = decide(order, x, {})[T.CREDITS]
            assert d.status is DecisionStatus.DECIDED
            by = ("chapters",) if start == chapter_start else ("chapters", "server_markers")
            assert (next(iter(d.markers), None), d.reason) == (Marker(T.CREDITS, start, MOVIE_DUR, by), reason)

    # Review repro: a "Preview" chapter overlapping decided credits by more than 10 s is held back by rule 10.
    PREVIEW_CHAPTER = Candidate(T.PREVIEW, 7_111_998, 7_500_000, S.CHAPTERS)
    CREDITS_CHAPTER = credits(S.CHAPTERS, 7_177_449, 7_238_398)

    @pytest.mark.parametrize(
        ("preview", "server", "credits_marker"),
        [
            # the Jellyfin preview segment would pull the preview start past the credits end
            (
                PREVIEW_CHAPTER,
                Candidate(T.PREVIEW, 7_387_142, None, S.SERVER_MARKERS, origin="jf-1"),
                Marker(T.CREDITS, 7_177_449, 7_238_398, ("chapters",)),
            ),
            # Plex's own credits would pull the credits start to 5 s before a shorter preview ends
            (
                Candidate(T.PREVIEW, 7_111_998, 7_200_000, S.CHAPTERS),
                credits(S.SERVER_MARKERS, 7_195_000, None, "plex-1"),
                Marker(T.CREDITS, 7_195_000, 7_238_398, ("chapters", "server_markers")),
            ),
        ],
        ids=["preview-clamp", "credits-clamp"],
    )
    def test_shortening_never_publishes_a_preview_the_overlap_check_held_back(self, preview, server, credits_marker):
        x = ctx(is_movie=True, duration=7_500_000, types=(T.CREDITS, T.PREVIEW))
        for order in _permutations([preview, self.CREDITS_CHAPTER, server]):
            got = decide(order, x, {})
            assert got[T.PREVIEW].status is DecisionStatus.NO_EVIDENCE
            assert next(iter(got[T.PREVIEW].markers), None) is None
            assert got[T.PREVIEW].proposed == Marker(T.PREVIEW, preview.start_ms, preview.end_ms, ("chapters",))
            assert got[T.PREVIEW].reason == "preview overlaps credits"
            assert (got[T.CREDITS].status, next(iter(got[T.CREDITS].markers), None)) == (
                DecisionStatus.DECIDED,
                credits_marker,
            )

    def test_contradiction_guard_judges_the_edge_the_sources_decided(self):
        # TheIntroDB and SkipDB agree on 1239 s; Plex's 1257 s shortens it. Judged after shortening, the two
        # sources would be an agreeing pair outside the tolerance of their own result.
        cands = [
            credits(S.THEINTRODB, 1_239_000),
            credits(S.SKIPDB, 1_245_000),
            credits(S.SERVER_MARKERS, 1_257_000, None, "plex-1"),
        ]
        for order in _permutations(cands):
            d = decide(order, ctx(), {})[T.CREDITS]
            assert d.status is DecisionStatus.DECIDED
            assert next(iter(d.markers), None) == Marker(
                T.CREDITS, 1_257_000, DUR, ("theintrodb", "skipdb", "server_markers")
            )

    def test_a_shortened_marker_failing_sanity_keeps_the_unshortened_one(self, monkeypatch):
        # A defensive branch: with the real minimum a shortened credits marker always passes sanity (it keeps > 10 s,
        # sanity asks >= 3 s), so the minimum is raised to reach it.
        monkeypatch.setattr("media_preview_generator.markers.decide.MIN_SEGMENT_MS", 12_000)
        chapter = credits(S.CHAPTERS, 1_250_000, 1_300_000)
        server = credits(S.SERVER_MARKERS, 1_289_000, None, "plex-1")  # 31 s to the end of the file: sane itself
        d = decide([chapter, server], ctx(), {})[T.CREDITS]
        assert d.status is DecisionStatus.DECIDED
        assert (next(iter(d.markers), None), d.proposed) == (
            Marker(T.CREDITS, 1_250_000, 1_300_000, ("chapters",)),
            None,
        )
        assert d.reason == "chapters"

    def test_a_locked_marker_is_never_shortened(self):
        lock = Marker(T.CREDITS, 1_239_000, DUR, ("user",), locked=True)
        d = decide([self.PLEX_CREDITS, credits(S.CHAPTERS, 1_239_000)], ctx(), {T.CREDITS: (lock,)})[T.CREDITS]
        assert (d.status, d.markers, d.reason) == (DecisionStatus.DECIDED, (lock,), "locked by user")

    def test_a_server_marker_of_another_type_changes_nothing(self):
        cands = [credits(S.CHAPTERS, 1_239_000), Candidate(T.PREVIEW, 1_255_500, 1_300_000, S.SERVER_MARKERS)]
        d = decide(cands, ctx(types=(T.CREDITS, T.PREVIEW)), {})[T.CREDITS]
        assert (next(iter(d.markers), None), d.reason) == (Marker(T.CREDITS, 1_239_000, DUR, ("chapters",)), "chapters")


@pytest.mark.parametrize(
    ("reason", "expected"),
    [
        ("chapters; start shortened to the server's own marker (plex-1)", ("plex-1",)),
        ("sources agree: theintrodb, skipdb; start shortened to the server's own marker (a, b)", ("a", "b")),
        ("chapters; start shortened to the server's own marker", ()),
        ("chapters", None),
        ("", None),
    ],
)
def test_shortened_by_reads_back_the_reason_decide_writes(reason, expected):
    assert shortened_by(reason) == expected


class TestSanity:
    def test_season_audio_listens_up_to_where_an_intro_may_start(self):
        assert fingerprint.WINDOW_FRACTION * 100 == decide_module.LATEST_INTRO_START_PERCENT

    def test_the_stored_reasons_built_from_the_limits_keep_their_wording(self):
        assert decide_module.LATE_NEEDS_PROOF_REASON == "an intro after 35% of the file needs a second proof"
        assert UNCONFIRMED_OPENING_REASON == (
            "only season audio found an intro, 10 to 20 s at the very start of the file, which can be a logo; the show's"
            " name on screen, IntroDB, TheIntroDB or the show's other episodes need to confirm it"
        )
        logo = sanity_problem(
            intro(S.INTRODB, 0, 7_000), DecisionContext(DUR, False, "medium", frozenset({T.INTRO}), ())
        )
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
            assert (d.markers[0].start_ms, d.markers[0].end_ms) == (1_295_000, 1_310_000)
            assert d.markers[0].decided_by == ("theintrodb", "skipdb")
        else:
            assert next(iter(d.markers), None) is None
            assert d.proposed is not None
            assert (d.proposed.start_ms, d.proposed.end_ms) == (1_295_000, 1_310_000)

    def test_plex_south_park_late_intro_confirms_nothing(self):
        # Prod example: Plex intro 76.5-112.7 s vs chapters 11-37 s. Chapter decides; Plex disagrees.
        cands = [intro(S.CHAPTERS, 11_000, 37_000), intro(S.SERVER_MARKERS, 76_508, 112_748, "plex-1")]
        d = decide(cands, ctx(), {})[T.INTRO]
        assert (d.markers[0].start_ms, d.markers[0].end_ms) == (11_000, 37_000)

    def test_clamped_end_is_used_in_marker(self):
        d = decide([credits(S.CHAPTERS, 1_300_000, 1_321_500)], ctx(), {})[T.CREDITS]
        assert d.markers[0].end_ms == DUR


class TestOnlineLogoAtTheFileStart:
    """The Fixers (Netflix): IntroDB gives 0-7 s, the "N" logo, for all 10 episodes, and season audio finds the theme
    (E01 263.0-284.8 s, E07 205.0-227.2 s). Prod left every episode in Needs review ("sources disagree"), proposing
    the logo. An IntroDB or TheIntroDB intro starting in the first 2 s and shorter than 20 s is now dropped as a logo,
    the rule season audio applies to itself (``audio.season.FILE_START_S``), so season audio decides alone."""

    @pytest.mark.parametrize(
        ("duration", "audio"),
        [(2_694_464, (263_036, 284_831)), (2_668_736, (204_955, 227_246))],
        ids=["E01", "E07"],
    )
    @pytest.mark.parametrize("online", [S.INTRODB, S.THEINTRODB])
    def test_season_audio_decides_over_an_online_logo(self, duration, audio, online):
        cands = [intro(online, 0, 7_000), Candidate(T.INTRO, *audio, S.SEASON_AUDIO, 1.0, "9/9")]
        d = decide(cands, ctx(publish_when="medium", duration=duration), {})[T.INTRO]
        assert (d.status, d.reason) == (DecisionStatus.DECIDED, "single source (season_audio)")
        assert next(iter(d.markers), None) == Marker(T.INTRO, *audio, ("season_audio",))

    @pytest.mark.parametrize("copied_from", ["introdb", "skipdb"])
    def test_an_importer_plugins_copy_of_the_logo_doesnt_hold_season_audio_back(self, copied_from):
        # A Jellyfin or Emby server whose importer plugin copied IntroDB's 0-7 s: without the rule the copy, a server's
        # marker, is a logo too. A SkipDB copy at 0-7 s is timed on this file: it still disagrees, and an intro
        # disagreement writes nothing.
        copy = Candidate(T.INTRO, 0, 7_000, S.SERVER_MARKERS_IMPORTED, origin="jf-1", copied_from=copied_from)
        cands = [intro(S.INTRODB, 0, 7_000), copy, Candidate(T.INTRO, 263_036, 284_831, S.SEASON_AUDIO, 1.0, "9/9")]
        d = decide(cands, ctx(publish_when="medium", duration=2_694_464), {})[T.INTRO]
        if copied_from == "introdb":
            assert (d.status, d.reason) == (DecisionStatus.DECIDED, "single source (season_audio)")
            assert (next(iter(d.markers), None), d.proposed) == (
                Marker(T.INTRO, 263_036, 284_831, ("season_audio",)),
                None,
            )
        else:
            assert (d.status, next(iter(d.markers), None)) == (DecisionStatus.NO_EVIDENCE, None)
            assert d.proposed == Marker(T.INTRO, 263_036, 284_831, ("season_audio",))  # season audio ranks first
            assert d.reason == "sources disagree: season_audio, skipdb"

    def test_an_online_logo_alone_is_no_evidence_not_a_proposal(self):
        d = decide([intro(S.INTRODB, 0, 7_000)], ctx(publish_when="medium", duration=2_694_464), {})[T.INTRO]
        assert (d.status, next(iter(d.markers), None), d.proposed) == (DecisionStatus.NO_EVIDENCE, None, None)

    def test_a_20_s_online_intro_at_the_start_still_counts(self):
        # Kept, it disagrees with season audio, which the reason says; an intro disagreement writes nothing.
        cands = [intro(S.INTRODB, 0, 20_000), Candidate(T.INTRO, 263_036, 284_831, S.SEASON_AUDIO, 1.0, "9/9")]
        d = decide(cands, ctx(publish_when="medium", duration=2_694_464), {})[T.INTRO]
        assert (d.status, next(iter(d.markers), None)) == (DecisionStatus.NO_EVIDENCE, None)
        assert d.proposed == Marker(T.INTRO, 0, 20_000, ("introdb",))
        assert d.reason == "sources disagree: introdb/theintrodb, season_audio"

    def test_a_marker_composed_from_a_kept_online_intro_is_not_judged_as_a_logo(self):
        # IntroDB's 20 s (kept), ranked first, gives the end; Plex's later start makes the marker 18.5 s long.
        order = ("introdb", *(o for o in ORDER if o != "introdb"))
        cands = [intro(S.INTRODB, 0, 20_000), intro(S.SERVER_MARKERS, 1_500, 20_000, "plex")]
        d = decide(cands, ctx(publish_when="medium", order=order), {})[T.INTRO]
        assert (d.status, d.reason) == (DecisionStatus.DECIDED, "sources agree: introdb, server_markers")
        assert next(iter(d.markers), None) == Marker(T.INTRO, 1_500, 20_000, ("introdb", "server_markers"))

    def test_the_limits_are_season_audios_own(self):
        assert decide_module.MIN_SHORT_OPENING_MS == round(season.MIN_SHORT_OPENING_S * 1000)
        assert decide_module.ONLINE_LOGO_BEFORE_MS == round(season.FILE_START_S * 1000)
        assert decide_module.MIN_ONLINE_INTRO_AT_START_MS == round(season.MIN_FILE_START_LENGTH_S * 1000)


class TestShortOpeningAtTheFileStart:
    """An intro of 10-20 s from the file's first 2 s is a logo as often as a title sequence, so it needs IntroDB or
    TheIntroDB to agree with a source of another kind, or to list one ending there for two other episodes."""

    @staticmethod
    def _decide(*cands, season_ends=()):
        x = replace(ctx(publish_when="medium"), season_opening_ends_ms=season_ends)
        return decide(list(cands), x, {})[T.INTRO]

    @pytest.mark.parametrize("second", [S.SEASON_AUDIO, S.SKIPDB])
    @pytest.mark.parametrize("online", [S.INTRODB, S.THEINTRODB])
    @pytest.mark.parametrize("starts", [(0, 0), (0, 1_900)])
    def test_an_online_answer_and_another_source_decide_it(self, online, second, starts):
        d = self._decide(intro(online, starts[0], 16_000), intro(second, starts[1], 17_000))
        assert d.status is DecisionStatus.DECIDED
        assert set(d.markers[0].decided_by) >= {online.value} and d.markers[0].end_ms in (16_000, 17_000)
        assert d.reason.startswith("sources agree: ")

    @pytest.mark.parametrize(
        ("online_end", "second", "second_end"),
        [
            (20_000, S.SEASON_AUDIO, 18_900),  # Bob's Burgers: people time it at 20 s, the sound ends a second sooner
            (23_900, S.SEASON_AUDIO, 19_000),
            (20_000, S.SKIPDB, 18_900),
            (19_000, S.SKIPDB, 21_000),
        ],
    )
    def test_the_two_may_lie_on_either_side_of_20s(self, online_end, second, second_end):
        d = self._decide(intro(S.INTRODB, 0, online_end), intro(second, 0, second_end))
        assert d.status is DecisionStatus.DECIDED
        assert d.markers[0].start_ms == 0 and d.markers[0].end_ms in (online_end, second_end)

    @pytest.mark.parametrize(
        "cands",
        [
            (intro(S.SEASON_AUDIO, 0, 16_000),),
            (intro(S.SEASON_AUDIO, 0, 18_900), intro(S.INTRODB, 0, 29_000)),  # runs on for over 10 s
            (intro(S.SEASON_AUDIO, 0, 18_900), intro(S.INTRODB, 2_000, 20_000)),  # not from the start
            (intro(S.INTRODB, 0, 16_000),),
            (intro(S.SKIPDB, 0, 16_000),),
            (intro(S.INTRODB, 0, 16_000), intro(S.THEINTRODB, 0, 16_000)),  # one source, not two
            (intro(S.SEASON_AUDIO, 0, 16_000), intro(S.SKIPDB, 0, 16_000)),
            (intro(S.SEASON_AUDIO, 0, 16_000), intro(S.SERVER_MARKERS, 0, 18_000, "plex")),
            (intro(S.SEASON_AUDIO, 0, 18_000), intro(S.INTRODB, 0, 12_000)),  # ends 6 s sooner
            (intro(S.SEASON_AUDIO, 0, 12_000), intro(S.SKIPDB, 0, 18_000)),
            (intro(S.SEASON_AUDIO, 0, 9_900), intro(S.INTRODB, 0, 9_900)),  # under 10 s
        ],
        ids=[
            "audio",
            "runs-on-too-long",
            "online-later-start",
            "introdb",
            "skipdb",
            "both-online",
            "audio-skipdb",
            "audio-server",
            "ends-sooner",
            "skipdb-runs-on",
            "under-10s",
        ],
    )
    def test_nothing_else_decides_it(self, cands):
        d = self._decide(*cands)
        assert (d.status, d.markers) == (DecisionStatus.NO_EVIDENCE, ())

    @pytest.mark.parametrize(
        ("season_ends", "decided"),
        [
            (((16_900,), (15_100,)), True),
            (((16_000,),), False),
            (((16_000,), (17_100,)), False),
            (((18_000, 16_200), (15_500, 11_000)), True),
            (((16_000, 16_200),), False),
            ((), False),
        ],
        ids=["two-within-1s", "one", "second-too-far", "one-end-of-each", "one-episode-twice", "none"],
    )
    def test_two_listed_openings_of_the_season_vouch_for_season_audio(self, season_ends, decided):
        d = self._decide(intro(S.SEASON_AUDIO, 0, 16_000), season_ends=season_ends)
        assert [(m.start_ms, m.end_ms, m.decided_by) for m in d.markers] == (
            [(0, 16_000, ("season_audio",))] if decided else []
        )

    def test_the_season_never_vouches_for_an_online_answer(self):
        d = self._decide(intro(S.INTRODB, 0, 16_000), season_ends=((16_000,),) * 3)
        assert d.status is DecisionStatus.NO_EVIDENCE

    @pytest.mark.parametrize(
        "disagreeing",
        [intro(S.SERVER_MARKERS, 60_000, 90_000, "plex"), intro(S.INTRODB, 0, 12_000), intro(S.SKIPDB, 0, 12_000)],
        ids=["a-servers-later-intro", "introdb-ends-sooner", "skipdb-ends-sooner"],
    )
    def test_a_source_that_disagrees_outweighs_the_season(self, disagreeing):
        d = self._decide(intro(S.SEASON_AUDIO, 0, 19_000), disagreeing, season_ends=((19_000,),) * 2)
        assert (d.status, d.markers) == (DecisionStatus.NO_EVIDENCE, ())

    @pytest.mark.parametrize("online", [S.INTRODB, S.THEINTRODB])
    def test_a_listing_that_runs_on_past_the_opening_doesnt_outweigh_the_season(self, online):
        """Futurama S06E05: TheIntroDB gives 30.2 s here and 17 s, the title sequence, on 14 other episodes."""
        d = self._decide(intro(S.SEASON_AUDIO, 0, 16_500), intro(online, 0, 30_200), season_ends=((17_200,),) * 2)
        assert d.markers == (Marker(T.INTRO, 0, 16_500, ("season_audio",)),)
        assert d.reason.startswith(SEASON_CONFIRMED_REASON)

    @pytest.mark.parametrize(
        ("cands", "season_ends"),
        [
            ((intro(S.SEASON_AUDIO, 0, 16_500), intro(S.THEINTRODB, 0, 30_200)), ((17_200,),)),
            ((intro(S.SEASON_AUDIO, 0, 16_500), intro(S.THEINTRODB, 13_000, 97_000)), ((17_200,),) * 2),
            ((intro(S.SEASON_AUDIO, 0, 16_500), intro(S.SKIPDB, 0, 30_200)), ((17_200,),) * 2),
            ((intro(S.SEASON_AUDIO, 0, 22_400), intro(S.INTRODB, 15_000, 29_000)), ((22_400,),) * 2),
            (
                (intro(S.SEASON_AUDIO, 0, 16_500), intro(S.THEINTRODB, 0, 30_200), intro(S.SKIPDB, 0, 11_000)),
                ((17_200,),) * 2,
            ),
        ],
        ids=["one-other-episode", "listed-later-in-the-file", "skipdb-runs-on", "20s-or-longer", "another-ends-sooner"],
    )
    def test_any_other_disagreement_still_outweighs_the_season(self, cands, season_ends):
        d = self._decide(*cands, season_ends=season_ends)
        assert (d.status, d.markers) == (DecisionStatus.NO_EVIDENCE, ())

    @pytest.mark.parametrize("online", [S.INTRODB, S.THEINTRODB])
    @pytest.mark.parametrize(("listed_end", "decided"), [(19_101, True), (24_100, True), (24_101, False)])
    def test_a_listing_that_runs_on_up_to_10s_confirms_season_audios_part(self, online, listed_end, decided):
        d = self._decide(intro(S.SEASON_AUDIO, 0, 14_100), intro(online, 0, listed_end))
        assert d.markers == ((Marker(T.INTRO, 0, 14_100, ("season_audio",)),) if decided else ())
        assert d.reason.startswith(LISTED_PAST_REASON) is decided

    def test_the_listing_confirms_beside_a_skipdb_answer_that_ends_too_soon(self):
        """Black Mirror S02E03: the title fades at 14 s, and the listings run on over the episode's own card."""
        d = self._decide(
            intro(S.THEINTRODB, 0, 22_500),
            intro(S.INTRODB, 0, 20_000),
            intro(S.SEASON_AUDIO, 0, 14_100),
            intro(S.SKIPDB, 0, 10_000),
        )
        assert d.markers == (Marker(T.INTRO, 0, 14_100, ("skipdb", "season_audio")),)

    @pytest.mark.parametrize(
        "other",
        [intro(S.SERVER_MARKERS, 60_000, 90_000, "plex"), intro(S.SKIPDB, 0, 30_000), intro(S.THEINTRODB, 0, 12_000)],
        ids=["a-servers-later-intro", "skipdb-runs-on", "theintrodb-ends-sooner"],
    )
    def test_a_source_that_disagrees_outweighs_a_listing_that_runs_on(self, other):
        audio, listing = intro(S.SEASON_AUDIO, 0, 18_000), intro(S.INTRODB, 0, 24_500)
        assert self._decide(audio, listing).markers != ()
        assert self._decide(audio, listing, other).markers == ()

    @pytest.mark.parametrize(
        ("skipdb_end", "end"),
        [(8_000, 10_900), (10_899, 10_900), (12_500, 12_500), (5_900, 10_900)],
        ids=["under-10s", "a-little-sooner", "later", "5s-sooner"],
    )
    def test_skipdb_never_ends_an_opening_that_is_still_heard(self, skipdb_end, end):
        """The Bear S03E09 came out as 0-8 s: under the 10 s an opening needs."""
        d = self._decide(
            intro(S.THEINTRODB, 0, 10_400), intro(S.SEASON_AUDIO, 0, 10_900), intro(S.SKIPDB, 0, skipdb_end)
        )
        assert [(m.start_ms, m.end_ms) for m in d.markers] == [(0, end)]

    @pytest.mark.parametrize("later", [True, False])
    def test_one_two_others_play_after_a_scene_is_no_logo(self, later):
        x = replace(ctx(publish_when="medium"), opening_plays_later=later)
        d = decide([intro(S.SEASON_AUDIO, 0, 14_000)], x, {})[T.INTRO]
        assert [(m.start_ms, m.end_ms) for m in d.markers] == ([(0, 14_000)] if later else [])
        assert d.reason.startswith(PLAYS_LATER_REASON if later else UNCONFIRMED_OPENING_REASON)

    @pytest.mark.parametrize(("shows_name", "decided"), [(True, True), (False, False), (None, False)])
    def test_one_with_the_shows_name_on_screen_is_no_logo(self, shows_name, decided):
        d = self._decide(replace(intro(S.SEASON_AUDIO, 0, 14_000), shows_name=shows_name))
        assert [(m.start_ms, m.end_ms) for m in d.markers] == ([(0, 14_000)] if decided else [])
        assert d.reason.startswith(NAME_SHOWN_REASON if decided else UNCONFIRMED_OPENING_REASON)

    @pytest.mark.parametrize(
        ("skipdb", "both"), [((0, 30_000), (0, 14_000)), ((4_001, 30_000), None), ((60_000, 90_000), None)]
    )
    def test_a_source_that_disagrees_outweighs_the_name_on_screen_unless_they_share_10_s(self, skipdb, both):
        named = replace(intro(S.SEASON_AUDIO, 0, 14_000), shows_name=True)
        assert [(m.start_ms, m.end_ms) for m in self._decide(named, intro(S.SKIPDB, *skipdb)).markers] == (
            [both] if both else []
        )

    @pytest.mark.parametrize("source", [S.INTRODB, S.THEINTRODB, S.SKIPDB])
    @pytest.mark.parametrize(
        ("listed", "same"),
        [
            ((9_000, 17_000), True),
            ((2_000, 9_000), True),
            ((2_000, 8_999), False),
            ((9_000, 24_000), True),
            ((9_000, 24_001), False),
            ((14_000, 24_000), False),
        ],
        ids=["runs-on", "5s-sooner", "ends-well-before", "10s-past", "holds-a-scene", "after-it"],
    )
    def test_a_listing_from_the_title_card_on_is_the_same_opening(self, source, listed, same):
        """A Real Bug's Life: the channel's logo, then the card with the show's name, where people start the intro.
        SkipDB times this very file, so its answer stays one that disagrees."""
        named = replace(intro(S.SEASON_AUDIO, 0, 14_000), shows_name=True)
        d = self._decide(named, intro(source, *listed))
        whole = same and source is not S.SKIPDB
        assert ([(m.start_ms, m.end_ms) for m in d.markers] == [(0, 14_000)]) is whole

    def test_a_listing_from_inside_an_opening_nothing_confirms_doesnt_confirm_it(self):
        audio = replace(intro(S.SEASON_AUDIO, 0, 14_000), shows_name=False)
        assert self._decide(audio, intro(S.INTRODB, 9_000, 17_000)).markers == ()

    @pytest.mark.parametrize(
        ("listed_ms", "end"),
        [(16_000, 15_500), (24_000, 15_500), (26_000, None)],
        ids=["agrees", "runs-on", "runs-on-too-long"],
    )
    def test_a_listing_the_season_opens_on_counts_as_far_as_the_sound_goes(self, listed_ms, end):
        """Season audio found nothing itself; two other episodes open on 15.5 s of the listed opening."""
        x = replace(ctx(publish_when="medium"), heard_opening=intro(S.SEASON_AUDIO, 0, 15_500))
        d = decide([intro(S.INTRODB, 0, listed_ms)], x, {})[T.INTRO]
        assert [(m.start_ms, m.end_ms) for m in d.markers] == ([(0, end)] if end else [])
        assert d.reason.startswith(HEARD_OPENING_REASON) is (end is not None)

    def test_no_reason_that_is_read_back_starts_with_another(self):
        """What the season told is found again by how the stored reason starts."""
        read_back = (*SEASON_CONFIRMED_REASONS, PLAYS_LATER_REASON, HEARD_OPENING_REASON, COPIED_OPENING_REASON)
        assert not [(a, b) for a in read_back for b in read_back if a is not b and a.startswith(b)]

    def test_a_copied_opening_no_other_episode_sounds_like_confirms_nothing(self):
        x = replace(ctx(publish_when="medium"), copied_opening_unheard=True)
        d = decide([intro(S.INTRODB, 0, 18_000), intro(S.SKIPDB, 0, 18_000)], x, {})[T.INTRO]
        assert (d.status, d.markers, d.reason) == (DecisionStatus.NO_EVIDENCE, (), COPIED_OPENING_REASON)

    @pytest.mark.parametrize(
        ("cands", "copied"),
        [
            ((intro(S.INTRODB, 0, 18_000), intro(S.SKIPDB, 0, 18_000)), (0, 18_000)),
            ((intro(S.THEINTRODB, 500, 18_000), intro(S.SKIPDB, 500, 18_000)), (500, 18_000)),
            ((intro(S.INTRODB, 0, 18_000), intro(S.SKIPDB, 0, 18_001)), None),
            ((intro(S.INTRODB, 0, 18_000), intro(S.SKIPDB, 1, 18_000)), None),
            ((intro(S.INTRODB, 0, 18_000), intro(S.THEINTRODB, 0, 18_000)), None),
            ((intro(S.INTRODB, 0, 9_000), intro(S.SKIPDB, 0, 9_000)), None),
            ((intro(S.INTRODB, 0, 20_000), intro(S.SKIPDB, 0, 20_000)), None),
            ((intro(S.INTRODB, 60_000, 78_000), intro(S.SKIPDB, 60_000, 78_000)), None),
            ((intro(S.INTRODB, 0, 18_000), intro(S.SKIPDB, 0, 18_000), intro(S.SEASON_AUDIO, 0, 17_000)), None),
        ],
        ids=[
            "introdb",
            "theintrodb",
            "end-1ms-off",
            "start-1ms-off",
            "no-skipdb",
            "under-10s",
            "20s",
            "later",
            "heard",
        ],
    )
    def test_the_same_times_in_two_databases_are_a_copy(self, cands, copied):
        assert copied_opening(cands, 1_320_000) == copied
        assert copied_opening(cands[::-1], 1_320_000) == copied

    @pytest.mark.parametrize("audio", [S.SEASON_AUDIO, S.SEASON_AUDIO_PREVIOUS])
    def test_a_logo_under_10s_never_sets_the_end_of_a_confirmed_opening(self, audio):
        d = self._decide(intro(S.INTRODB, 0, 14_900), intro(S.SKIPDB, 0, 11_000), intro(audio, 0, 9_000))
        assert d.status is DecisionStatus.DECIDED
        assert d.markers[0].decided_by == ("introdb", "skipdb")

    def test_an_online_time_from_a_release_at_the_other_speed_agrees_with_the_opening(self):
        """Peep Show: a 25 fps file whose online time, 22.25 s, was taken on a film-rate release (21.3 s here)."""
        x = replace(ctx(publish_when="medium"), frame_rate=25.0, season_opening_ends_ms=((17_400,), (17_700,)))
        d = decide([intro(S.THEINTRODB, 0, 22_250), intro(S.SEASON_AUDIO, 0, 17_214)], x, {})[T.INTRO]
        assert d.markers == (Marker(T.INTRO, 0, 17_214, ("theintrodb", "season_audio")),)

    @pytest.mark.parametrize("second", [S.SKIPDB, S.INTRODB, S.SERVER_MARKERS])
    def test_the_previous_seasons_audio_confirms_nothing(self, second):
        d = self._decide(
            intro(S.SEASON_AUDIO_PREVIOUS, 0, 16_000), intro(second, 0, 16_000), season_ends=((16_000,),) * 2
        )
        assert (d.status, d.markers) == (DecisionStatus.NO_EVIDENCE, ())

    @pytest.mark.parametrize("audio", [S.SEASON_AUDIO, S.SEASON_AUDIO_PREVIOUS])
    @pytest.mark.parametrize(
        "others",
        [
            (intro(S.CHAPTERS, 60_000, 90_000),),
            (intro(S.CHAPTERS, 60_000, 150_000), intro(S.INTRODB, 60_000, 120_000)),  # waits for season audio
            (intro(S.INTRODB, 60_000, 90_000), intro(S.SKIPDB, 60_000, 91_000)),
            (Candidate(T.RECAP, 0, 60_000, S.CHAPTERS),),
            (),
        ],
        ids=["chapter", "chapter-introdb-ends-inside", "online-pair", "recap-over-it", "nothing"],
    )
    @pytest.mark.parametrize("season_ends", [(), ((16_000,),) * 2], ids=["unconfirmed", "season-confirms"])
    def test_a_short_opening_never_changes_what_the_other_answers_decide(self, audio, others, season_ends):
        """It counts as season audio having found nothing: the pipeline then leaves the source out of the order."""
        types = (T.INTRO, T.RECAP)
        x = replace(ctx(publish_when="medium", types=types), season_opening_ends_ms=season_ends)
        found_nothing = replace(x, source_order=tuple(s for s in x.source_order if s != "season_audio"))
        got = decide([intro(audio, 0, 16_000), *others], x, {})
        without = decide(list(others), found_nothing, {})
        if not others and audio is S.SEASON_AUDIO and season_ends:
            assert got[T.INTRO].markers == (Marker(T.INTRO, 0, 16_000, ("season_audio",)),)
            return
        assert {t: (d.status, d.markers) for t, d in got.items()} == {
            t: (d.status, d.markers) for t, d in without.items()
        }

    def test_a_recap_over_a_confirmed_opening_stays(self):
        x = ctx(publish_when="medium", types=(T.INTRO, T.RECAP))
        recap = Candidate(T.RECAP, 0, 60_000, S.CHAPTERS)
        out = decide([recap, intro(S.INTRODB, 0, 16_000), intro(S.SKIPDB, 0, 16_000)], x, {})
        assert out[T.RECAP].markers == (Marker(T.RECAP, 0, 60_000, ("chapters",)),)
        assert out[T.INTRO].markers == ()

    @pytest.mark.parametrize("audio", [S.SEASON_AUDIO, S.SEASON_AUDIO_PREVIOUS])
    def test_an_unconfirmed_one_says_what_it_needs(self, audio):
        assert self._decide(intro(audio, 0, 16_000)).reason == UNCONFIRMED_OPENING_REASON
        assert self._decide(intro(audio, 0, 9_000)).reason == "no evidence"  # nothing can confirm one that short


class TestRecapAndPreview:
    """Recap/Preview drive the exact same rules as Intro/Credits, end-to-end through decide()."""

    def test_recap_chapters_pick_first(self):
        cands = [Candidate(T.RECAP, 5_000, 30_000, S.CHAPTERS), Candidate(T.RECAP, 60_000, 90_000, S.CHAPTERS)]
        d = decide(cands, ctx(types=(T.RECAP,)), {})[T.RECAP]
        assert d.status is DecisionStatus.DECIDED
        assert (d.markers[0].start_ms, d.markers[0].end_ms, d.markers[0].decided_by) == (5_000, 30_000, ("chapters",))

    def test_preview_chapters_pick_last(self):
        cands = [
            Candidate(T.PREVIEW, 1_200_000, 1_250_000, S.CHAPTERS),
            Candidate(T.PREVIEW, 1_290_000, None, S.CHAPTERS),
        ]
        d = decide(cands, ctx(types=(T.PREVIEW,)), {})[T.PREVIEW]
        assert d.status is DecisionStatus.DECIDED
        assert (d.markers[0].start_ms, d.markers[0].end_ms, d.markers[0].decided_by) == (1_290_000, DUR, ("chapters",))

    @pytest.mark.parametrize(
        ("end_b", "expected"), [(45_000, DecisionStatus.DECIDED), (45_001, DecisionStatus.NO_EVIDENCE)]
    )
    def test_recap_end_tolerance_is_5s(self, end_b, expected):
        cands = [Candidate(T.RECAP, 10_000, 40_000, S.THEINTRODB), Candidate(T.RECAP, 11_000, end_b, S.SKIPDB)]
        d = decide(cands, ctx(types=(T.RECAP,)), {})[T.RECAP]
        assert d.status is expected
        if expected is DecisionStatus.DECIDED:
            assert (d.markers[0].start_ms, d.markers[0].end_ms) == (11_000, 40_000)
        else:
            assert next(iter(d.markers), None) is None
            assert d.proposed is not None
            assert (d.proposed.start_ms, d.proposed.end_ms) == (10_000, 40_000)


class TestCrossTypeOverlap:
    def test_intro_and_recap_overlap_demotes_both(self):
        cands = [intro(S.CHAPTERS, 0, 40_000), Candidate(T.RECAP, 30_000, 70_000, S.CHAPTERS)]
        out = decide(cands, ctx(types=(T.INTRO, T.RECAP)), {})
        assert out[T.INTRO].status is DecisionStatus.NO_EVIDENCE
        assert "intro and recap overlap" in out[T.INTRO].reason
        assert out[T.INTRO].proposed == Marker(T.INTRO, 0, 40_000, ("chapters",))
        assert out[T.RECAP].status is DecisionStatus.NO_EVIDENCE
        assert "intro and recap overlap" in out[T.RECAP].reason
        assert out[T.RECAP].proposed == Marker(T.RECAP, 30_000, 70_000, ("chapters",))

    @pytest.mark.parametrize(
        ("recap_start", "expected"), [(35_000, DecisionStatus.DECIDED), (34_999, DecisionStatus.NO_EVIDENCE)]
    )
    def test_intro_and_recap_overlap_boundary_is_5s(self, recap_start, expected):
        cands = [intro(S.CHAPTERS, 0, 40_000), Candidate(T.RECAP, recap_start, 70_000, S.CHAPTERS)]
        out = decide(cands, ctx(types=(T.INTRO, T.RECAP)), {})
        intro_marker = Marker(T.INTRO, 0, 40_000, ("chapters",))
        recap_marker = Marker(T.RECAP, recap_start, 70_000, ("chapters",))
        assert out[T.INTRO].status is expected
        assert out[T.RECAP].status is expected
        if expected is DecisionStatus.DECIDED:
            assert (next(iter(out[T.INTRO].markers), None), next(iter(out[T.RECAP].markers), None)) == (
                intro_marker,
                recap_marker,
            )
        else:
            assert (out[T.INTRO].proposed, out[T.RECAP].proposed) == (intro_marker, recap_marker)
            assert out[T.INTRO].reason == out[T.RECAP].reason == "intro and recap overlap"

    @pytest.mark.parametrize(
        ("recap_sources", "lock", "intro_status", "recap_status"),
        [
            ((S.CHAPTERS,), False, DecisionStatus.DECIDED, DecisionStatus.NO_EVIDENCE),
            ((S.CHAPTERS, S.SKIPDB, S.THEINTRODB), False, DecisionStatus.DECIDED, DecisionStatus.NO_EVIDENCE),
            ((S.SKIPDB, S.THEINTRODB), False, DecisionStatus.NO_EVIDENCE, DecisionStatus.NO_EVIDENCE),
            ((S.CHAPTERS,), True, DecisionStatus.NO_EVIDENCE, DecisionStatus.DECIDED),
        ],
        ids=["chapter", "chapter-and-online", "online-only", "locked"],
    )
    def test_an_intro_that_overrules_its_chapter_beats_the_same_chapters_recap(
        self, recap_sources, lock, intro_status, recap_status
    ):
        # Severance S02E10: the chapters' "Recap" covers the titles and their "Intro" comes after them.
        cands = [
            intro(S.CHAPTERS, 122_363, 202_238),
            intro(S.INTRODB, 10_500, 90_438),
            intro(S.SEASON_AUDIO, 10_526, 89_165, "8/9"),
        ]
        cands += [Candidate(T.RECAP, 12_889, 111_363, source) for source in recap_sources]
        locks = {T.RECAP: (Marker(T.RECAP, 12_889, 111_363, ("chapters",)),)} if lock else {}
        out = decide(cands, ctx(types=(T.INTRO, T.RECAP)), locks)
        assert (out[T.INTRO].status, out[T.RECAP].status) == (intro_status, recap_status)
        if intro_status is DecisionStatus.DECIDED:
            assert out[T.INTRO].markers == (Marker(T.INTRO, 10_526, 89_165, ("introdb", "season_audio")),)
            assert out[T.RECAP].reason == "intro and recap overlap"

    def test_preview_overlapping_credits_demotes_preview_only(self):
        cands = [credits(S.CHAPTERS, 1_200_000, None), Candidate(T.PREVIEW, 1_190_000, 1_215_000, S.CHAPTERS)]
        out = decide(cands, ctx(types=(T.PREVIEW, T.CREDITS)), {})
        assert out[T.CREDITS].status is DecisionStatus.DECIDED
        assert out[T.PREVIEW].status is DecisionStatus.NO_EVIDENCE
        assert "preview overlaps credits" in out[T.PREVIEW].reason
        assert out[T.PREVIEW].proposed == Marker(T.PREVIEW, 1_190_000, 1_215_000, ("chapters",))

    def test_locked_marker_is_never_demoted_by_overlap(self):
        locked = {T.INTRO: (Marker(T.INTRO, 0, 40_000, ("user",), locked=True),)}
        cands = [Candidate(T.RECAP, 30_000, 70_000, S.CHAPTERS)]
        out = decide(cands, ctx(types=(T.INTRO, T.RECAP)), locked)
        assert out[T.INTRO].status is DecisionStatus.DECIDED and out[T.INTRO].markers[0].locked is True
        assert out[T.RECAP].status is DecisionStatus.NO_EVIDENCE  # the unlocked side is still demoted
        assert out[T.RECAP].proposed == Marker(T.RECAP, 30_000, 70_000, ("chapters",))

    def test_lock_forces_locked_true_even_if_the_caller_forgot(self):
        # A caller-supplied lock must never be demoted by the overlap checks just because they
        # forgot to also set Marker.locked=True on the value itself.
        locked = {T.INTRO: (Marker(T.INTRO, 0, 40_000, ("user",)),)}  # locked=False, the dataclass default
        cands = [Candidate(T.RECAP, 30_000, 70_000, S.CHAPTERS)]
        out = decide(cands, ctx(types=(T.INTRO, T.RECAP)), locked)
        assert out[T.INTRO].status is DecisionStatus.DECIDED and out[T.INTRO].markers[0].locked is True
        assert out[T.RECAP].status is DecisionStatus.NO_EVIDENCE  # the unlocked side is still demoted

    def test_locked_recap_overlapping_a_decided_intro_is_never_demoted(self):
        locked = {T.RECAP: (Marker(T.RECAP, 30_000, 70_000, ("user",), locked=True),)}
        cands = [intro(S.CHAPTERS, 0, 40_000)]
        out = decide(cands, ctx(types=(T.INTRO, T.RECAP)), locked)
        assert out[T.RECAP].status is DecisionStatus.DECIDED and out[T.RECAP].markers[0].locked is True
        assert out[T.INTRO].status is DecisionStatus.NO_EVIDENCE
        assert out[T.INTRO].proposed == Marker(T.INTRO, 0, 40_000, ("chapters",))

    def test_locked_preview_overlapping_credits_is_never_demoted(self):
        locked = {T.PREVIEW: (Marker(T.PREVIEW, 1_190_000, 1_215_000, ("user",), locked=True),)}
        cands = [credits(S.CHAPTERS, 1_200_000, None)]
        out = decide(cands, ctx(types=(T.PREVIEW, T.CREDITS)), locked)
        assert out[T.PREVIEW].status is DecisionStatus.DECIDED and out[T.PREVIEW].markers[0].locked is True
        assert out[T.CREDITS].status is DecisionStatus.DECIDED  # credits always keep anyway

    @pytest.mark.parametrize(
        ("preview_end", "expected"), [(1_210_000, DecisionStatus.DECIDED), (1_210_001, DecisionStatus.NO_EVIDENCE)]
    )
    def test_preview_credits_overlap_boundary_is_10s(self, preview_end, expected):
        cands = [credits(S.CHAPTERS, 1_200_000, None), Candidate(T.PREVIEW, 1_190_000, preview_end, S.CHAPTERS)]
        out = decide(cands, ctx(types=(T.PREVIEW, T.CREDITS)), {})
        assert out[T.PREVIEW].status is expected
        assert out[T.CREDITS].status is DecisionStatus.DECIDED
        if expected is DecisionStatus.NO_EVIDENCE:
            assert out[T.PREVIEW].proposed == Marker(T.PREVIEW, 1_190_000, preview_end, ("chapters",))


class TestAgreementSearch:
    """Every maximal agreeing set is found, whatever the candidates' values or input order."""

    def test_pair_behind_a_same_source_neighbour_still_conflicts(self):
        # IntroDB 113 agrees with SkipDB 117 even though its IntroDB neighbour at 111
        # doesn't; that pair (IntroDB wins, 113) conflicts with SkipDB + TheIntroDB (119).
        # Both winners are the IntroDB/TheIntroDB group, which the reason names once. (SkipDB takes the file's
        # duration but doesn't read it, so the online answers keep their precedence here.)
        cands = [
            intro(S.INTRODB, 60_000, 111_000),
            intro(S.INTRODB, 60_000, 113_000),
            intro(S.SKIPDB, 60_000, 117_000),
            intro(S.THEINTRODB, 60_000, 119_000),
        ]
        # The conflict is settled by what the agreeing answers have in common (IntroDB's 111 agrees with no other source).
        d = decide(cands, ctx(), {})[T.INTRO]
        assert d.markers == (Marker(T.INTRO, 60_000, 113_000, ("theintrodb", "introdb", "skipdb")),)
        assert d.reason == f"{SHARED_PART_REASON}: TheIntroDB and IntroDB and SkipDB"
        # With a server's own marker elsewhere nothing is written, and the reason names the conflict.
        d = decide([*cands, intro(S.SERVER_MARKERS, 200_000, 230_000, "plex-1")], ctx(), {})[T.INTRO]
        assert (d.status, d.markers) == (DecisionStatus.NO_EVIDENCE, ())
        assert d.proposed == Marker(T.INTRO, 60_000, 119_000, ("theintrodb", "skipdb"))
        assert d.reason == "agreeing sources conflict: IntroDB/TheIntroDB"

    def test_chapter_contradiction_behind_a_neighbour_is_found(self):
        # server (106) + SkipDB (110) agree and their cluster's winner, SkipDB, is 10s from the
        # chapter -- even though IntroDB (103) sits between the chapter and the server marker.
        cands = [
            intro(S.CHAPTERS, 60_000, 100_000),
            intro(S.SERVER_MARKERS, 60_000, 106_000, "plex-1"),
            intro(S.SKIPDB, 60_000, 110_000),
            intro(S.SKIPDB, 60_000, 114_000),
            intro(S.INTRODB, 60_000, 103_000),
        ]
        d = decide(cands, ctx(), {})[T.INTRO]
        assert d.status is DecisionStatus.NO_EVIDENCE
        assert next(iter(d.markers), None) is None
        assert d.proposed == Marker(T.INTRO, 60_000, 100_000, ("chapters",))
        assert d.reason == "chapters contradicted by agreeing sources: skipdb, server_markers"

    def test_conflict_is_found_under_a_custom_source_order(self):
        # IntroDB and SkipDB agree on 10-40 s; TheIntroDB and a server's marker on 120-150 s. Nothing read the file, so
        # the clusters conflict: the one TheIntroDB, ranked first here, won is proposed.
        order = ("chapters", "theintrodb", "skipdb", "introdb", "season_audio", "credits_text", "server_markers")
        cands = [
            intro(S.INTRODB, 10_000, 40_000),
            intro(S.SKIPDB, 10_000, 41_000),
            intro(S.THEINTRODB, 120_000, 150_000),
            intro(S.SERVER_MARKERS, 121_000, 151_000, "plex-1"),
        ]
        d = decide(cands, ctx(order=order), {})[T.INTRO]
        assert (d.status, next(iter(d.markers), None)) == (DecisionStatus.NO_EVIDENCE, None)
        assert d.proposed == Marker(T.INTRO, 121_000, 150_000, ("theintrodb", "server_markers"))
        assert d.reason == "agreeing sources conflict: IntroDB/TheIntroDB vs SkipDB"

    def test_permutation_invariance_of_overlapping_windows(self):
        # Two overlapping windows (sharing the server marker and one credits_text candidate) that
        # agree with each other -- must merge into the same single decision regardless of the
        # order the 4 candidates are given in (24 = 4! permutations).
        base = [
            intro(S.CREDITS_TEXT, 60_000, 105_000),
            intro(S.CREDITS_TEXT, 60_000, 109_000),
            intro(S.SERVER_MARKERS, 60_000, 107_000, "plex-1"),
            intro(S.CREDITS_TEXT, 60_000, 111_000),
        ]
        results = set()
        for perm in itertools.permutations(base):
            d = decide(list(perm), ctx(), {})[T.INTRO]
            results.add((d.status, next(iter(d.markers), None), d.proposed, d.reason))
        assert len(results) == 1
        ((status, marker, proposed, _reason),) = results
        assert status is DecisionStatus.DECIDED
        assert proposed is None
        assert (marker.start_ms, marker.end_ms) == (60_000, 105_000)
        assert marker.decided_by == ("credits_text", "server_markers")


# Independent reference for TestMatchesReference, written from the decision rules rather than from
# decide.py: its own sanity bounds, brute-force (every subset) search for maximal agreeing sets,
# and no decide.py helpers.
_REF_START_TYPES = (T.INTRO, T.RECAP)
_REF_SOURCES = list(S)
# Rule 7: markers already on servers (an importer plugin's copy included) confirm and may shorten, never decide alone;
# they only move the checked edge of an already decided marker toward a shorter skip.
_REF_SERVER = (S.SERVER_MARKERS, S.SERVER_MARKERS_IMPORTED)
# Rule 6: at "Medium" these only agree -- they don't read this file (SkipDB's duration match proves the cut, not the
# edges), or (the previous season's audio) are a hint. This season's audio decides
# an intro alone.
_REF_AGREEMENT_ONLY = (*_REF_SERVER, S.INTRODB, S.THEINTRODB, S.SKIPDB, S.SEASON_AUDIO_PREVIOUS)
_REF_TEXT_WAITS = "chapters contradicted by SkipDB; waiting for credit text to check them"
_REF_TEXT_WINS = "credit text and agreeing sources contradict the chapters"
_REF_AUDIO_WINS = "season audio and agreeing sources contradict the chapters"
_REF_AUDIO_WAITS = "chapters contradicted by an online answer; waiting for season audio to check them"
_REF_TEXT_MOVES = "chapters, the start moved to the credit roll the frames show"
_REF_LONG_INTRO_CHAPTER = "Intro chapter is much longer than the rest of the season's"
_REF_AUDIO = (S.SEASON_AUDIO, S.SEASON_AUDIO_PREVIOUS)
# The file reads that win a disagreement with online or server answers: credit text decides
# where the others can't settle credits, and an agreeing pair of others doesn't overrule it; season audio alone doesn't,
# only with an independent answer beside it. Chapters are a release's labels, not a read.
_REF_WINS_A_DISAGREEMENT = (S.CREDITS_TEXT,)
_REF_AUDIO_WITH_SERVER = (
    "Season audio and a server's own marker agree, but both come from matching audio; needs another source"
)
# A type only one source (or copies of one) answered, with nothing against it, says which and why.
_REF_LABEL = {
    S.CHAPTERS: "chapters",
    S.THEINTRODB: "TheIntroDB",
    S.INTRODB: "IntroDB",
    S.SKIPDB: "SkipDB",
    S.SEASON_AUDIO: "season audio",
    S.SEASON_AUDIO_PREVIOUS: "the previous season's audio",
    S.CREDITS_TEXT: "credit text",
    S.SERVER_MARKERS: "a server's own marker",
    S.SERVER_MARKERS_IMPORTED: "a server's imported marker",
}
_REF_ONLINE_WHY = "; an online answer needs a check against the file"
_REF_AUDIO_WHY = "; matching audio needs another source to agree"
_REF_SERVER_WHY = "; a server's marker needs another source to agree"
_REF_HIGH_WHY = '; at "high" a second source must agree'


def _ref_group_label(group):
    return "IntroDB/TheIntroDB" if group == "introdb/theintrodb" else _REF_LABEL[S(group)]


def _ref_lone_reason(mtype, sources, best, *, high_held_it):
    """The reason for a lone answer: every source in it by name, then why it waits (the best-ranked one's kind)."""
    ordered = sorted(set(sources), key=list(S).index)
    names = " and ".join(_REF_LABEL[s] for s in ordered)
    if high_held_it:
        return f"only {names} found the {mtype.value}{_REF_HIGH_WHY}"
    if set(ordered) <= {S.CHAPTERS, *_REF_AUDIO, S.CREDITS_TEXT}:
        verb = "found"
    else:
        verb = "has" if len(ordered) == 1 else "have"
    if best in (S.INTRODB, S.THEINTRODB, S.SKIPDB):
        why = _REF_ONLINE_WHY
    elif best in _REF_AUDIO:
        why = _REF_AUDIO_WHY
    elif best in _REF_SERVER:
        why = _REF_SERVER_WHY
    else:
        why = "; it needs another source to agree"
    return f"only {names} {verb} the {mtype.value}{why}"


def _ref_group(c):
    # Rule 8: an importer plugin's copy on a server is the database it imports: SkipDB's is SkipDB again; any other
    # (IntroDB/TheIntroDB, AniSkip, whose copies aren't measured, or one that can't be told) is the crowd source.
    if c.source is S.SERVER_MARKERS_IMPORTED and c.copied_from == "skipdb":
        return "skipdb"
    # IntroDB, TheIntroDB and the other importer copies are one crowd source.
    if c.source in (S.INTRODB, S.THEINTRODB, S.SERVER_MARKERS_IMPORTED):
        return "introdb/theintrodb"
    # The previous season's audio is the same method on the same show as this season's.
    return "season_audio" if c.source is S.SEASON_AUDIO_PREVIOUS else c.source.value


def _ref_end(c, duration):
    return duration if c.end_ms is None else min(c.end_ms, duration)


def _ref_value(c, duration):
    return _ref_end(c, duration) if c.type in _REF_START_TYPES else c.start_ms


def _ref_marker_value(m):
    return m.end_ms if m.type in _REF_START_TYPES else m.start_ms


def _ref_tolerance(mtype):
    return 5_000 if mtype in _REF_START_TYPES else 10_000


def _ref_agree(a, b, duration):
    return abs(_ref_value(a, duration) - _ref_value(b, duration)) <= _ref_tolerance(a.type)


def _ref_timed_on_any_release(c):
    if c.source is S.SERVER_MARKERS_IMPORTED:
        return c.copied_from == "introdb"
    return c.source in (S.INTRODB, S.THEINTRODB)


def _ref_is_sane(c, x):
    if c.type is T.INTRO and (_ref_timed_on_any_release(c) or c.source is S.SEASON_AUDIO) and c.start_ms < 2_000:
        if _ref_end(c, x.duration_ms) - c.start_ms < 20_000:
            return False
    return _ref_times_sane(c, x)


def _ref_times_sane(c, x):
    d, start = x.duration_ms, c.start_ms
    if d <= 0 or start < 0 or start >= d:
        return False
    # Credits or a preview timed on another release may end up to 5 s past this file; anything else 2 s.
    past = 5_000 if c.type not in _REF_START_TYPES and _ref_timed_on_any_release(c) else 2_000
    if c.end_ms is not None and (c.end_ms < start or c.end_ms > d + past):
        return False
    end = _ref_end(c, d)
    if end - start < 3_000:
        return False
    if c.type in _REF_START_TYPES:
        return end < d - 2_000 and start * 100 <= 35 * d and end - start <= 300_000
    if start * 100 < 75 * d:
        return False
    return not (c.type is T.CREDITS and x.is_movie and d - start > 900_000)


def _ref_source_rank(source, x):
    position = x.source_order.index(source.value) if source.value in x.source_order else len(x.source_order)
    return position, _REF_SOURCES.index(source)


def _ref_rank(c, x):
    """Best first: source rank, higher confidence (non-finite = 0.0), then the shorter skip (checked edge first)."""
    confidence = c.confidence if math.isfinite(c.confidence) else 0.0
    length_order = (_ref_end(c, x.duration_ms), -c.start_ms)
    if c.type not in _REF_START_TYPES:
        length_order = (-c.start_ms, _ref_end(c, x.duration_ms))
    return (*_ref_source_rank(c.source, x), -confidence, *length_order, -1 if c.end_ms is None else c.end_ms)


def _ref_shorter(mtype, checked, candidates, x, sources):
    """A marker keeping `checked` and taking the latest start / earliest end among `candidates`.

    Returns the marker (credited to `sources` plus the candidates holding that edge) and the edge value.
    """
    d = x.duration_ms
    if mtype in _REF_START_TYPES:
        other = max(c.start_ms for c in candidates)
        holders = {c.source for c in candidates if c.start_ms == other}
        start, end = other, checked
    else:
        other = min(_ref_end(c, d) for c in candidates)
        holders = {c.source for c in candidates if _ref_end(c, d) == other}
        start, end = checked, other
    credited = sorted(set(sources) | holders, key=lambda s: _ref_source_rank(s, x))
    return Marker(mtype, start, end, tuple(s.value for s in credited)), other


def _ref_own_marker(c, x):
    return Marker(c.type, c.start_ms, _ref_end(c, x.duration_ms), (c.source.value,))


def _ref_agreeing_sets(cands, x):
    """Maximal mutually agreeing subsets spanning >= 2 groups, ascending by their smallest compared value."""
    n, d = len(cands), x.duration_ms
    neighbours = [sum(1 << j for j in range(n) if _ref_agree(cands[i], cands[j], d)) for i in range(n)]
    cliques = [m for m in range(1, 1 << n) if all(neighbours[i] & m == m for i in range(n) if m >> i & 1)]
    maximal = [m for m in cliques if not any(not m >> k & 1 and neighbours[k] & m == m for k in range(n))]
    sets = [[cands[i] for i in range(n) if m >> i & 1] for m in maximal]
    sets = [
        s
        for s in sets
        if len({_ref_group(c) for c in s}) >= 2
        # season audio and markers already on servers never agree on their own
        and any(c.source not in (*_REF_SERVER, S.SEASON_AUDIO, S.SEASON_AUDIO_PREVIOUS) for c in s)
    ]
    return sorted(sets, key=lambda s: min(_ref_value(c, d) for c in s))


def _ref_compose(members, mtype, x, text_start=False):
    d = x.duration_ms
    confirmed = [c for c in members if any(_ref_group(o) != _ref_group(c) and _ref_agree(c, o, d) for o in members)]
    suppliers = [c for c in confirmed if c.source not in _REF_SERVER]
    # Checked edge: the best-ranked agreeing non-server candidate (source order first); other edge: the safer value of
    # every confirmed candidate, server markers included (they may shorten the skip). An intro's or recap's end comes
    # from a source that reads this file when one agrees: IntroDB's and TheIntroDB's times are another release's. Weighed
    # against a credits chapter (text_start), a set's start is credit text's when it holds one.
    reads_file = (S.CHAPTERS, S.SEASON_AUDIO, S.SEASON_AUDIO_PREVIOUS, S.CREDITS_TEXT)
    file_edge = mtype in _REF_START_TYPES and any(c.source in reads_file for c in suppliers)
    text_first = text_start and any(c.source is S.CREDITS_TEXT for c in suppliers)
    winner = min(
        suppliers,
        key=lambda c: (
            file_edge and _ref_timed_on_any_release(c),
            text_first and c.source is not S.CREDITS_TEXT,
            _ref_rank(c, x),
        ),
    )
    # Credits: credit text starts the skip whenever the winner starts more than 5 s from it, or, on an episode, when an
    # online database's start is more than 1 s before it.
    texts = [c for c in suppliers if c.source is S.CREDITS_TEXT]
    if mtype is T.CREDITS and texts:
        text = min(texts, key=lambda c: _ref_rank(c, x))
        online = winner.source in (S.THEINTRODB, S.INTRODB, S.SKIPDB)
        if abs(text.start_ms - winner.start_ms) > 5_000 or (
            online and not x.is_movie and text.start_ms - winner.start_ms > 1_000
        ):
            winner = text
    if mtype in _REF_START_TYPES:
        # Season audio one other episode supports doesn't set the start when an agreeing non-server answer of another
        # group starts more than 15 s before it: it may be only part of the opening.
        partial = [
            c
            for c in confirmed
            if c.source is S.SEASON_AUDIO
            and c.origin.split("/")[0] == "1"
            and any(
                o.source not in _REF_SERVER and _ref_group(o) != _ref_group(c) and c.start_ms - o.start_ms > 15_000
                for o in confirmed
            )
        ]
        pool = [c for c in confirmed if c not in partial] or confirmed
        # A start nobody else has within 5 s gives way to one somebody has. An importer's copy doesn't back its source.
        backed = []
        for one, other in itertools.permutations(pool, 2):
            is_copy = S.SERVER_MARKERS_IMPORTED in (one.source, other.source) and _ref_group(one) == _ref_group(other)
            if one.source != other.source and abs(one.start_ms - other.start_ms) <= 5_000 and not is_copy:
                backed.append(one)
        pool = backed or pool
        start, end = max(c.start_ms for c in pool), _ref_end(winner, d)
        edge = [c for c in pool if c.start_ms == start]
    else:
        start, end = winner.start_ms, min(_ref_end(c, d) for c in confirmed)
        edge = [c for c in confirmed if _ref_end(c, d) == end]
    credited = {winner.source, *(c.source for c in edge), *(c.source for c in confirmed if _ref_agree(winner, c, d))}
    decided_by = tuple(s.value for s in sorted(credited, key=lambda s: _ref_source_rank(s, x)))
    return Marker(mtype, start, end, decided_by), winner


def _ref_sets_decide(sets, mtype, x, text_start=False):
    """The marker agreeing sets decide (rule 4), or None. Sets that conflict leave it to the one set holding a source
    holding credit text (none or several: nothing); a composed marker failing sanity gives way to the own edges of
    the credit text in it (none: nothing)."""
    tol = _ref_tolerance(mtype)
    composed = [_ref_compose(members, mtype, x, text_start=text_start) for members in sets]
    values = [_ref_marker_value(marker) for marker, _ in composed]
    if any(abs(a - b) > tol for a, b in itertools.combinations(values, 2)):
        sets = [members for members in sets if any(c.source in _REF_WINS_A_DISAGREEMENT for c in members)]
        if len(sets) != 1:
            return None
    merged = list({id(c): c for members in sets for c in members}.values())
    won, winner = _ref_compose(merged, mtype, x, text_start=text_start)
    if _ref_times_sane(Candidate(mtype, won.start_ms, won.end_ms, winner.source), x):
        return won
    if x.publish_when != "medium":
        return None
    reads = [c for c in merged if c.source in _REF_WINS_A_DISAGREEMENT and _ref_times_sane(c, x)]
    return _ref_own_marker(min(reads, key=lambda c: _ref_rank(c, x)), x) if reads else None


def _ref_rests_on_a_file_read(marker, sane, x):
    """Credited credit text gave the marker's checked edge (within the tolerance), or season audio agrees with the end
    of an intro a chapter gave."""
    checked = _ref_marker_value(marker)
    near = [c for c in sane if abs(_ref_value(c, x.duration_ms) - checked) <= _ref_tolerance(marker.type)]
    if marker.type is T.INTRO and "chapters" in marker.decided_by and any(c.source is S.SEASON_AUDIO for c in near):
        return True
    return any(c.source in _REF_WINS_A_DISAGREEMENT and c.source.value in marker.decided_by for c in near)


def _ref_confirmed_short_openings(of_type, x):
    """The intros of 10 s or more from the file's first 2 s that confirm the opening: IntroDB's and TheIntroDB's with the
    season audio and SkipDB ones ending within 5 s of them, else season audio's own that end within 1 s of two of the
    season's, else season audio's own of under 20 s that end up to 10 s before one of IntroDB's or TheIntroDB's, else
    season audio's own that two other episodes play later in the file, else season audio's own with the show's name on
    screen."""
    d = x.duration_ms
    short = [
        c
        for c in of_type
        if 0 <= c.start_ms < 2_000 and _ref_end(c, d) - c.start_ms >= 10_000 and _ref_times_sane(c, x)
    ]
    crowd = [c for c in short if c.source in (S.INTRODB, S.THEINTRODB)]
    checks = [c for c in short if c.source in (S.SEASON_AUDIO, S.SKIPDB)]
    checks = [c for c in checks if any(abs(_ref_end(c, d) - _ref_end(a, d)) <= 5_000 for a in crowd)]
    if checks:
        return crowd + checks
    if by_season := [c for c in short if _ref_season_vouches(c, x)]:
        return by_season
    own = [c for c in short if c.source is S.SEASON_AUDIO]
    past = [c for c in own if any(_ref_end(c, d) <= _ref_end(a, d) <= _ref_end(c, d) + 10_000 for a in crowd)]
    if by_listing := [c for c in past if _ref_audio_opening(c, x)]:
        return by_listing
    return own if x.opening_plays_later else [c for c in own if c.shows_name]


def _ref_season_vouches(c, x):
    near = [
        ends for ends in x.season_opening_ends_ms if min(abs(_ref_end(c, x.duration_ms) - e) for e in ends) <= 1_000
    ]
    return c.source is S.SEASON_AUDIO and len(near) >= 2


def _ref_audio_opening(c, x):
    return (
        c.type is T.INTRO
        and c.source in (S.SEASON_AUDIO, S.SEASON_AUDIO_PREVIOUS)
        and c.start_ms < 2_000
        and _ref_end(c, x.duration_ms) - c.start_ms < 20_000
    )


def _ref_decide_type(mtype, cands, x):
    """A type by the usual rules, season audio's own short opening counting as season audio having found nothing."""
    of_type = [c for c in cands if c.type is mtype and not _ref_audio_opening(c, x)]
    if any(_ref_audio_opening(c, x) for c in cands):
        x = replace(x, source_order=tuple(s for s in x.source_order if s != "season_audio"))
    return _ref_decide_sane(mtype, of_type, [c for c in of_type if _ref_is_sane(c, x)], x)


def _ref_settled(mtype, cands, x):
    """What settles a type agreeing sources left undecided by contradicting its chapter or each other, else None: the
    chapter a read of the file agrees with, the sets holding the file's detector, another chapter, what they share."""
    decision = _ref_decide_type(mtype, cands, x)
    if not decision.reason.startswith(_REF_CONTRADICTIONS):
        return None
    d = x.duration_ms
    sane = [c for c in cands if c.type is mtype and not _ref_audio_opening(c, x) and _ref_is_sane(c, x)]
    chapters = [c for c in sane if c.source is S.CHAPTERS]
    others = [c for c in sane if c.source is not S.CHAPTERS]
    if chapters:
        first = _ref_first_chapter(mtype, chapters, x)
        keeps = (S.CREDITS_TEXT, S.SEASON_AUDIO) if mtype is T.INTRO else (S.CREDITS_TEXT,)
        reads = [c for c in others if c.source in keeps and _ref_agree(c, first, d)]
        if reads:
            credited = sorted({S.CHAPTERS, *(c.source for c in reads)}, key=lambda s: _ref_source_rank(s, x))
            labels = " and ".join(dict.fromkeys(_REF_LABEL[c.source] for c in reads))
            marker = Marker(mtype, first.start_ms, _ref_end(first, d), tuple(s.value for s in credited))
            reason = f"chapters, {labels} agrees; {decision.reason}"
            return TypeDecision(mtype, DecisionStatus.DECIDED, (marker,), None, reason)
    if mtype in (T.INTRO, T.CREDITS):
        detector = S.SEASON_AUDIO if mtype is T.INTRO else S.CREDITS_TEXT
        read = [
            c
            for members in _ref_agreeing_sets(others, x)
            if any(c.source is detector for c in members)
            for c in members
        ]
        if read:
            once = list({id(c): c for c in read}.values())
            won, _ = _ref_compose(once, mtype, x, text_start=mtype is T.CREDITS)
            if _ref_times_sane(Candidate(mtype, won.start_ms, won.end_ms, S.CHAPTERS), x):
                names = ", ".join(won.decided_by)
                who = "season audio" if mtype is T.INTRO else "credit text"
                reason = f"sources agree: {names}; {decision.reason}, the side {who} agrees with is used"
                if chapters:
                    reason = f"{_REF_AUDIO_WINS if mtype is T.INTRO else _REF_TEXT_WINS}: {names}"
                return TypeDecision(mtype, DecisionStatus.DECIDED, (won,), None, reason)
    return _ref_from_another_chapter(mtype, sane, x) or _ref_what_the_sides_share(mtype, sane, x)


_REF_CONTRADICTIONS = (
    "chapters contradicted by agreeing sources",
    "agreeing sources conflict",
    "agreeing sources contradict the result",
)


def _ref_first_chapter(mtype, chapters, x):
    if mtype in _REF_START_TYPES:
        return min(chapters, key=lambda c: (c.start_ms, _ref_end(c, x.duration_ms)))
    return max(chapters, key=lambda c: (c.start_ms, -_ref_end(c, x.duration_ms)))


def _ref_from_another_chapter(mtype, sane, x):
    """What the usual rules decide from the first (last) other chapter a second source agrees with, joined by the
    chapter it touches when such a source covers that one too."""
    d, tol = x.duration_ms, _ref_tolerance(mtype)
    chapters = [c for c in sane if c.source is S.CHAPTERS]
    others = [c for c in sane if c.source is not S.CHAPTERS]
    if not chapters:
        return None
    first = _ref_first_chapter(mtype, chapters, x)
    agreed = [c for c in chapters if c is not first and any(_ref_agree(c, o, d) for o in others)]
    if not agreed:
        return None
    chosen = _ref_first_chapter(mtype, agreed, x)
    decision = _ref_decide_sane(mtype, sane, sane, x, chosen=chosen)
    if decision.status is not DecisionStatus.DECIDED:
        return None
    marker = decision.markers[0]
    partners = [o for o in others if _ref_agree(chosen, o, d)]
    if mtype in _REF_START_TYPES:
        nearest_first = sorted(chapters, key=lambda c: c.start_ms, reverse=True)
    else:
        nearest_first = sorted(chapters, key=lambda c: _ref_end(c, d))
    for c in nearest_first:
        start, end = marker.start_ms, marker.end_ms
        if mtype in _REF_START_TYPES:
            if abs(_ref_end(c, d) - start) <= 1_000 and min(o.start_ms for o in partners) <= c.start_ms + tol:
                start = c.start_ms
        elif abs(c.start_ms - end) <= 1_000 and max(_ref_end(o, d) for o in partners) >= _ref_end(c, d) - tol:
            end = _ref_end(c, d)
        if (start, end) != (marker.start_ms, marker.end_ms):
            if _ref_times_sane(Candidate(mtype, start, end, S.CHAPTERS), x):
                return replace(decision, markers=(replace(marker, start_ms=start, end_ms=end),))
    return decision


def _ref_what_the_sides_share(mtype, sane, x):
    """The latest start and earliest end of the first chapter and every answer in an agreeing set, no server having its
    own marker: 20 s or more of an intro, credits' ends less than 3 s after that start left out."""
    d = x.duration_ms
    if mtype not in (T.INTRO, T.CREDITS) or x.publish_when != "medium":
        return None
    if any(c.source is S.SERVER_MARKERS for c in sane):
        return None
    chapters = [c for c in sane if c.source is S.CHAPTERS]
    sets = _ref_agreeing_sets([c for c in sane if c.source is not S.CHAPTERS], x)
    if not sets:
        return None
    sides = [c for members in sets for c in members]
    if chapters:
        sides.append(_ref_first_chapter(mtype, chapters, x))
    # The detector that reads this file limits the part as well, unless too little is then left.
    detector = S.SEASON_AUDIO if mtype is T.INTRO else S.CREDITS_TEXT
    reads = [c for c in sane if c.source is detector]
    for used in ([*sides, *reads], sides):
        start = max(c.start_ms for c in used)
        ends = [_ref_end(c, d) for c in used if mtype is T.INTRO or _ref_end(c, d) - start >= 3_000]
        if not ends or (mtype is T.INTRO and min(ends) - start < 20_000):
            continue
        if not _ref_times_sane(Candidate(mtype, start, min(ends), S.CHAPTERS), x):
            continue
        credited = sorted({c.source for c in used}, key=lambda s: _ref_source_rank(s, x))
        names = " and ".join(_REF_LABEL[s] for s in credited)
        reason = SHARED_PART_REASON if mtype is T.INTRO else LATEST_START_REASON
        marker = Marker(mtype, start, min(ends), tuple(s.value for s in credited))
        return TypeDecision(mtype, DecisionStatus.DECIDED, (marker,), None, f"{reason}: {names}")
    return None


def _ref_short_opening(cands, x):
    """The intro of a confirmed short opening, or None: every answer of 10 s or more counts, whatever it says, but an
    IntroDB or TheIntroDB opening that runs on past one season audio found, or starts inside it and ends from 5 s before
    it to 10 s after it. SkipDB doesn't end it before season audio."""
    if x.copied_opening_unheard:
        return None
    of_type = [c for c in cands if c.type is T.INTRO]
    confirmed = _ref_confirmed_short_openings(of_type, x)
    if not confirmed:
        return None
    long_enough = [c for c in of_type if 0 <= c.start_ms < 2_000 and _ref_end(c, x.duration_ms) - c.start_ms >= 10_000]
    counting = [
        c
        for c in of_type
        if (_ref_is_sane(c, x) and not _ref_audio_opening(c, x))
        or (_ref_times_sane(c, x) and any(c is o for o in long_enough))
    ]
    if all(c.source is S.SEASON_AUDIO and _ref_audio_opening(c, x) for c in confirmed):  # the season's own word
        last = max(_ref_end(c, x.duration_ms) for c in confirmed)

        def from_inside(c):
            return c.start_ms < last and last - 5_000 <= _ref_end(c, x.duration_ms) <= last + 10_000

        counting = [
            c
            for c in counting
            if c.source not in (S.INTRODB, S.THEINTRODB)
            or (_ref_end(c, x.duration_ms) <= last + 5_000 if c.start_ms < 2_000 else not from_inside(c))
        ]
    d = _ref_decide_sane(T.INTRO, of_type, counting, x)
    if d.status is not DecisionStatus.DECIDED:
        return None
    end = d.markers[0].end_ms
    if any(c.source is S.SKIPDB and _ref_end(c, x.duration_ms) == end for c in of_type):
        audio = [_ref_end(c, x.duration_ms) for c in of_type if c.source is S.SEASON_AUDIO]
        end = max([end, *(e for e in audio if e <= end + 5_000)])
        d = replace(d, markers=(replace(d.markers[0], end_ms=end),))
    if not any(abs(_ref_end(c, x.duration_ms) - end) <= 5_000 for c in confirmed):
        return None
    crowd = any(
        a.source in (S.INTRODB, S.THEINTRODB)
        and b.source in (S.SEASON_AUDIO, S.SKIPDB)
        and abs(_ref_end(a, x.duration_ms) - _ref_end(b, x.duration_ms)) <= 5_000
        for a in confirmed
        for b in confirmed
    )
    if crowd:
        return d
    if any(_ref_season_vouches(c, x) for c in confirmed):
        return replace(d, reason=f"two other episodes of the season confirm the opening; {d.reason}")
    if not any(
        c.start_ms < 2_000
        and _ref_times_sane(c, x)
        and any(0 <= _ref_end(c, x.duration_ms) - _ref_end(a, x.duration_ms) <= 10_000 for a in confirmed)
        for c in of_type
        if c.source in (S.INTRODB, S.THEINTRODB) and _ref_end(c, x.duration_ms) - c.start_ms >= 10_000
    ):
        why = "the show's name is on screen during or just after the opening season audio found"
        if x.opening_plays_later:
            why = "two other episodes of the show play the same sound after their opening scene"
        return replace(d, reason=f"{why}; {d.reason}")
    return replace(
        d,
        reason=f"IntroDB or TheIntroDB lists an opening that runs on a few seconds past the one season audio found; {d.reason}",
    )


def _ref_lone_source(mtype, sane, x):
    """What a type gets when no two independent sources agree: (marker, reason, whether it is decided)."""
    d = x.duration_ms
    groups = sorted({_ref_group(c) for c in sane})
    ranked = sorted(sane, key=lambda c: _ref_rank(c, x))

    def may_decide_alone(c):
        # season audio alone: intros only
        if c.source is S.SEASON_AUDIO:
            return mtype is T.INTRO
        return c.source not in _REF_AGREEMENT_ONLY

    proposal = next((c for c in ranked if may_decide_alone(c)), None)
    own = [c for c in sane if proposal is not None and _ref_group(c) == _ref_group(proposal)]
    rest = [c for c in sane if proposal is None or _ref_group(c) != _ref_group(proposal)]
    # servers' own markers agreeing with season audio are no second source,
    # but they don't hold it back either.
    only_agreeing_servers = all(c.source in _REF_SERVER for c in rest) and all(
        _ref_agree(o, c, d) for o in rest for c in own
    )
    if x.publish_when != "medium" or proposal is None or not only_agreeing_servers:
        disagree = any(
            _ref_group(a) != _ref_group(b) and not _ref_agree(a, b, d) for a, b in itertools.combinations(sane, 2)
        )
        kinds = {c.source for c in sane}
        # only season audio and markers already on servers, and they agree
        audio_with_server = (
            kinds <= {*_REF_AUDIO, *_REF_SERVER} and kinds & set(_REF_AUDIO) and kinds & set(_REF_SERVER)
        )
        if disagree:
            reason = f"sources disagree: {', '.join(groups)}"
            # Only credit text wins a disagreement: an intro disagreement writes nothing.
            proposal = next((c for c in ranked if c.source in _REF_WINS_A_DISAGREEMENT), None)
        elif audio_with_server:
            reason = _REF_AUDIO_WITH_SERVER
        else:
            held = x.publish_when != "medium" and proposal is not None
            reason = _ref_lone_reason(mtype, kinds, ranked[0].source, high_held_it=held)
        # At "medium" a source that may decide alone still does, with its own edges.
        if x.publish_when != "medium" or proposal is None:
            return _ref_own_marker(ranked[0], x), reason, False
        result = _ref_own_marker(proposal, x)
        reason = f"single source ({proposal.source.value}); {reason}"
    else:
        if not all(_ref_agree(a, b, d) for a, b in itertools.combinations(own, 2)):
            return _ref_own_marker(proposal, x), "source disagrees with itself", False
        result, _ = _ref_shorter(mtype, _ref_value(proposal, d), own, x, {proposal.source})
        reason = f"single source ({proposal.source.value})"
        if not _ref_times_sane(Candidate(mtype, result.start_ms, result.end_ms, proposal.source), x):
            if proposal.source not in _REF_WINS_A_DISAGREEMENT:
                return _ref_own_marker(proposal, x), "sources disagree on the other edge", False
            result, reason = _ref_own_marker(proposal, x), f"{reason}; sources disagree on the other edge"
    return result, reason, True


def _ref_part_both_have(mtype, sane, x):
    """The longest stretch season audio's intro shares with another source's, when it is 20 s or more (10 s with the
    show's name on screen in season audio's): (marker, reason), or None."""
    if mtype is not T.INTRO or x.publish_when != "medium":
        return None
    if any(c.source is S.SERVER_MARKERS for c in sane):
        return None
    best = None
    for a in sane:
        for o in sane:
            if a.source is not S.SEASON_AUDIO or o.source in _REF_AUDIO:
                continue
            start, end = max(a.start_ms, o.start_ms), min(_ref_end(a, x.duration_ms), _ref_end(o, x.duration_ms))
            if end - start < (min(10_000, _ref_end(a, x.duration_ms) - a.start_ms) if a.shows_name else 20_000):
                continue
            rank = (end - start, -_REF_SOURCES.index(o.source), start)
            if best is None or rank > best[0]:
                best = rank, start, end, o.source
    if best is None:
        return None
    _rank, start, end, other = best
    both = sorted((S.SEASON_AUDIO, other), key=lambda s: _ref_source_rank(s, x))
    names = " and ".join(_REF_LABEL[s] for s in both)
    reason = f"sources disagree on where the titles start or end, so only the part they share counts: {names}"
    return Marker(mtype, start, end, tuple(s.value for s in both)), reason


def _ref_decide_sane(mtype, of_type, sane, x, chosen=None):
    d, tol = x.duration_ms, _ref_tolerance(mtype)

    def no_evidence(proposed, reason):
        return TypeDecision(mtype, DecisionStatus.NO_EVIDENCE, (), proposed, reason)

    def decided(marker, reason):
        return TypeDecision(mtype, DecisionStatus.DECIDED, (marker,), None, reason)

    if not sane:
        failed = {
            0: "no evidence",
            1: "1 answer failed the sanity checks: its times can't be right for this file",
        }
        many = f"{len(of_type)} answers failed the sanity checks: their times can't be right for this file"
        reason = failed.get(len(of_type), many)
        # An intro whose answers are all refused for starting after 35% of the file alone needs a second proof.
        if (
            mtype is T.INTRO
            and of_type
            and all(
                c.start_ms * 100 > 35 * d and sanity_problem(c, replace(x, intro_anywhere=True)) is None
                for c in of_type
            )
        ):
            reason = "an intro after 35% of the file needs a second proof"
        return TypeDecision(mtype, DecisionStatus.NO_EVIDENCE, (), None, reason)

    # Rule 14: an IntroDB/TheIntroDB intro (or recap) agreeing with nothing else, of season audio's length (5 s) but
    # starting more than 15 s from it, both at least 30 s long or the show's name on screen in season audio's, is timed
    # on another release: it is left out.
    def another_release(c):
        if c.type not in _REF_START_TYPES or not _ref_timed_on_any_release(c):
            return False
        if any(_ref_group(o) != _ref_group(c) and _ref_agree(c, o, d) for o in sane):
            return False
        own_length = _ref_end(c, d) - c.start_ms
        for a in (a for a in sane if a.source is S.SEASON_AUDIO):
            audio_length = _ref_end(a, d) - a.start_ms
            long_enough = a.shows_name or min(own_length, audio_length) >= 30_000
            same = abs(own_length - audio_length) <= 5_000 and long_enough
            if same and abs(c.start_ms - a.start_ms) > 15_000:
                return True
        return False

    sane = [c for c in sane if not another_release(c)]
    chapters = [c for c in sane if c.source is S.CHAPTERS]
    others = [c for c in sane if c.source is not S.CHAPTERS]
    agreeing_sets = _ref_agreeing_sets(others if chapters else sane, x)
    guard_pool = others
    overruled = False
    if chapters:
        chosen = chosen or _ref_first_chapter(mtype, chapters, x)
        guard_pool = [c for c in sane if c is not chosen]
        result, reason = _ref_own_marker(chosen, x), "chapters"
        credits_chapter = mtype is T.CREDITS
        against = []
        for members in agreeing_sets:
            marker, _ = _ref_compose(members, mtype, x, text_start=credits_chapter)
            if abs(_ref_marker_value(marker) - _ref_marker_value(result)) > tol:
                against.append((members, marker))
        if against:
            # Rule 3 for credits: sets that each hold credit text and a source of another group (a server's own
            # marker included) decide, at credit text's start, as rule 4 would decide them.
            paired = credits_chapter and all(
                any(c.source is S.CREDITS_TEXT for c in members)
                and any(_ref_group(c) != "credits_text" for c in members)
                for members, _ in against
            )
            if paired:
                won = _ref_sets_decide([members for members, _ in against], mtype, x, text_start=True)
                # One file read's own edges (the insane-composition fallback) never overrule a chapter.
                if won is not None and len(won.decided_by) > 1:
                    result, reason, overruled = won, f"{_REF_TEXT_WINS}: " + ", ".join(won.decided_by), True
            # Rule 3 for intros: sets that each hold this season's audio and a non-server source of another
            # group decide, as rule 4 would decide them, unless season audio agrees with an earlier chapter end too.
            audio_paired = mtype is T.INTRO and all(
                any(c.source is S.SEASON_AUDIO for c in members)
                and any(c.source not in _REF_SERVER and _ref_group(c) != "season_audio" for c in members)
                for members, _ in against
            )
            chapter_heard = mtype is T.INTRO and any(
                c.source in (S.SEASON_AUDIO, *_REF_WINS_A_DISAGREEMENT) and abs(_ref_end(c, d) - result.end_ms) <= tol
                for c in others
            )
            if audio_paired:
                won = _ref_sets_decide([members for members, _ in against], mtype, x)
                shorter = won is not None and (won.end_ms <= result.end_ms or not chapter_heard)
                if won is not None and len(won.decided_by) > 1 and shorter:
                    result, reason, overruled = won, f"{_REF_AUDIO_WINS}: " + ", ".join(won.decided_by), True
            if not overruled:
                names = ", ".join(against[0][1].decided_by)
                contradicted = "chapters contradicted by agreeing sources: " + names
                # Credit text (season audio for an intro) agreeing with the chapter's checked edge keeps the
                # chapter, credited.
                keeps = (*_REF_WINS_A_DISAGREEMENT, S.SEASON_AUDIO) if mtype is T.INTRO else _REF_WINS_A_DISAGREEMENT
                reads = [
                    c for c in others if c.source in keeps and abs(_ref_value(c, d) - _ref_marker_value(result)) <= tol
                ]
                if not reads:
                    return no_evidence(result, contradicted)
                credited = sorted({S.CHAPTERS, *(c.source for c in reads)}, key=lambda s: _ref_source_rank(s, x))
                labels = " and ".join(dict.fromkeys(_REF_LABEL[c.source] for c in reads))
                marker = Marker(mtype, result.start_ms, result.end_ms, tuple(s.value for s in credited))
                return decided(marker, f"chapters, {labels} agrees; {contradicted}")
        text_can_check = (
            credits_chapter
            and "credits_text" in x.source_order
            and not any(c.source is S.CREDITS_TEXT for c in others)
            and not any(abs(c.start_ms - result.start_ms) <= tol for c in others)
        )
        if not overruled and text_can_check and any(_ref_group(c) == "skipdb" for c in others):
            return no_evidence(result, _REF_TEXT_WAITS)
        # An online intro ending inside the chapter has season audio read the file first.
        online = (S.INTRODB, S.THEINTRODB, S.SKIPDB, S.SERVER_MARKERS_IMPORTED)
        audio_can_check = (
            mtype is T.INTRO
            and not overruled
            and "season_audio" in x.source_order
            and not any(c.source in _REF_AUDIO for c in others)
            and not any(abs(_ref_end(c, d) - result.end_ms) <= tol for c in others)
            and any(c.source in online and result.start_ms < _ref_end(c, d) < result.end_ms - tol for c in others)
        )
        if audio_can_check:
            return no_evidence(result, _REF_AUDIO_WAITS)
        # Credit text read with this chapter as its hint moves its start to the roll, unless another source agrees with
        # the chapter.
        hinted = [
            c
            for c in others
            if c.source is S.CREDITS_TEXT and c.origin == f"the frames move the credits chapter at {chosen.start_ms} ms"
        ]
        if (
            credits_chapter
            and not overruled
            and len(hinted) == 1
            and abs(hinted[0].start_ms - result.start_ms) > tol
            and not any(c.source is not S.CREDITS_TEXT and abs(c.start_ms - result.start_ms) <= tol for c in others)
        ):
            both = sorted((S.CHAPTERS, S.CREDITS_TEXT), key=lambda s: _ref_source_rank(s, x))
            moved = Marker(
                mtype, hinted[0].start_ms, min(result.end_ms, _ref_end(hinted[0], d)), tuple(s.value for s in both)
            )
            if _ref_times_sane(Candidate(mtype, moved.start_ms, moved.end_ms, S.CHAPTERS), x):
                result, reason, overruled = moved, _REF_TEXT_MOVES, True
        backing = [c for c in others if abs(_ref_value(c, d) - _ref_marker_value(result)) <= tol]
        # An intro chapter far longer than the season's other intro chapters needs one agreeing source.
        limit = x.intro_chapter_limit_ms
        suspect = mtype is T.INTRO and limit is not None and result.end_ms - result.start_ms > limit
        if suspect and not [c for c in backing if c.source not in _REF_SERVER]:
            return no_evidence(result, _REF_LONG_INTRO_CHAPTER)
        if not overruled and len({_ref_group(c) for c in backing}) >= (1 if suspect else 2):
            chapter = result
            everyone = {S.CHAPTERS, *(c.source for c in backing)}
            shorter, other = _ref_shorter(mtype, _ref_marker_value(chapter), backing, x, everyone)
            own_other = chapter.start_ms if mtype in _REF_START_TYPES else chapter.end_ms
            if (other > own_other) if mtype in _REF_START_TYPES else (other < own_other):
                # A safer edge that leaves too little keeps the chapter's own edges, uncredited.
                if _ref_times_sane(Candidate(mtype, shorter.start_ms, shorter.end_ms, S.CHAPTERS), x):
                    result = Marker(mtype, shorter.start_ms, shorter.end_ms, shorter.decided_by)
            elif suspect:
                credited = sorted(everyone, key=lambda s: _ref_source_rank(s, x))
                result = Marker(mtype, chapter.start_ms, chapter.end_ms, tuple(s.value for s in credited))
    elif agreeing_sets:
        composed = [_ref_compose(members, mtype, x) for members in agreeing_sets]
        values = [_ref_marker_value(marker) for marker, _ in composed]
        outvoted = ""
        if any(abs(a - b) > tol for a, b in itertools.combinations(values, 2)):
            ranked = [
                composed[i] for i in sorted(range(len(composed)), key=lambda i: (_ref_rank(composed[i][1], x), i))
            ]
            names = " vs ".join(dict.fromkeys(_ref_group_label(_ref_group(winner)) for _, winner in ranked))
            # Exactly one of the conflicting sets holds credit text: that set decides.
            read = [members for members in agreeing_sets if any(c.source in _REF_WINS_A_DISAGREEMENT for c in members)]
            if len(read) != 1:
                return no_evidence(ranked[0][0], f"agreeing sources conflict: {names}")
            agreeing_sets = read
            outvoted = f"; agreeing sources conflict ({names}), the side credit text agrees with is used"
        merged = list({id(c): c for members in agreeing_sets for c in members}.values())
        result, winner = _ref_compose(merged, mtype, x)
        if not _ref_times_sane(Candidate(mtype, result.start_ms, result.end_ms, winner.source), x):
            # At "medium" credit text in the set, with sane edges of its own, decides with them.
            reads = [c for c in merged if c.source in _REF_WINS_A_DISAGREEMENT and _ref_times_sane(c, x)]
            if x.publish_when != "medium" or not reads:
                return no_evidence(_ref_own_marker(winner, x), "agreeing sources disagree on the other edge")
            read = min(reads, key=lambda c: _ref_rank(c, x))
            reason = f"single source ({read.source.value}); agreeing sources disagree on the other edge"
            return decided(_ref_own_marker(read, x), reason)
        reason = "sources agree: " + ", ".join(result.decided_by) + outvoted
        # Credit text supplied the start over another source that isn't a server's marker: the reason says so.
        credited = {S(v) for v in result.decided_by} - set(_REF_SERVER) - {S.CREDITS_TEXT}
        if mtype is T.CREDITS and winner.source is S.CREDITS_TEXT and credited:
            reason += "; start from credit text"
    else:
        result, reason, settled = _ref_lone_source(mtype, sane, x)
        if not settled:
            shared = _ref_part_both_have(mtype, sane, x)
            if shared is None:
                return no_evidence(result, reason)
            result, reason = shared

    far = [c for c in guard_pool if abs(_ref_value(c, d) - _ref_marker_value(result)) > tol]
    contradicting = {
        _ref_group(c)
        for a, b in itertools.combinations(far, 2)
        if _ref_group(a) != _ref_group(b) and _ref_agree(a, b, d)
        for c in (a, b)
    }
    if contradicting and not _ref_rests_on_a_file_read(result, sane, x):
        return no_evidence(
            result, "agreeing sources contradict the result: " + ", ".join(map(_ref_group_label, sorted(contradicting)))
        )

    return decided(result, reason)


def _ref_shorten(decision, cands, x):
    """Rule 7, run on decisions that are still decided after the overlap checks: a credits/preview start moves later
    to a server's own detection. Any own marker covering or agreeing with the start blocks it; each server offers its
    first start inside the skip, the latest offer wins."""
    mtype, result, d = decision.type, next(iter(decision.markers), None), x.duration_ms
    read_from_the_file = {"chapters", "credits_text", "season_audio", "season_audio_previous"} & set(result.decided_by)
    tol = 5_000 if mtype is T.CREDITS and not x.is_movie and not read_from_the_file else _ref_tolerance(mtype)
    if mtype in _REF_START_TYPES or result.locked:
        return decision
    own = [c for c in cands if c.type is mtype and _ref_is_sane(c, x) and c.source is S.SERVER_MARKERS]
    if any(c.start_ms <= result.start_ms <= _ref_end(c, d) or abs(c.start_ms - result.start_ms) <= tol for c in own):
        return decision
    offers = {}
    close = [c for c in own if abs(c.start_ms - result.start_ms) <= _ref_tolerance(mtype)]
    for c in close if close else own:
        if result.start_ms + tol < c.start_ms < result.end_ms - tol:
            offers[c.origin] = min(c.start_ms, offers.get(c.origin, c.start_ms))
    if not offers:
        return decision
    start = max(offers.values())
    credited = {S(v) for v in result.decided_by} | {S.SERVER_MARKERS}
    decided_by = tuple(s.value for s in sorted(credited, key=lambda s: _ref_source_rank(s, x)))
    origins = sorted(o for o, v in offers.items() if v == start and o)
    note = "start shortened to the server's own marker" + (f" ({', '.join(origins)})" if origins else "")
    if not _ref_times_sane(Candidate(mtype, start, result.end_ms, S.CHAPTERS), x):
        return decision  # the unshortened marker stands
    shortened = Marker(mtype, start, result.end_ms, decided_by)
    return TypeDecision(mtype, DecisionStatus.DECIDED, (shortened,), None, f"{decision.reason}; {note}")


def _ref_overlap(a, b):
    return max(0, min(a.end_ms, b.end_ms) - max(a.start_ms, b.start_ms))


def _ref_decide(cands, x, locked):
    """The usual rules; where they leave the intro undecided, its confirmed short opening, unless a recap overlaps it.
    An opening the season's other episodes open on counts as season audio's."""
    if x.heard_opening is not None:
        out = _ref_decide([*cands, x.heard_opening], replace(x, heard_opening=None), locked)
        if out[T.INTRO].status is DecisionStatus.DECIDED:
            reason = f"two other episodes of the season play the sound of the opening IntroDB or TheIntroDB lists; {out[T.INTRO].reason}"
            out[T.INTRO] = replace(out[T.INTRO], reason=reason)
        return out
    usual = _ref_decide_with(cands, x, locked, None)
    if usual[T.INTRO].status is not DecisionStatus.NO_EVIDENCE:
        return usual
    if (opening := _ref_short_opening(cands, x)) is not None:
        late = _ref_decide_with(cands, x, locked, opening)
        if late[T.INTRO].status is DecisionStatus.DECIDED:
            return late
    if x.copied_opening_unheard:
        usual[T.INTRO] = replace(usual[T.INTRO], reason=COPIED_OPENING_REASON)
        return usual
    usual = _ref_decide_with(cands, x, locked, None, settle_intro=True)
    long_enough = [c for c in cands if _ref_end(c, x.duration_ms) - c.start_ms >= 10_000]
    if usual[T.INTRO].reason == "no evidence" and any(_ref_audio_opening(c, x) for c in long_enough):
        usual[T.INTRO] = replace(usual[T.INTRO], reason=UNCONFIRMED_OPENING_REASON)
    return usual


def _ref_decide_with(cands, x, locked, opening, settle_intro=False):
    out = {}
    settled = {}
    for mtype in T:
        lock = locked.get(mtype)
        if isinstance(lock, tuple) and lock and all(isinstance(m, Marker) and m.type is mtype for m in lock):
            out[mtype] = TypeDecision(
                mtype, DecisionStatus.DECIDED, tuple(replace(m, locked=True) for m in lock), None, "locked by user"
            )
        elif mtype not in x.enabled_types:
            out[mtype] = TypeDecision(mtype, DecisionStatus.DISABLED, (), None, "detection off")
        elif mtype is T.INTRO and opening is not None:
            out[mtype] = opening
        else:
            out[mtype] = _ref_decide_type(mtype, cands, x)
            answer = _ref_settled(mtype, cands, x) if settle_intro or mtype is not T.INTRO else None
            if answer is not None:
                settled[mtype] = answer
    out = _ref_demoted(out)
    # A contradiction is settled last, only where that takes no decided type's marker away, nor its own.
    for mtype, answer in settled.items():
        with_answer = {**out, mtype: answer}
        if _ref_demoted(with_answer) == with_answer:
            out = with_answer
    # Rule 7 runs on what is still decided, then the best-ranked server's later credits sections are added.
    return {
        t: _ref_later_sections(_ref_shorten(o, cands, x), cands, x) if o.status is DecisionStatus.DECIDED else o
        for t, o in out.items()
    }


def _ref_demoted(decisions):
    """The decisions with those an overlap with another type takes away undecided."""
    out = dict(decisions)

    def demote(decision, reason):
        return TypeDecision(decision.type, DecisionStatus.NO_EVIDENCE, (), next(iter(decision.markers), None), reason)

    decided = {t: next(iter(o.markers), None) for t, o in out.items() if o.status is DecisionStatus.DECIDED}
    if T.INTRO in decided and T.RECAP in decided and _ref_overlap(decided[T.INTRO], decided[T.RECAP]) > 5_000:
        overrules_its_chapter = "season audio and agreeing sources contradict" in out[T.INTRO].reason
        recap = decided[T.RECAP]
        recap_goes_alone = overrules_its_chapter and not recap.locked and "chapters" in recap.decided_by
        for t in (T.RECAP,) if recap_goes_alone else (T.INTRO, T.RECAP):
            if not decided[t].locked:
                out[t] = demote(out[t], "intro and recap overlap")
    if T.PREVIEW in decided and T.CREDITS in decided and _ref_overlap(decided[T.PREVIEW], decided[T.CREDITS]) > 10_000:
        if not decided[T.PREVIEW].locked:
            out[T.PREVIEW] = demote(out[T.PREVIEW], "preview overlaps credits")
    return out


def _ref_later_sections(decision, cands, x):
    """The best-ranked server's sane credits sections starting more than the tolerance after the last span."""
    if decision.type is not T.CREDITS or decision.markers[0].locked:
        return decision
    servers = [c for c in cands if c.type is T.CREDITS and c.source in SERVER_SOURCES and _ref_is_sane(c, x)]
    if not servers:
        return decision
    best = min(servers, key=lambda c: _ref_rank(c, x))
    last_end = max(m.end_ms for m in decision.markers)
    spans = list(decision.markers)
    for c in sorted(servers, key=lambda c: c.start_ms):
        if (c.source, c.origin) != (best.source, best.origin) or c.start_ms <= last_end + _ref_tolerance(T.CREDITS):
            continue
        span = Marker(T.CREDITS, c.start_ms, _ref_end(c, x.duration_ms), (c.source.value,))
        if _ref_times_sane(Candidate(T.CREDITS, span.start_ms, span.end_ms, S.CHAPTERS), x) and (
            spans_problem(T.CREDITS, (*spans, span)) is None
        ):
            spans.append(span)
    added = len(spans) - len(decision.markers)
    if not added:
        return decision
    note = f"plus {added} later {'section' if added == 1 else 'sections'} from server markers"
    return TypeDecision(T.CREDITS, DecisionStatus.DECIDED, tuple(spans), None, f"{decision.reason}; {note}")


_EVERY_REASON = (
    "locked by user",
    "detection off",
    "no evidence",
    "failed the sanity checks",
    "an intro after 35% of the file needs a second proof",
    "chapters",
    "chapters contradicted by agreeing sources",
    "agreeing sources conflict",
    "agreeing sources disagree on the other edge",
    "sources disagree on the other edge",
    "agreeing sources contradict the result",
    "sources agree",
    "single source",
    "the side credit text agrees with is used",
    "the side season audio agrees with is used",
    "agrees; chapters contradicted by agreeing sources",
    "source disagrees with itself",
    "sources disagree",
    _REF_ONLINE_WHY,
    _REF_AUDIO_WHY,
    _REF_SERVER_WHY,
    _REF_HIGH_WHY,
    "shortened to the server's own marker",
    "intro and recap overlap",
    "preview overlaps credits",
    _REF_LONG_INTRO_CHAPTER,
    _REF_AUDIO_WITH_SERVER,
    _REF_TEXT_WAITS,
    _REF_TEXT_WINS,
    _REF_AUDIO_WINS,
    _REF_AUDIO_WAITS,
    _REF_TEXT_MOVES,
    SHARED_PART_REASON,
    LATEST_START_REASON,
)


def _reason_kind(reason):
    """The longest known reason fragment in `reason`, so "chapters contradicted..." isn't counted as "chapters"."""
    return max((r for r in _EVERY_REASON if r in reason), key=len)


# Server markers come up twice as often, so several servers' markers often land in one file.
_NON_CHAPTER_SOURCES = [s for s in S if s not in (S.USER, S.CHAPTERS)] + [S.SERVER_MARKERS]


def _random_candidates(rng, mtype, duration, anchor):
    """Candidates on a coarse grid near `anchor`, so agreeing sets bridge and conflict, and compared
    values and cross-type overlaps often land exactly on their tolerance boundaries."""
    step = _ref_tolerance(mtype) // 4
    if rng.random() < 0.35:
        # A bridge: the middle centre agrees with both outer ones, which don't agree with each other.
        offsets = [0, 3, 6]
    else:
        offsets = list(itertools.accumulate(rng.choice((3, 4, 5, 6, 8)) for _ in range(rng.choice((0, 1, 2, 2)))))
        offsets.insert(0, 0)
    first = anchor + step * rng.randint(-4, 4)
    centres = [first + step * offset for offset in offsets]
    if rng.random() < 0.25:
        # One source (or the IntroDB pair) only: what "medium" decides on. The sources that may decide alone come up
        # more often: credit text three times (besides chapters the only one for credits and previews), SkipDB twice
        # (intros and recaps). Season audio (which may decide an intro alone) comes up as often as the
        # rest: the draws stay as they were, so every seed keeps its files.
        crowd = [S.THEINTRODB, S.INTRODB, S.SERVER_MARKERS_IMPORTED]
        alone = [*_NON_CHAPTER_SOURCES, S.CHAPTERS, S.CREDITS_TEXT, S.CREDITS_TEXT, S.SKIPDB]
        sources = rng.choice((crowd, [rng.choice(alone)]))
        count, chapter_count = rng.randint(1, 4), 0
    else:
        sources, count, chapter_count = _NON_CHAPTER_SOURCES, rng.randint(2, 7), rng.choice((0, 0, 1, 2))
    out = []
    for i in range(count):
        source = S.CHAPTERS if i < chapter_count else rng.choice(sources)
        value = rng.choice(centres) + step * rng.choice((-1, 0, 0, 1))
        if source is S.CHAPTERS and rng.random() < 0.5:
            value = centres[0]  # a chapter at one end of a bridge, the far pair at the other
        if mtype in _REF_START_TYPES:
            end = None if rng.random() < 0.04 else value
            start = max(0, value - rng.choice((2_000, 5_000, 20_000, 30_000, 45_000, 60_000)))
        else:
            start = value
            end = rng.choice(
                (None, None, start + 2_000, start + 5_000, start + 30_000, duration + 2_000, duration + 2_001)
            )
        confidence = rng.choice((0.5, 0.9, 1.0, 1.0, 1.0, 0.0, math.nan, math.inf))
        c = Candidate(mtype, start, end, source, confidence, f"server-{rng.randint(1, 3)}")
        out.append(c)
        roll = rng.random()
        if roll < 0.08:
            out.append(c)  # the same object twice
        elif roll < 0.16:
            out.append(Candidate(mtype, start, end, source, c.confidence, "another-server"))
        elif roll < 0.3 and source is S.CHAPTERS:
            other_end = start + 30_000 if end is None else end + rng.choice((-15_000, 15_000))
            out.append(Candidate(mtype, start, other_end, source, c.confidence))  # tied chapter start
    return out


def _random_file(rng):
    duration = rng.choice((240_000, 1_320_000, 1_320_000, 2_700_000, 6_000_000))
    is_movie = rng.random() < (0.8 if duration == 6_000_000 else 0.1)
    order = ORDER if rng.random() < 0.4 else tuple(rng.sample(ORDER, rng.randint(2, len(ORDER))))
    enabled = frozenset(t for t in T if rng.random() < 0.85)
    x = DecisionContext(duration, is_movie, rng.choice(("high", "medium")), enabled, order)
    # Intro and recap share an anchor, as do credits and preview, so their decided markers overlap.
    start_anchor = rng.randrange(50_000, min(150_000, duration // 2), 5_000)
    end_anchor = duration * rng.choice((80, 86, 93)) // 100 // 5_000 * 5_000
    cands = [
        c
        for t in T
        if rng.random() < 0.8
        for c in _random_candidates(rng, t, duration, start_anchor if t in _REF_START_TYPES else end_anchor)
    ]
    locked = {}
    for t in T:
        roll = rng.random()
        start = start_anchor - 20_000 if t in _REF_START_TYPES else end_anchor
        if roll < 0.06:
            locked[t] = (Marker(t, start, start + 40_000, ("user",), locked=rng.random() < 0.5),)
        elif roll < 0.08:
            wrong_type = T.CREDITS if t is T.INTRO else T.INTRO
            locked[t] = (Marker(wrong_type, start, start + 40_000, ("user",)),)
    # The season's intro-chapter limit lands inside the 2-60 s spread of generated intro lengths half of the time. Drawn
    # last, so every other draw of a seed stays what it was before the limit existed.
    if rng.random() < 0.5:
        x = replace(x, intro_chapter_limit_ms=rng.choice((20_000, 35_000, 50_000)))
    # The database an importer plugin's copy names (rule 8), drawn after everything else for the same reason. A copy
    # that appears twice (the same object) gets one name.
    named = {}
    for c in cands:
        if c.source is S.SERVER_MARKERS_IMPORTED and id(c) not in named:
            named[id(c)] = replace(c, copied_from=rng.choice(("", "introdb", "skipdb", "aniskip")))
    cands = [named.get(id(c), c) for c in cands]
    # A tenth of the files have their intros moved into the first seconds of the file, where an online one shorter than
    # 20 s is a logo and is left out; drawn last for the same reason.
    if rng.random() < 0.1:
        moved = {}
        for c in cands:
            if c.type is T.INTRO and id(c) not in moved:
                start = rng.choice((0, 1_999, 2_000))
                moved[id(c)] = replace(
                    c, start_ms=start, end_ms=start + rng.choice((7_000, 15_000, 19_999, 20_000, 22_000))
                )
        cands = [moved.get(id(c), c) for c in cands]
    cands, x, locked = _draws_for_the_newer_rules(
        *_draws_for_rules_2_3_6_14(cands, x, locked, start_anchor, end_anchor)
    )
    return [_without_words(c) for c in cands], x, locked


def _drawn_from(*drawn):
    """The seed of a file's own draws. Without the fields added since that these files don't set, so a new one leaves
    every seed's files as they were."""
    return repr(drawn).replace(", shows_name=None", "")


def _without_words(c):
    """Credit text as today's reader answers: no words. A credit text answer carrying words is a credits section
    (``test_decide_sections.py``), and the draws name a server in every origin. Applied after the draws, which seed
    from the candidates as drawn."""
    if c.source is S.CREDITS_TEXT and not c.origin.startswith("the frames "):
        return replace(c, origin="")
    return c


def _draws_for_the_newer_rules(cands, x, locked):
    """The shapes the newer rules need, from a generator seeded by the file itself, as the other draws are.

    A fifth of the files with a credits chapter get credit text read with it as the hint, on both sides of the 10 s
    agreement tolerance, sometimes read with another chapter's start, sometimes beside another source agreeing with the
    chapter (rule 3's move). A fifth of the files with an intro chapter get an online intro ending inside it, 5-5.001 s
    or more before its end, and half of those season audio agreeing with that answer or with the chapter (rule 3's
    season audio check).
    """
    rng = random.Random(_drawn_from("newer-rules", cands, x.duration_ms, x.publish_when, x.source_order))
    credits_chapters = [c for c in cands if c.type is T.CREDITS and c.source is S.CHAPTERS]
    if credits_chapters and rng.random() < 0.2:
        chosen = max(credits_chapters, key=lambda c: c.start_ms)
        hint_ms = chosen.start_ms if rng.random() < 0.8 else chosen.start_ms + 5_000
        offset = rng.choice((-60_000, -10_001, -10_000, 10_000, 10_001, 30_000))
        cands = [c for c in cands if c.source is not S.CREDITS_TEXT or c.type is not T.CREDITS]
        verdict = rng.choice(("move", "move", "keep"))
        cands.append(Candidate(T.CREDITS, chosen.start_ms + offset, None, S.CREDITS_TEXT, 1.0,
                               f"the frames {verdict} the credits chapter at {hint_ms} ms"))  # fmt: skip
        if rng.random() < 0.3:
            cands.append(Candidate(T.CREDITS, chosen.start_ms + 2_000, None, rng.choice((S.SKIPDB, S.SERVER_MARKERS)),
                                   origin="server-1"))  # fmt: skip
    intro_chapters = [c for c in cands if c.type is T.INTRO and c.source is S.CHAPTERS and c.end_ms is not None]
    if intro_chapters and rng.random() < 0.3:
        chosen = min(intro_chapters, key=lambda c: c.start_ms)
        # The online answer ends 5-5.001 s before the chapter or half-way through it.
        end = chosen.end_ms - rng.choice((5_000, 5_001, max(5_001, (chosen.end_ms - chosen.start_ms) // 2)))
        crowd = rng.choice((S.INTRODB, S.SKIPDB, S.SERVER_MARKERS_IMPORTED))
        cands.append(Candidate(T.INTRO, chosen.start_ms, end, crowd, 1.0, "jellyfin-1"))
        if rng.random() < 0.6:
            cands = [c for c in cands if c.source not in _REF_AUDIO]
            audio_end = rng.choice((end + 2_000, end - 1_000, chosen.end_ms - 1_000))
            cands.append(Candidate(T.INTRO, chosen.start_ms + 1_000, audio_end, S.SEASON_AUDIO, 1.0, "4/5"))
    # A tenth of the files get season audio one other episode supports, starting 15-15.001 s or more after an online
    # intro that agrees on the end (rule 4: a partial match doesn't set the start).
    online = [c for c in cands if c.type is T.INTRO and c.source in (S.INTRODB, S.SKIPDB) and c.end_ms is not None]
    if online and rng.random() < 0.1:
        o = rng.choice(online)
        shift = rng.choice((15_000, 15_001, 40_000))
        cands = [c for c in cands if not (c.type is T.INTRO and c.source in _REF_AUDIO)]
        cands.append(Candidate(T.INTRO, o.start_ms + shift, o.end_ms + rng.choice((-1_000, 2_000)), S.SEASON_AUDIO,
                               1.0, rng.choice(("1/1", "1/2", "2/2"))))  # fmt: skip
    return cands, x, locked


def _draws_for_rules_2_3_6_14(cands, x, locked, start_anchor, end_anchor):
    """The shapes rules 2, 3, 6 and 14 need, from a generator seeded by the file itself, so the
    shared stream -- and every file the seeds drew before -- stays as it was.

    A fifth of the files have credits and previews ending just past the file, on both sides of the 5 s an online answer
    may overshoot by (rule 2); a fifth get an IntroDB/TheIntroDB intro of a season audio answer's length (or 5-5.001 s
    off it) shifted 10-80 s (rule 14).
    """
    # Not the frozenset of enabled types: its order follows string hashing, which changes from run to run.
    rng = random.Random(_drawn_from(cands, x.duration_ms, x.publish_when, x.source_order))
    duration = x.duration_ms
    if rng.random() < 0.2:
        ended = {}
        for c in cands:
            if c.type in (T.CREDITS, T.PREVIEW) and id(c) not in ended and rng.random() < 0.5:
                ended[id(c)] = replace(c, end_ms=duration + rng.choice((2_001, 4_999, 5_000, 5_001)))
        cands = [ended.get(id(c), c) for c in cands]
    audio = [c for c in cands if c.type is T.INTRO and c.source is S.SEASON_AUDIO and c.end_ms is not None]
    if audio and rng.random() < 0.2:
        a = rng.choice(audio)
        shift = rng.choice((-80_000, -40_000, -15_001, -15_000, -10_000, 15_001, 40_000))
        length = a.end_ms - a.start_ms + rng.choice((-5_001, -5_000, 0, 3_000, 5_000, 5_001))
        start = max(0, a.start_ms + shift)
        crowd = rng.choice((S.INTRODB, S.THEINTRODB))
        cands.append(Candidate(T.INTRO, start, start + length, crowd, rng.choice((0.9, 1.0))))
    # And a twentieth have their credits replaced by a credits chapter SkipDB contradicts (Somebody Somewhere S03), with
    # credit text agreeing with SkipDB, with the chapter, or not yet answered, and sometimes a server's marker (rule 3).
    if rng.random() < 0.05:
        early = end_anchor - rng.choice((15_000, 60_000))
        scene = [Candidate(T.CREDITS, end_anchor, None, S.CHAPTERS), Candidate(T.CREDITS, early, duration, S.SKIPDB)]
        text_at = rng.choice((None, early + 2_000, end_anchor + 1_000))
        if text_at is not None:
            scene.append(Candidate(T.CREDITS, text_at, None, S.CREDITS_TEXT))
        if rng.random() < 0.3:
            scene.append(Candidate(T.CREDITS, rng.choice((early + 3_000, end_anchor)), None, S.SERVER_MARKERS,
                                   origin="server-1"))  # fmt: skip
        cands = [c for c in cands if c.type is not T.CREDITS] + scene
    # SkipDB no longer decides alone, so one source's own answers leaving too short a skip once composed (rule 6) come
    # up less: a thirtieth of the files get two season audio intros agreeing on the end, one starting 2 s before it.
    if rng.random() < 0.03:
        end = start_anchor + 30_000
        pair = [Candidate(T.INTRO, start_anchor, end, S.SEASON_AUDIO, 1.0, "3/5"),
                Candidate(T.INTRO, end - 2_000, end + 1_000, S.SEASON_AUDIO, 1.0, "2/5")]  # fmt: skip
        cands = [c for c in cands if c.type is not T.INTRO] + pair
    # Only credit text wins a conflict between agreeing clusters: a fortieth of the files have their credits
    # replaced by two clusters that conflict, credit text in one of them (in both, a fifth of the time).
    if rng.random() < 0.025:
        near, far = end_anchor, end_anchor + rng.choice((-30_000, 30_000))
        scene = [Candidate(T.CREDITS, near, None, S.CREDITS_TEXT), Candidate(T.CREDITS, near + 1_000, None, S.SKIPDB),
                 Candidate(T.CREDITS, far, None, S.THEINTRODB),
                 Candidate(T.CREDITS, far + 2_000, None, S.SERVER_MARKERS, origin="server-1")]  # fmt: skip
        if rng.random() < 0.2:
            scene.append(Candidate(T.CREDITS, far + 1_000, None, S.CREDITS_TEXT))
        cands = [c for c in cands if c.type is not T.CREDITS] + scene
    return cands, x, locked


# One seed of dense random files reaches every reason (the reference test asserts it); more seeds repeat the branches.
FILES = 1000


class TestMatchesReference:
    """decide() against the independent reference above, over dense random files.

    Clustered values make agreeing sets bridge, overlap and conflict; files also mix chapters with
    tied starts, locks (including mistyped ones), both publish settings, all four types, missing
    and overshooting ends, movies, partial/shuffled source orders, duplicate candidates and several
    server markers. Every result must equal the reference exactly and survive shuffling the input.
    """

    @pytest.mark.parametrize("seed", [20260913])
    def test_decide_matches_reference_and_ignores_input_order(self, seed):
        rng = random.Random(seed)
        seen = set()
        for _ in range(FILES):
            cands, x, locked = _random_file(rng)
            got = decide(cands, x, locked)
            assert got == _ref_decide(cands, x, locked), (cands, x, locked)
            shuffled = cands[:]
            rng.shuffle(shuffled)
            assert decide(shuffled, x, locked) == got, (cands, shuffled, x, locked)
            seen.update(_reason_kind(dec.reason) for dec in got.values())
        # A generator that stopped reaching a rule would make this test pass vacuously.
        assert seen == set(_EVERY_REASON)

    def test_short_openings_match_the_reference(self):
        """Files whose intros sit at the very start, 9-25 s long, beside a few longer ones, a chapter or a recap."""
        rng = random.Random(20261222)
        how = collections.Counter()
        sources = (S.SEASON_AUDIO, S.SEASON_AUDIO_PREVIOUS, S.INTRODB, S.THEINTRODB, S.SKIPDB, S.SERVER_MARKERS)
        for _ in range(5 * FILES):
            cands = [
                intro(src, start := rng.choice((0, 0, 1_999, 2_000)), start + rng.choice(range(9_000, 25_001, 1_000)))
                for src in rng.sample(sources, rng.randint(1, 3))
            ]
            if rng.random() < 0.3:
                cands.append(intro(rng.choice((*sources, S.CHAPTERS)), 60_000, rng.choice((90_000, 120_000))))
            if rng.random() < 0.2:
                cands.append(Candidate(T.RECAP, 0, rng.choice((4_000, 60_000)), S.CHAPTERS))
            if rng.random() < 0.15:  # a listing that runs on past season audio's opening
                end = rng.choice(range(10_000, 20_000, 1_000))
                past = end + rng.choice((5_000, 5_001, 10_000, 10_001))
                online = intro(rng.choice((S.INTRODB, S.THEINTRODB)), 0, past)
                if rng.random() < 0.5:  # from the title card on
                    online = replace(online, start_ms=rng.choice((2_000, end - 1_000, end)))
                cands = [intro(S.SEASON_AUDIO, 0, end), online, *cands[:1]]
            order = ORDER if rng.random() < 0.7 else tuple(rng.sample(ORDER, rng.randint(2, len(ORDER))))
            near = next((c.end_ms for c in cands if c.source is S.SEASON_AUDIO), 16_000)
            ends = tuple(
                tuple(near + rng.choice((-1_001, -1_000, 0, 1_000, 1_001)) for _ in range(rng.randint(1, 2)))
                for _ in range(rng.choice((0, 2, 3)))
            )
            x = replace(
                ctx(publish_when="medium", types=(T.INTRO, T.RECAP), order=order),
                season_opening_ends_ms=ends,
                copied_opening_unheard=rng.random() < 0.05,
                opening_plays_later=rng.random() < 0.4,
            )
            if not any(c.source is S.SEASON_AUDIO for c in cands) and rng.random() < 0.3:
                x = replace(x, heard_opening=intro(S.SEASON_AUDIO, 0, rng.choice(range(9_000, 25_001, 1_000))))
            named = rng.choice((True, True, False, None))
            cands = [replace(c, shows_name=named) if c.source is S.SEASON_AUDIO else c for c in cands]
            got = decide(cands, x, {})
            assert got == _ref_decide(cands, x, {}), (cands, x)
            assert decide(cands[::-1], x, {}) == got, (cands, x)
            for m in got[T.INTRO].markers:
                if m.start_ms < 2_000 and m.end_ms - m.start_ms < 20_000:
                    how[got[T.INTRO].reason.split(";")[0].split(":")[0]] += 1
        reasons = (
            SEASON_CONFIRMED_REASON,
            LISTED_PAST_REASON,
            PLAYS_LATER_REASON,
            NAME_SHOWN_REASON,
            HEARD_OPENING_REASON,
            "sources agree",
        )
        assert min(how[r] for r in reasons) > 20, how


def _checked_edge(marker):
    return marker.end_ms if marker.type in _REF_START_TYPES else marker.start_ms


def _decide_unshortened(cands, x, locked):
    """decide() without rule 7's last step (a server's own credits/preview start moving a decided start later)."""
    with pytest.MonkeyPatch.context() as mp:
        mp.setattr(decide_module, "_shorten_to_server_markers", lambda decision, sane, ctx: decision)
        return decide(cands, x, locked)


def _unlocked_decided(decision):
    return decision.status is DecisionStatus.DECIDED and not decision.markers[0].locked


class TestThePartBothHave:
    """Season audio and another source with the same titles, whose edges lie too far apart to agree."""

    @staticmethod
    def _decide(*cands, publish_when="medium"):
        return decide(list(cands), ctx(publish_when=publish_when), {})[T.INTRO]

    @pytest.mark.parametrize("other", [S.INTRODB, S.THEINTRODB, S.SKIPDB, S.SERVER_MARKERS_IMPORTED])
    @pytest.mark.parametrize(
        ("audio", "listed", "both"),
        [((0, 25_000), (0, 38_000), (0, 25_000)), ((200_000, 260_000), (205_000, 250_000), (205_000, 250_000))],
        ids=["it-stops-sooner", "it-runs-on-at-both-ends"],
    )
    def test_it_counts(self, other, audio, listed, both):
        d = self._decide(intro(S.SEASON_AUDIO, *audio), intro(other, *listed))
        assert d.markers == (Marker(T.INTRO, *both, d.markers[0].decided_by),)
        assert set(d.markers[0].decided_by) == {"season_audio", other.value}
        assert d.reason.startswith(f"{SHARED_PART_REASON}: ")

    @pytest.mark.parametrize(
        ("audio", "listed", "decided"),
        [
            ((0, 20_000), (0, 40_000), True),
            ((0, 19_999), (0, 40_000), False),  # a logo's length
            ((100_000, 150_000), (130_000, 170_000), True),
            ((100_000, 150_000), (130_001, 170_000), False),
            ((100_000, 150_000), (170_000, 200_000), False),
        ],
    )
    def test_they_share_at_least_20_s(self, audio, listed, decided):
        d = self._decide(intro(S.SEASON_AUDIO, *audio), intro(S.THEINTRODB, *listed))
        assert (d.status is DecisionStatus.DECIDED) is decided

    @pytest.mark.parametrize(("shows_name", "listed_ms", "decided"), [
        (True, 10_000, True), (True, 9_999, False), (False, 19_999, False), (None, 19_999, False)
    ])  # fmt: skip
    def test_10_s_are_enough_when_the_shows_name_is_on_screen(self, shows_name, listed_ms, decided):
        """Futurama S06E08: season audio's 14-40 s shows it, TheIntroDB lists 13 s of that."""
        audio = replace(intro(S.SEASON_AUDIO, 13_746, 39_505), shows_name=shows_name)
        d = self._decide(audio, intro(S.THEINTRODB, 14_000, 14_000 + listed_ms))
        assert [(m.start_ms, m.end_ms) for m in d.markers] == ([(14_000, 14_000 + listed_ms)] if decided else [])

    def test_a_servers_own_marker_is_left_as_it_is(self):
        d = self._decide(intro(S.SEASON_AUDIO, 0, 44_000), intro(S.SERVER_MARKERS, 1_000, 60_000, "plex"))
        assert (d.status, d.reason) == (DecisionStatus.NO_EVIDENCE, "sources disagree: season_audio, server_markers")

    def test_a_servers_own_marker_stays_as_it_is(self):
        plex = intro(S.SERVER_MARKERS, 1_000, 60_000, "plex")
        d = self._decide(intro(S.SEASON_AUDIO, 0, 44_500), intro(S.INTRODB, 0, 32_000), plex)
        assert (d.status, d.markers) == (DecisionStatus.NO_EVIDENCE, ())

    def test_the_source_that_shares_the_most_is_taken(self):
        audio, apart = intro(S.SEASON_AUDIO, 0, 114_000), intro(S.THEINTRODB, 183_000, 293_000)
        d = self._decide(audio, intro(S.INTRODB, 0, 124_000), apart)
        assert d.markers == (Marker(T.INTRO, 0, 114_000, d.markers[0].decided_by),)
        assert set(d.markers[0].decided_by) == {"season_audio", "introdb"}

    @pytest.mark.parametrize("sources", [(S.INTRODB, S.SKIPDB), (S.SEASON_AUDIO_PREVIOUS, S.INTRODB)])
    def test_only_this_seasons_audio_settles_it(self, sources):
        d = self._decide(intro(sources[0], 0, 25_000), intro(sources[1], 0, 38_000))
        assert d.status is DecisionStatus.NO_EVIDENCE

    def test_high_still_takes_two_sources_that_agree(self):
        d = self._decide(intro(S.SEASON_AUDIO, 0, 25_000), intro(S.INTRODB, 0, 38_000), publish_when="high")
        assert d.status is DecisionStatus.NO_EVIDENCE


class TestProperties:
    """Properties of the finished decide() over the same dense random files as the reference (chapters, every crowd
    source, SkipDB, season audio and its hint, credit text, several servers' own markers and importer copies naming each
    database, locks, both levels). The rest pin the season-audio and server-marker rules and rules 6-7 as properties
    rather than cells."""

    SEEDS = (20260913,)
    FILES = FILES

    @staticmethod
    @functools.cache
    def _generated(seed, count):
        """The seed's random files, drawn once for all the properties (drawing costs as much as deciding them)."""
        rng = random.Random(seed)
        return tuple(_random_file(rng) for _ in range(count))

    def _files(self, seed):
        for cands, x, locked in self._generated(seed, self.FILES):
            yield list(cands), x, dict(locked)

    @pytest.mark.parametrize("seed", SEEDS)
    def test_rule_7_only_moves_a_decided_credits_or_preview_start_later(self, seed):
        moved = 0
        for cands, x, locked in self._files(seed):
            got, raw = decide(cands, x, locked), _decide_unshortened(cands, x, locked)
            for mtype in T:
                shortened, before = got[mtype], raw[mtype]
                if mtype in _REF_START_TYPES:  # intros and recaps are never moved
                    assert shortened == before, (cands, x)
                elif _unlocked_decided(shortened):  # never decides an undecided type, never lengthens
                    assert _unlocked_decided(before), (cands, x)
                    assert shortened.markers[0].start_ms >= before.markers[0].start_ms, (cands, x)
                    assert shortened.markers[0].end_ms == before.markers[0].end_ms, (cands, x)
                    moved += next(iter(shortened.markers), None) != next(iter(before.markers), None)
                else:  # an undecided type, or a moved start that failed sanity: the decision is as it was
                    assert shortened == before, (cands, x)
        assert moved  # a generator that stopped reaching rule 7 would pass this vacuously

    @pytest.mark.parametrize("seed", SEEDS)
    def test_season_audio_decides_alone_only_an_intro_and_never_with_markers_on_servers(self, seed):
        # This season's audio decides an intro alone; the previous season's hint and markers already on a server still
        # never decide on their own, and season audio and a server's own still never agree on their own.
        # Season audio also decides an intro at "medium" where another source disagrees or the other
        # edge fails sanity; the reason then says so after "single source (season_audio)".
        only_agree = {*_REF_AUDIO, *_REF_SERVER}
        alone = 0
        for cands, x, locked in self._files(seed):
            for mtype, decision in decide(cands, x, locked).items():
                if not _unlocked_decided(decision):
                    continue
                sources = {S(s) for s in decision.markers[0].decided_by}
                if sources <= only_agree:
                    assert (mtype, x.publish_when) == (T.INTRO, "medium"), (cands, x, decision)
                    assert S.SEASON_AUDIO in sources, (cands, x, decision)
                    if decision.reason.startswith(SHARED_PART_REASON):
                        continue  # shortened to what a server's marker covers of it too
                    assert not sources & set(_REF_SERVER), (cands, x, decision)
                    assert decision.reason.startswith("single source (season_audio)"), (cands, x, decision)
                    alone += 1
        assert alone  # a generator that stopped reaching the rule would pass this vacuously

    @pytest.mark.parametrize("seed", SEEDS)
    def test_markers_on_servers_never_supply_the_checked_edge_unless_they_shortened_it(self, seed):
        for cands, x, locked in self._files(seed):
            for mtype, decision in decide(cands, x, locked).items():
                if not _unlocked_decided(decision):
                    continue
                of_type = [c for c in cands if c.type is mtype]
                sane = [c for c in of_type if _ref_is_sane(c, x)]
                if mtype is T.INTRO:
                    sane += _ref_confirmed_short_openings(of_type, x)
                edge = _checked_edge(next(iter(decision.markers), None))
                from_a_source = any(_ref_value(c, x.duration_ms) == edge for c in sane if c.source not in _REF_SERVER)
                moved_by_a_server = shortened_by(decision.reason) is not None and any(
                    c.start_ms == edge for c in sane if c.source is S.SERVER_MARKERS
                )
                shared = decision.reason.startswith(SHARED_PART_REASON) and any(
                    c.source is S.SEASON_AUDIO and c.start_ms < edge < _ref_end(c, x.duration_ms) for c in sane
                )
                assert from_a_source or moved_by_a_server or shared, (cands, x, decision)

    @pytest.mark.parametrize("seed", SEEDS)
    def test_markers_on_servers_only_shorten_a_skip_decided_on_the_same_edge(self, seed):
        compared = 0
        for cands, x, locked in self._files(seed):
            got = decide(cands, x, locked)
            without = decide([c for c in cands if c.source not in _REF_SERVER], x, locked)
            for mtype in T:
                with_servers, bare = got[mtype], without[mtype]
                if not (_unlocked_decided(with_servers) and _unlocked_decided(bare)):
                    continue
                if shortened_by(with_servers.reason) is None and (
                    _checked_edge(next(iter(with_servers.markers), None))
                    != _checked_edge(next(iter(bare.markers), None))
                ):
                    continue  # a server's agreement confirmed another source's edge: another decision, not a longer one
                # A server's marker can also change which rule decides: it can make an agreeing pair
                # contradict the chapter, or a composed marker fail sanity, after which the chapter's or the file's own
                # read's own edges stand. Rule 7 is about the same decision with and without the servers' markers.
                same_sources = set(with_servers.markers[0].decided_by) - {"server_markers"} == set(
                    bare.markers[0].decided_by
                )
                if not same_sources or _reason_kind(with_servers.reason) != _reason_kind(bare.reason):
                    continue
                compared += 1
                assert with_servers.markers[0].end_ms <= bare.markers[0].end_ms, (cands, x)
                # The start of an intro or recap can go back to where another source has it, never before that.
                listed = [c.start_ms for c in cands if c.type is mtype and c.source not in _REF_SERVER]
                floor = min(listed) if mtype in _REF_START_TYPES else bare.markers[0].start_ms
                assert with_servers.markers[0].start_ms >= floor, (cands, x)
        assert compared

    @pytest.mark.parametrize("seed", SEEDS)
    def test_medium_only_adds_single_source_decisions_to_what_high_decides(self, seed):
        for cands, x, locked in self._files(seed):
            high = decide(cands, replace(x, publish_when="high"), locked)
            medium = decide(cands, replace(x, publish_when="medium"), locked)
            for mtype in T:
                if medium[mtype] == high[mtype]:
                    continue
                if mtype is T.INTRO and _ref_short_opening(cands, x) is not None:
                    continue  # a short opening is tried last, so what Medium alone decides comes before it
                if high[mtype].status is DecisionStatus.DECIDED:
                    # Only a decision Medium adds of the other type in the pair can take it back (rules 9-10).
                    assert medium[mtype].status is DecisionStatus.NO_EVIDENCE, (cands, x)
                    assert medium[mtype].reason in ("intro and recap overlap", "preview overlaps credits")
                elif medium[mtype].status is DecisionStatus.DECIDED:
                    assert medium[mtype].reason.startswith(
                        ("single source (", SHARED_PART_REASON, LATEST_START_REASON)
                    ), (cands, x)

    @pytest.mark.parametrize("seed", SEEDS)
    def test_every_decided_marker_passes_the_sanity_checks(self, seed):
        for cands, x, locked in self._files(seed):
            for mtype, decision in decide(cands, x, locked).items():
                if _unlocked_decided(decision):
                    marker = next(iter(decision.markers), None)
                    probe = Candidate(mtype, marker.start_ms, marker.end_ms, S.CHAPTERS)
                    assert sanity_problem(probe, x) is None, (cands, x, decision)


class TestSeasonAudioSources:
    """This season's audio decides an intro alone at "medium", the previous season's hint never does, the two are
    one independent source, and season audio and markers already on a server never agree on their own."""

    DUR = 1_321_472
    ORDER = SOURCE_ORDER

    def _ctx(self, publish_when):
        return DecisionContext(self.DUR, False, publish_when, frozenset({MarkerType.INTRO}), self.ORDER)

    def test_season_audio_alone_decides_an_intro(self):
        # "If it doesn't exist online then use the GPU/CPU check".
        c = [Candidate(MarkerType.INTRO, 126_000, 157_000, S.SEASON_AUDIO, 1.0, "10/10")]
        d = decide(c, self._ctx("medium"), {})[MarkerType.INTRO]
        assert (d.status, d.reason) == (DecisionStatus.DECIDED, "single source (season_audio)")
        assert (next(iter(d.markers), None), d.proposed) == (
            Marker(MarkerType.INTRO, 126_000, 157_000, ("season_audio",)),
            None,
        )

    @pytest.mark.parametrize(
        ("publish_when", "source", "why"),
        [
            ("medium", S.SEASON_AUDIO_PREVIOUS, "the previous season's audio found the intro; matching audio needs"),
            ("high", S.SEASON_AUDIO_PREVIOUS, "the previous season's audio found the intro; matching audio needs"),
            ("high", S.SEASON_AUDIO, 'season audio found the intro; at "high" a second source must agree'),
        ],
        ids=["hint-medium", "hint-high", "audio-high"],
    )
    def test_the_hint_alone_never_decides_nor_season_audio_at_high(self, publish_when, source, why):
        c = [Candidate(MarkerType.INTRO, 126_000, 157_000, source, 1.0, "4/4")]
        d = decide(c, self._ctx(publish_when), {})[MarkerType.INTRO]
        assert (d.status, next(iter(d.markers), None)) == (DecisionStatus.NO_EVIDENCE, None)
        assert d.reason.startswith(f"only {why}"), d.reason
        assert d.proposed == Marker(MarkerType.INTRO, 126_000, 157_000, (source.value,))

    @pytest.mark.parametrize("mtype", [MarkerType.CREDITS, MarkerType.RECAP, MarkerType.PREVIEW])
    def test_season_audio_alone_decides_nothing_but_an_intro(self, mtype):
        start, end = (20_000, 60_000) if mtype is MarkerType.RECAP else (1_290_000, 1_310_000)
        c = [Candidate(mtype, start, end, S.SEASON_AUDIO, 1.0, "10/10")]
        ctx = DecisionContext(self.DUR, False, "medium", frozenset({mtype}), self.ORDER)
        d = decide(c, ctx, {})[mtype]
        assert (d.status, next(iter(d.markers), None)) == (DecisionStatus.NO_EVIDENCE, None)
        assert d.proposed == Marker(mtype, start, end, ("season_audio",))
        assert d.reason == f"only season audio found the {mtype.value}; matching audio needs another source to agree"

    def test_season_audio_disagreeing_with_an_online_answer_decides_nothing(self):
        # Measured: where season audio and an online intro disagreed, both were wrong 6 times in 10.
        c = [
            Candidate(MarkerType.INTRO, 126_000, 157_000, S.SEASON_AUDIO, 1.0, "10/10"),
            Candidate(MarkerType.INTRO, 20_000, 60_000, S.INTRODB),
        ]
        d = decide(c, self._ctx("medium"), {})[MarkerType.INTRO]
        assert (d.status, next(iter(d.markers), None)) == (DecisionStatus.NO_EVIDENCE, None)
        assert d.proposed == Marker(MarkerType.INTRO, 20_000, 60_000, ("introdb",))
        assert d.reason == "sources disagree: introdb/theintrodb, season_audio"

    @pytest.mark.parametrize(
        ("publish_when", "reason"), [("high", "only "), ("medium", "single source (season_audio)")]
    )
    def test_hint_and_same_season_audio_are_one_source(self, publish_when, reason):
        # One source: at "high" it needs a second one; at "medium" this season's audio decides as if alone.
        c = [
            Candidate(MarkerType.INTRO, 126_000, 157_000, Source.SEASON_AUDIO_PREVIOUS, 1.0, "4/4"),
            Candidate(MarkerType.INTRO, 126_500, 157_500, Source.SEASON_AUDIO, 1.0, "1/1"),
        ]
        d = decide(c, self._ctx(publish_when), {})[MarkerType.INTRO]
        assert d.reason.startswith(reason), d.reason
        assert "sources agree" not in d.reason

    def test_hint_confirmed_by_an_independent_source_decides(self):
        c = [
            Candidate(MarkerType.INTRO, 126_000, 157_000, Source.SEASON_AUDIO_PREVIOUS, 1.0, "4/4"),
            Candidate(MarkerType.INTRO, 127_000, 158_800, Source.SKIPDB, 0.9),
        ]
        d = decide(c, self._ctx("medium"), {})[MarkerType.INTRO]
        assert d.status is DecisionStatus.DECIDED
        assert d.markers[0].decided_by == ("skipdb", "season_audio_previous")
        # The agreed end comes from the first agreeing source in the user's order (SkipDB), the start is the later one.
        assert (d.markers[0].start_ms, d.markers[0].end_ms) == (127_000, 158_800)

    @pytest.mark.parametrize("server", [S.SERVER_MARKERS, S.SERVER_MARKERS_IMPORTED])
    @pytest.mark.parametrize("reverse", [False, True])
    def test_season_audio_with_an_agreeing_server_marker_decides_as_if_alone(self, server, reverse):
        # A server's own intro detection matches audio too, so it is no second source, but it doesn't hold season
        # audio back either: the intro is season audio's own, credited to it alone, and not "agreed".
        c = [
            Candidate(MarkerType.INTRO, 126_000, 157_000, S.SEASON_AUDIO, 1.0, "9/9"),
            Candidate(MarkerType.INTRO, 130_000, 158_000, server, 1.0, "plex-1"),
        ]
        d = decide(c[::-1] if reverse else c, self._ctx("medium"), {})[MarkerType.INTRO]
        assert (d.status, d.reason) == (DecisionStatus.DECIDED, "single source (season_audio)")
        assert next(iter(d.markers), None) == Marker(MarkerType.INTRO, 126_000, 157_000, ("season_audio",))

    def test_the_single_source_rule_lets_only_markers_on_servers_stand_beside_it(self):
        # decide() takes an agreeing IntroDB to the agreement rule first; the single-source rule must not count it.
        from media_preview_generator.markers.decide import _decide_from_single_source

        c = [
            Candidate(MarkerType.INTRO, 126_000, 157_000, S.SEASON_AUDIO, 1.0, "9/9"),
            Candidate(MarkerType.INTRO, 125_000, 158_000, S.INTRODB),
        ]
        d = _decide_from_single_source(MarkerType.INTRO, c, self._ctx("medium"))
        # Season audio decides with its own edges, not as "single source (season_audio)" beside an agreeing server.
        assert (d.status, next(iter(d.markers), None)) == (
            DecisionStatus.DECIDED,
            Marker(MarkerType.INTRO, 126_000, 157_000, ("season_audio",)),
        )
        assert d.reason == (
            "single source (season_audio); only IntroDB and season audio have the intro; an online answer needs a "
            "check against the file"
        )

    def test_season_audio_disagreeing_with_a_server_marker_decides_nothing(self):
        c = [
            Candidate(MarkerType.INTRO, 126_000, 157_000, S.SEASON_AUDIO, 1.0, "9/9"),
            Candidate(MarkerType.INTRO, 146_000, 190_000, S.SERVER_MARKERS, 1.0, "plex-1"),
        ]
        d = decide(c, self._ctx("medium"), {})[MarkerType.INTRO]
        assert (d.status, next(iter(d.markers), None)) == (DecisionStatus.NO_EVIDENCE, None)
        assert d.proposed == Marker(MarkerType.INTRO, 126_000, 157_000, ("season_audio",))
        assert d.reason == "sources disagree: season_audio, server_markers"

    @pytest.mark.parametrize(
        ("publish_when", "audio", "server"),
        [
            ("high", S.SEASON_AUDIO, S.SERVER_MARKERS),
            ("high", S.SEASON_AUDIO, S.SERVER_MARKERS_IMPORTED),
            ("high", S.SEASON_AUDIO_PREVIOUS, S.SERVER_MARKERS),
            ("medium", S.SEASON_AUDIO_PREVIOUS, S.SERVER_MARKERS),
        ],
        ids=["audio-and-server-high", "audio-and-importer-copy-high", "hint-and-server-high", "hint-and-server-medium"],
    )
    def test_season_audio_and_markers_on_servers_alone_decide_nothing(self, publish_when, audio, server):
        # a server's own intro detection matches audio across episodes too, so they aren't independent;
        # the previous season's hint never decides alone, and "high" needs two sources.
        c = [
            Candidate(MarkerType.INTRO, 126_000, 157_000, audio, 1.0, "9/9"),
            Candidate(MarkerType.INTRO, 125_000, 158_000, server, 1.0, "plex-1"),
        ]
        d = decide(c, self._ctx(publish_when), {})[MarkerType.INTRO]
        assert (d.status, next(iter(d.markers), None)) == (DecisionStatus.NO_EVIDENCE, None)
        assert d.proposed == Marker(MarkerType.INTRO, 126_000, 157_000, (audio.value,))
        # Said plainly: "only season audio found the intro" would be wrong, a server's marker agrees.
        assert d.reason == (
            "Season audio and a server's own marker agree, but both come from matching audio; needs another source"
        )

    @pytest.mark.parametrize(
        ("others", "status", "reason"),
        [
            # a server's marker that disagrees: an intro disagreement writes nothing
            (
                [(S.SERVER_MARKERS, 140_000)],
                DecisionStatus.NO_EVIDENCE,
                "sources disagree: season_audio, server_markers",
            ),
            # the hint disagreeing with this season's audio: one source that contradicts itself
            ([(S.SEASON_AUDIO_PREVIOUS, 140_000)], DecisionStatus.NO_EVIDENCE, "source disagrees with itself"),
        ],
        ids=["server-disagrees", "hint-disagrees"],
    )
    def test_other_audio_disagreements_keep_their_reasons(self, others, status, reason):
        c = [
            Candidate(MarkerType.INTRO, 126_000, 157_000, S.SEASON_AUDIO, 1.0, "9/9"),
            *(Candidate(MarkerType.INTRO, start, start + 31_000, source, 1.0, "x") for source, start in others),
        ]
        d = decide(c, self._ctx("medium"), {})[MarkerType.INTRO]
        assert (d.status, d.reason) == (status, reason)
        own = Marker(MarkerType.INTRO, 126_000, 157_000, ("season_audio",))
        assert (next(iter(d.markers), None), d.proposed) == (
            (own, None) if status is DecisionStatus.DECIDED else (None, own)
        )

    def test_season_audio_and_markers_on_servers_publish_once_an_outside_source_agrees(self):
        c = [
            Candidate(MarkerType.INTRO, 126_000, 157_000, Source.SEASON_AUDIO, 1.0, "9/9"),
            Candidate(MarkerType.INTRO, 125_000, 158_000, Source.SERVER_MARKERS, 1.0, "plex-1"),
            Candidate(MarkerType.INTRO, 124_000, 156_000, Source.THEINTRODB),
        ]
        d = decide(c, self._ctx("medium"), {})[MarkerType.INTRO]
        assert d.status is DecisionStatus.DECIDED
        # Season audio reads this file, so its end is the agreed one, not TheIntroDB's (another release's times).
        assert next(iter(d.markers), None) == Marker(
            MarkerType.INTRO, 126_000, 157_000, ("theintrodb", "season_audio", "server_markers")
        )

    @pytest.mark.parametrize("server", [S.SERVER_MARKERS, S.SERVER_MARKERS_IMPORTED])
    def test_theintrodb_and_markers_on_servers_are_unchanged(self, server):
        c = [
            Candidate(MarkerType.INTRO, 124_000, 156_000, Source.THEINTRODB),
            Candidate(MarkerType.INTRO, 125_000, 158_000, server, 1.0, "plex-1"),
        ]
        d = decide(c, self._ctx("medium"), {})[MarkerType.INTRO]
        expected = DecisionStatus.NO_EVIDENCE if server is S.SERVER_MARKERS_IMPORTED else DecisionStatus.DECIDED
        assert d.status is expected  # an importer plugin's copy is TheIntroDB's own data (rule 8)

    def test_same_season_audio_confirmed_by_an_agreement_only_source_decides(self):
        c = [
            Candidate(MarkerType.INTRO, 126_000, 157_000, Source.SEASON_AUDIO, 1.0, "7/9"),
            Candidate(MarkerType.INTRO, 125_000, 160_000, Source.INTRODB),
        ]
        d = decide(c, self._ctx("medium"), {})[MarkerType.INTRO]
        assert d.status is DecisionStatus.DECIDED
        assert (d.markers[0].start_ms, d.markers[0].end_ms, d.markers[0].decided_by) == (
            126_000,
            157_000,  # season audio's end: IntroDB's times are another release's
            ("introdb", "season_audio"),
        )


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
    @pytest.mark.parametrize("publish_when", ["high", "medium"])
    def test_flagged_cells_decide_nothing_alone(self, length, others, publish_when):
        chapter = intro(S.CHAPTERS, 30_000, 30_000 + length, "Intro")
        limit = intro_chapter_limit_ms(others)
        d = decide(
            [chapter], ctx(publish_when, types=(T.INTRO,)) if limit is None else _limited(publish_when, limit), {}
        )
        assert (d[T.INTRO].status, next(iter(d[T.INTRO].markers), None), d[T.INTRO].reason) == (
            DecisionStatus.NO_EVIDENCE,
            None,
            self.REASON,
        )
        assert d[T.INTRO].proposed == Marker(T.INTRO, 30_000, 30_000 + length, ("chapters",))

    def test_a_chapter_exactly_at_the_limit_is_not_flagged(self):
        d = decide([intro(S.CHAPTERS, 30_000, 74_000)], _limited("medium", 44_000), {})[T.INTRO]
        assert (d.status, d.reason) == (DecisionStatus.DECIDED, "chapters")
        d = decide([intro(S.CHAPTERS, 30_000, 74_001)], _limited("medium", 44_000), {})[T.INTRO]
        assert (d.status, next(iter(d.markers), None), d.reason) == (DecisionStatus.NO_EVIDENCE, None, self.REASON)

    def test_no_limit_means_no_check(self):
        d = decide([intro(S.CHAPTERS, 30_000, 118_000)], ctx(types=(T.INTRO,)), {})[T.INTRO]
        assert (d.status, next(iter(d.markers), None)) == (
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
    @pytest.mark.parametrize("publish_when", ["high", "medium"])
    def test_a_flagged_chapter_with_an_agreeing_source_publishes(self, other, expected, publish_when):
        cands = [intro(S.CHAPTERS, 30_000, 118_000, "Intro"), *(other if isinstance(other, list) else [other])]
        for order in (cands, cands[::-1]):
            d = decide(order, _limited(publish_when, 44_000), {})[T.INTRO]
            assert (d.status, next(iter(d.markers), None), d.reason) == (DecisionStatus.DECIDED, expected, "chapters")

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
        d = decide([intro(S.CHAPTERS, 30_000, 118_000, "Intro"), *servers], _limited("medium", 44_000), {})[T.INTRO]
        assert (d.status, next(iter(d.markers), None), d.reason) == (DecisionStatus.NO_EVIDENCE, None, self.REASON)
        assert d.proposed == Marker(T.INTRO, 30_000, 118_000, ("chapters",))

    def test_a_flagged_chapter_with_a_source_that_disagrees_decides_nothing(self):
        cands = [intro(S.CHAPTERS, 30_000, 118_000, "Intro"), intro(S.SKIPDB, 90_000, 124_000)]
        d = decide(cands, _limited("medium", 44_000), {})[T.INTRO]
        assert (d.status, next(iter(d.markers), None), d.reason) == (DecisionStatus.NO_EVIDENCE, None, self.REASON)
        assert d.proposed == Marker(T.INTRO, 30_000, 118_000, ("chapters",))

    def test_a_flagged_chapter_backed_by_a_start_that_leaves_too_little_keeps_its_own_edges(self):
        # SkipDB confirms the end, but its start (116 s) would leave 2 s: the chapter stands as it is, uncredited.
        cands = [intro(S.CHAPTERS, 30_000, 118_000, "Intro"), intro(S.SKIPDB, 116_000, 120_000)]
        d = decide(cands, _limited("medium", 44_000), {})[T.INTRO]
        assert (d.status, d.reason) == (DecisionStatus.DECIDED, "chapters")
        assert (next(iter(d.markers), None), d.proposed) == (Marker(T.INTRO, 30_000, 118_000, ("chapters",)), None)

    def test_only_intro_chapters_are_checked(self):
        recap = Candidate(T.RECAP, 0, 100_000, S.CHAPTERS, origin="Recap")
        out = decide([recap], DecisionContext(DUR, False, "medium", frozenset({T.RECAP}), ORDER, 20_000), {})
        assert (out[T.RECAP].status, out[T.RECAP].reason) == (DecisionStatus.DECIDED, "chapters")

    def test_a_lock_still_wins(self):
        lock = Marker(T.INTRO, 30_000, 118_000, ("user",))
        d = decide([intro(S.CHAPTERS, 30_000, 118_000)], _limited("medium", 44_000), {T.INTRO: (lock,)})[T.INTRO]
        assert (d.status, d.reason) == (DecisionStatus.DECIDED, "locked by user")


def _limited(publish_when, limit):
    return DecisionContext(DUR, False, publish_when, frozenset({T.INTRO}), ORDER, limit)


def _agreed(start, end, decided_by, reason):
    return (DecisionStatus.DECIDED, start, end, decided_by, reason)


def _only(names, mtype, why="an online answer needs a check against the file"):
    """A lone answer: nothing decided, nothing agreed, and the reason names who answered."""
    verb = "found" if why.startswith("at ") else "have"
    return (DecisionStatus.NO_EVIDENCE, None, None, None, f"only {names} {verb} the {mtype}; {why}")


_COPY = "a server's imported marker"
_IDB_AND_COPY_INTRO = _only(f"IntroDB and {_COPY}", "intro")
_TIDB_AND_COPY_INTRO = _only(f"TheIntroDB and {_COPY}", "intro")
_SKIPDB_AND_COPY_INTRO = _only(f"SkipDB and {_COPY}", "intro")
_IDB_AND_COPY_CREDITS = _only(f"IntroDB and {_COPY}", "credits")
_TIDB_AND_COPY_CREDITS = _only(f"TheIntroDB and {_COPY}", "credits")
_SKIPDB_AND_COPY_CREDITS = _only(f"SkipDB and {_COPY}", "credits")
_SKIPDB_COPY_INTRO = _agreed(
    128_000, 157_000, ("skipdb", "server_markers_imported"), "sources agree: skipdb, server_markers_imported"
)
_INTRODB_COPY_INTRO = _agreed(
    128_000, 157_000, ("introdb", "server_markers_imported"), "sources agree: introdb, server_markers_imported"
)
_SKIPDB_COPY_CREDITS = _agreed(
    1_241_000, DUR, ("skipdb", "server_markers_imported"), "sources agree: skipdb, server_markers_imported"
)
_INTRODB_COPY_CREDITS = _agreed(
    1_241_000, DUR, ("introdb", "server_markers_imported"), "sources agree: introdb, server_markers_imported"
)


class TestImportedCopiesJoinTheDatabaseTheyImport:
    """Rule 8: an importer plugin's markers are in the independence group of the database it
    imports. AniSkip's, and one whose database can't be told (""), stay with IntroDB/TheIntroDB."""

    @pytest.mark.parametrize(
        ("crowd", "copied_from", "high", "medium"),
        [
            # SkipDB and its copy are one source, and SkipDB alone never decides (rule 6)
            (S.SKIPDB, "skipdb", _SKIPDB_AND_COPY_INTRO, _SKIPDB_AND_COPY_INTRO),
            (S.SKIPDB, "introdb", _SKIPDB_COPY_INTRO, _SKIPDB_COPY_INTRO),
            (S.SKIPDB, "aniskip", _SKIPDB_COPY_INTRO, _SKIPDB_COPY_INTRO),
            (S.SKIPDB, "", _SKIPDB_COPY_INTRO, _SKIPDB_COPY_INTRO),
            (S.INTRODB, "introdb", _IDB_AND_COPY_INTRO, _IDB_AND_COPY_INTRO),
            (S.THEINTRODB, "introdb", _TIDB_AND_COPY_INTRO, _TIDB_AND_COPY_INTRO),
            (S.INTRODB, "skipdb", _INTRODB_COPY_INTRO, _INTRODB_COPY_INTRO),
            # AniSkip copies stay with the crowd group: what they copy isn't measured
            (S.INTRODB, "aniskip", _IDB_AND_COPY_INTRO, _IDB_AND_COPY_INTRO),
            (S.INTRODB, "", _IDB_AND_COPY_INTRO, _IDB_AND_COPY_INTRO),
        ],
        ids=[
            "skipdb+skipdb-copy",
            "skipdb+introdb-copy",
            "skipdb+aniskip-copy",
            "skipdb+unknown-copy",
            "introdb+introdb-copy",
            "theintrodb+introdb-copy",
            "introdb+skipdb-copy",
            "introdb+aniskip-copy",
            "introdb+unknown-copy",
        ],
    )
    def test_intro(self, crowd, copied_from, high, medium):
        copy = Candidate(T.INTRO, 128_000, 160_000, S.SERVER_MARKERS_IMPORTED, origin="jf-1", copied_from=copied_from)
        for level, expected in (("high", high), ("medium", medium)):
            d = decide([intro(crowd, 127_000, 157_000), copy], ctx(level, types=(T.INTRO,)), {})[T.INTRO]
            got = (
                d.status,
                *(
                    (d.markers[0].start_ms, d.markers[0].end_ms, d.markers[0].decided_by)
                    if next(iter(d.markers), None)
                    else (None,) * 3
                ),
            )
            assert (*got, d.reason) == expected, level

    @pytest.mark.parametrize(
        ("crowd", "copied_from", "high", "medium"),
        [
            # SkipDB and its copy are one source, and SkipDB alone never decides credits, at Medium either (rule 6)
            (S.SKIPDB, "skipdb", _SKIPDB_AND_COPY_CREDITS, _SKIPDB_AND_COPY_CREDITS),
            (S.SKIPDB, "introdb", _SKIPDB_COPY_CREDITS, _SKIPDB_COPY_CREDITS),
            (S.SKIPDB, "aniskip", _SKIPDB_COPY_CREDITS, _SKIPDB_COPY_CREDITS),
            (S.SKIPDB, "", _SKIPDB_COPY_CREDITS, _SKIPDB_COPY_CREDITS),
            (S.INTRODB, "introdb", _IDB_AND_COPY_CREDITS, _IDB_AND_COPY_CREDITS),
            (S.THEINTRODB, "introdb", _TIDB_AND_COPY_CREDITS, _TIDB_AND_COPY_CREDITS),
            (S.INTRODB, "skipdb", _INTRODB_COPY_CREDITS, _INTRODB_COPY_CREDITS),
            (S.INTRODB, "aniskip", _IDB_AND_COPY_CREDITS, _IDB_AND_COPY_CREDITS),
            (S.INTRODB, "", _IDB_AND_COPY_CREDITS, _IDB_AND_COPY_CREDITS),
        ],
        ids=[
            "skipdb+skipdb-copy",
            "skipdb+introdb-copy",
            "skipdb+aniskip-copy",
            "skipdb+unknown-copy",
            "introdb+introdb-copy",
            "theintrodb+introdb-copy",
            "introdb+skipdb-copy",
            "introdb+aniskip-copy",
            "introdb+unknown-copy",
        ],
    )
    def test_credits(self, crowd, copied_from, high, medium):
        copy = Candidate(T.CREDITS, 1_242_000, None, S.SERVER_MARKERS_IMPORTED, origin="jf-1", copied_from=copied_from)
        for level, expected in (("high", high), ("medium", medium)):
            d = decide([credits(crowd, 1_241_000), copy], ctx(level, types=(T.CREDITS,)), {})[T.CREDITS]
            got = (
                d.status,
                *(
                    (d.markers[0].start_ms, d.markers[0].end_ms, d.markers[0].decided_by)
                    if next(iter(d.markers), None)
                    else (None,) * 3
                ),
            )
            assert (*got, d.reason) == expected, level

    def test_copied_from_means_nothing_on_a_servers_own_markers(self):
        own = Candidate(T.INTRO, 128_000, 160_000, S.SERVER_MARKERS, origin="plex-1", copied_from="skipdb")
        d = decide([intro(S.SKIPDB, 127_000, 157_000), own], ctx(types=(T.INTRO,)), {})[T.INTRO]
        assert (d.status, d.markers[0].start_ms, d.markers[0].end_ms) == (DecisionStatus.DECIDED, 128_000, 157_000)
        assert d.markers[0].decided_by == ("skipdb", "server_markers")


# Every source alone and in every pair (an importer plugin's copy once per database it can name), for every marker type
# at both levels: the cells rules 3, 4, 6, 7 and 8 and the season-audio and server-marker rules give, written out plainly rather than through decide.py.
_MATRIX_KINDS = (
    (S.CHAPTERS, ""),
    (S.THEINTRODB, ""),
    (S.INTRODB, ""),
    (S.SKIPDB, ""),
    (S.SEASON_AUDIO, ""),
    (S.SEASON_AUDIO_PREVIOUS, ""),
    (S.CREDITS_TEXT, ""),
    (S.SERVER_MARKERS, ""),
    (S.SERVER_MARKERS_IMPORTED, ""),
    (S.SERVER_MARKERS_IMPORTED, "introdb"),
    (S.SERVER_MARKERS_IMPORTED, "skipdb"),
    (S.SERVER_MARKERS_IMPORTED, "aniskip"),
)
# Two sane places per type, far enough apart that answers at the two never agree.
_MATRIX_NEAR = {T.INTRO: (60_000, 90_000), T.RECAP: (10_000, 40_000), T.CREDITS: (1_250_000, None),
                T.PREVIEW: (1_290_000, 1_310_000)}  # fmt: skip
_MATRIX_FAR = {T.INTRO: (150_000, 200_000), T.RECAP: (100_000, 140_000), T.CREDITS: (1_100_000, None),
               T.PREVIEW: (1_000_000, 1_020_000)}  # fmt: skip
_MATRIX_ONLY_AGREE = {S.SEASON_AUDIO, S.SEASON_AUDIO_PREVIOUS, S.SERVER_MARKERS, S.SERVER_MARKERS_IMPORTED}

# Pairs use one kind per behaviour group (see _plain_group), so no two cells hit the same branch; every kind still runs
# alone above. The pairs inside one group (two crowd sources, an importer's copy of a database, this season's audio and
# the previous season's) are the extra cells where a group has more than one source.
_MATRIX_PAIR_KINDS = (
    (S.CHAPTERS, ""),
    (S.THEINTRODB, ""),
    (S.SKIPDB, ""),
    (S.SEASON_AUDIO, ""),
    (S.CREDITS_TEXT, ""),
    (S.SERVER_MARKERS, ""),
    (S.SERVER_MARKERS_IMPORTED, "introdb"),
)
_MATRIX_SAME_GROUP_PAIRS = (
    ((S.THEINTRODB, ""), (S.INTRODB, "")),
    ((S.INTRODB, ""), (S.SERVER_MARKERS_IMPORTED, "introdb")),
    ((S.SKIPDB, ""), (S.SERVER_MARKERS_IMPORTED, "skipdb")),
    ((S.SEASON_AUDIO, ""), (S.SEASON_AUDIO_PREVIOUS, "")),
)
_MATRIX_AGREEING_PAIRS = [
    *itertools.combinations_with_replacement(_MATRIX_PAIR_KINDS, 2),
    *_MATRIX_SAME_GROUP_PAIRS,
]
_MATRIX_DISAGREEING_PAIRS = [
    *itertools.product(_MATRIX_PAIR_KINDS, repeat=2),
    *_MATRIX_SAME_GROUP_PAIRS,
    *(pair[::-1] for pair in _MATRIX_SAME_GROUP_PAIRS),
]


def _kind_id(kind):
    source, copied_from = kind
    return source.value + (f"[{copied_from}]" if copied_from else "")


def _matrix_candidate(kind, mtype, place):
    source, copied_from = kind
    start, end = place[mtype]
    return Candidate(
        mtype, start, end, source, origin="plex-1" if source in _REF_SERVER else "", copied_from=copied_from
    )


def _plain_group(kind):
    source, copied_from = kind
    if source in (S.INTRODB, S.THEINTRODB):
        return "crowd"
    if source is S.SERVER_MARKERS_IMPORTED:
        return "skipdb" if copied_from == "skipdb" else "crowd"  # AniSkip's and an unknown copy: crowd
    return "season_audio" if source is S.SEASON_AUDIO_PREVIOUS else source.value


def _alone_at_medium(source, mtype):
    """Rule 6: credit text alone, season audio alone for intros; SkipDB never."""
    return source is S.CREDITS_TEXT or (source is S.SEASON_AUDIO and mtype is T.INTRO)


def _credited(*sources):
    rank = {s: (ORDER.index(s.value) if s.value in ORDER else len(ORDER), list(S).index(s)) for s in sources}
    return tuple(s.value for s in sorted(set(sources), key=rank.__getitem__))


def _own(c):
    return (c.start_ms, DUR if c.end_ms is None else c.end_ms)


def _lone(level, *cands):
    """The lone-answer reason the matrix expects for these candidates of one type."""
    sources = {c.source for c in cands}
    held = level == "high" and any(_alone_at_medium(c.source, c.type) for c in cands)
    return _ref_lone_reason(cands[0].type, sources, S(_credited(*sources)[0]), high_held_it=held)


def _expected_alone(c, level):
    if c.source is S.CHAPTERS:
        return DecisionStatus.DECIDED, _own(c), ("chapters",), "chapters"
    if level == "medium" and _alone_at_medium(c.source, c.type):
        return DecisionStatus.DECIDED, _own(c), (c.source.value,), f"single source ({c.source.value})"
    return DecisionStatus.NO_EVIDENCE, None, None, _lone(level, c)


def _expected_agreeing(kinds, a, b, level):
    sources = {a.source, b.source}
    if S.CHAPTERS in sources:  # one agreeing source leaves a chapter as it is (rule 3)
        return DecisionStatus.DECIDED, _own(a), ("chapters",), "chapters"
    if _plain_group(kinds[0]) == _plain_group(kinds[1]):  # one source twice (rule 8): as if alone
        deciders = [c.source for c in (a, b) if _alone_at_medium(c.source, c.type)]
        if level == "medium" and deciders:
            return DecisionStatus.DECIDED, _own(a), _credited(*sources), f"single source ({deciders[0].value})"
        return DecisionStatus.NO_EVIDENCE, None, None, _lone(level, a, b)
    if sources <= _MATRIX_ONLY_AGREE:  # Season audio vs a server's own, and rule 7: nothing here makes an agreeing pair
        audio = next((c for c in (a, b) if c.source is S.SEASON_AUDIO), None)
        if level == "medium" and audio is not None and _alone_at_medium(audio.source, audio.type):
            # A server's own marker agreeing with season audio doesn't hold it back, nor is it credited.
            return DecisionStatus.DECIDED, _own(audio), ("season_audio",), "single source (season_audio)"
        if sources & set(_REF_SERVER) and sources - set(_REF_SERVER):
            return DecisionStatus.NO_EVIDENCE, None, None, _REF_AUDIO_WITH_SERVER
        return DecisionStatus.NO_EVIDENCE, None, None, _lone(level, a, b)
    reason = "sources agree: " + ", ".join(_credited(*sources))
    winner = min((c for c in (a, b) if c.source not in _REF_SERVER), key=lambda c: _ref_source_rank(c.source, ctx()))
    if a.type is T.CREDITS and winner.source is S.CREDITS_TEXT and not sources <= {S.CREDITS_TEXT, *_REF_SERVER}:
        reason += "; start from credit text"  # credit text supplied the start over another source
    return DecisionStatus.DECIDED, _own(a), _credited(*sources), reason


def _expected_disagreeing(kinds, near, far, level):
    chapter = next((c for c in (near, far) if c.source is S.CHAPTERS), None)
    if chapter is not None:  # one contradicting source never overrides a chapter (rule 3)
        other = far if chapter is near else near
        start, end = _own(chapter)
        if chapter.type is T.CREDITS and _plain_group(kinds[1] if chapter is near else kinds[0]) == "skipdb":
            # but SkipDB against a credits chapter nothing else agrees with has credit text read the file first
            return DecisionStatus.NO_EVIDENCE, None, None, _REF_TEXT_WAITS
        # Rule 7: a server's own credits/preview starting inside the decided skip, more than 10 s from both ends,
        # moves the start to it.
        if other.source is S.SERVER_MARKERS and chapter.type in (T.CREDITS, T.PREVIEW):
            if start + 10_000 < other.start_ms < end - 10_000:
                note = "chapters; start shortened to the server's own marker (plex-1)"
                return DecisionStatus.DECIDED, (other.start_ms, end), ("chapters", "server_markers"), note
        return DecisionStatus.DECIDED, (start, end), ("chapters",), "chapters"
    if _plain_group(kinds[0]) == _plain_group(kinds[1]):
        if level == "medium" and any(_alone_at_medium(c.source, c.type) for c in (near, far)):
            return DecisionStatus.NO_EVIDENCE, None, None, "source disagrees with itself"
        return DecisionStatus.NO_EVIDENCE, None, None, _lone(level, near, far)
    # Two groups disagree: at "medium" credit text decides with its own edges (measured: only credit text
    # wins a disagreement); otherwise nothing is decided.
    deciders = [c for c in (near, far) if c.source is S.CREDITS_TEXT]
    if level == "medium" and deciders:
        decider = deciders[0]
        other = far if decider is near else near
        start, end = _own(decider)
        reason = f"single source ({decider.source.value}); sources disagree: "
        # Rule 7 still moves a decided credits/preview start to a server's own marker inside the skip.
        if other.source is S.SERVER_MARKERS and decider.type in (T.CREDITS, T.PREVIEW):
            if start + 10_000 < other.start_ms < end - 10_000:
                return DecisionStatus.DECIDED, (other.start_ms, end), (decider.source.value, "server_markers"), reason
        return DecisionStatus.DECIDED, (start, end), (decider.source.value,), reason
    return DecisionStatus.NO_EVIDENCE, None, None, "sources disagree: "


def _got(decision):
    marker = next(iter(decision.markers), None)
    shown = (marker.start_ms, marker.end_ms) if marker else None
    return decision.status, shown, marker.decided_by if marker else None, decision.reason


class TestDecisionMatrix:
    """publish_when x every source alone and in every pair x every marker type (testing.md "Cover the matrix")."""

    @pytest.mark.parametrize("level", ["high", "medium"])
    @pytest.mark.parametrize("mtype", list(T), ids=lambda t: t.value)
    @pytest.mark.parametrize("kind", _MATRIX_KINDS, ids=_kind_id)
    def test_alone(self, kind, mtype, level):
        c = _matrix_candidate(kind, mtype, _MATRIX_NEAR)
        assert _got(decide([c], ctx(level, types=(mtype,)), {})[mtype]) == _expected_alone(c, level)

    @pytest.mark.parametrize("level", ["high", "medium"])
    @pytest.mark.parametrize("mtype", list(T), ids=lambda t: t.value)
    @pytest.mark.parametrize(
        "kinds",
        _MATRIX_AGREEING_PAIRS,
        ids=lambda ks: "+".join(_kind_id(k) for k in ks),
    )
    def test_agreeing_pair(self, kinds, mtype, level):
        a, b = (_matrix_candidate(k, mtype, _MATRIX_NEAR) for k in kinds)
        expected = _expected_agreeing(kinds, a, b, level)
        for order in ([a, b], [b, a]):
            assert _got(decide(order, ctx(level, types=(mtype,)), {})[mtype]) == expected

    @pytest.mark.parametrize("level", ["high", "medium"])
    @pytest.mark.parametrize("mtype", list(T), ids=lambda t: t.value)
    @pytest.mark.parametrize(
        "kinds",
        _MATRIX_DISAGREEING_PAIRS,
        ids=lambda ks: "near-" + _kind_id(ks[0]) + "+far-" + _kind_id(ks[1]),
    )
    def test_disagreeing_pair(self, kinds, mtype, level):
        near = _matrix_candidate(kinds[0], mtype, _MATRIX_NEAR)
        far = _matrix_candidate(kinds[1], mtype, _MATRIX_FAR)
        status, shown, decided_by, reason = _expected_disagreeing(kinds, near, far, level)
        for order in ([near, far], [far, near]):
            got = _got(decide(order, ctx(level, types=(mtype,)), {})[mtype])
            assert got[:3] == (status, shown, decided_by)
            assert got[3].startswith(reason) if reason.endswith(": ") else got[3] == reason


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
            self.LONG_MOVIE_MS, True, "medium", frozenset({T.CREDITS}), (), movie_credits_max_from_end_ms=cap_ms
        )
        candidate = Candidate(T.CREDITS, self.LONG_MOVIE_MS - from_end_ms, None, S.CREDITS_TEXT)
        assert sanity_problem(candidate, ctx) == expected

    def test_an_episode_is_never_capped_by_it(self):
        ctx = DecisionContext(1_320_000, False, "medium", frozenset({T.CREDITS}), (), movie_credits_max_from_end_ms=1)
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
            "medium",
            frozenset({T.CREDITS}),
            (),
            movie_credits_max_from_end_ms=max(900_000, window_ms) if is_movie else 900_000,
            credits_window_ms=window_ms,
        )
        candidate = Candidate(T.CREDITS, duration_ms - from_end_ms, None, S.CREDITS_TEXT)
        assert sanity_problem(candidate, ctx) == expected

    def test_a_preview_still_needs_the_last_25_percent(self):
        # The window is about credits; a preview that starts earlier is still refused.
        ctx = DecisionContext(
            self.EPISODE_MS, False, "medium", frozenset({T.PREVIEW}), (), credits_window_ms=30 * 60_000
        )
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
        ctx = DecisionContext(episode_ms, False, "medium", frozenset({T.CREDITS}), (), credits_window_ms=30 * 60_000)
        candidate = Candidate(T.CREDITS, episode_ms - from_end_ms, None, S.CREDITS_TEXT)
        assert sanity_problem(candidate, ctx) == expected


def _position_problem_as_written_before(mtype, start, ctx):
    """The credits/preview position rules as ``sanity_problem`` spelled them out before ``earliest_credits_start_ms``."""
    d = ctx.duration_ms
    inside_chosen_window = mtype is T.CREDITS and d - start <= ctx.credits_window_ms and start * 2 >= d
    if start * 100 < 75 * d and not inside_chosen_window:
        return f"{mtype.value} starts before the last 25% of the file"
    if mtype is T.CREDITS and ctx.is_movie and d - start > ctx.movie_credits_max_from_end_ms:
        return f"movie credits start more than {ctx.movie_credits_max_from_end_ms // 1000} s before the end"
    return None


class TestEarliestCreditsStart:
    """The one earliest credits start both sides read: ``sanity_problem`` refuses exactly the starts before it, and the
    credit text detector never reads further back for one (``detector.find_credits``)."""

    DURATIONS = (999_999, 1_320_000, 1_321_472, 2_700_000, 6_000_003, 10_800_000)
    WINDOWS = (0, 300_000, 600_000, 1_200_000, 1_800_000)

    @staticmethod
    def _ctx(duration_ms, is_movie, window_ms, types=frozenset({T.CREDITS})):
        return DecisionContext(duration_ms, is_movie, "medium", types, (), movie_credits_max_from_end_ms=max(
            900_000, window_ms), credits_window_ms=window_ms)  # fmt: skip

    @pytest.mark.parametrize("mtype", [T.CREDITS, T.PREVIEW])
    def test_the_position_rules_refuse_what_they_refused_before(self, mtype):
        rng = random.Random(20260923)
        for duration_ms, is_movie, window_ms in itertools.product(self.DURATIONS, (False, True), self.WINDOWS):
            ctx = self._ctx(duration_ms, is_movie, window_ms, frozenset({mtype}))
            edges = (duration_ms // 2, -(-75 * duration_ms // 100), duration_ms - window_ms, duration_ms - 900_000)
            starts = {edge + nudge for edge in edges for nudge in (-1, 0, 1)}
            starts |= {rng.randrange(duration_ms - MIN_SEGMENT_MS) for _ in range(200)}
            for start in sorted(s for s in starts if 0 <= s < duration_ms - MIN_SEGMENT_MS):
                candidate = Candidate(mtype, start, None, S.CHAPTERS)
                assert sanity_problem(candidate, ctx) == _position_problem_as_written_before(mtype, start, ctx), (
                    duration_ms, is_movie, window_ms, start)  # fmt: skip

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


class TestStaleServerMarkers:
    """A server's own marker made for an earlier file at this path (``Candidate.stale``) counts for nothing, as an
    unusable server answer does: it neither confirms, nor decides, nor shortens."""

    def test_a_stale_server_marker_confirms_nothing(self):
        skipdb = intro(S.SKIPDB, 127_000, 157_000)
        fresh = intro(S.SERVER_MARKERS, 128_000, 160_000, "plex-1")
        stale = replace(fresh, stale=True)

        confirmed = decide([skipdb, fresh], ctx(), {})[T.INTRO]
        alone = decide([skipdb], ctx(), {})[T.INTRO]
        with_stale = decide([skipdb, stale], ctx(), {})[T.INTRO]

        assert confirmed.status is DecisionStatus.DECIDED
        assert with_stale == alone
        assert alone.status is not DecisionStatus.DECIDED

    def test_a_stale_server_marker_doesnt_shorten_a_skip(self):
        chapters = credits(S.CHAPTERS, 1_200_000)
        text = credits(S.CREDITS_TEXT, 1_201_000)
        later = credits(S.SERVER_MARKERS, 1_215_000, origin="plex-1")
        assert decide([chapters, text, replace(later, stale=True)], ctx(), {}) == decide([chapters, text], ctx(), {})


class TestOnlineTimesFromAnotherSpeed:
    """A 25 fps release of a film-rate show plays 4.3 % fast, so IntroDB's film-rate times run late on it (Bones
    S07E01: the theme plays 310-338 s, IntroDB says 324-354 s), and the other way round on a film-rate file. An
    IntroDB or TheIntroDB answer (or an importer plugin's copy of one) on a 25 fps or film-rate file is read scaled to
    the file's own clock only when, as it is, it agrees with no other source and, scaled, it agrees with one; it then
    counts, and publishes, at the scaled times. A server's own marker counts as it does on any file: Plex's film-rate
    markers on the 25 fps Bones files were made for the item's earlier Blu-ray files, and such a marker is dropped
    before decide ("made for an earlier file"), not by the file's frame rate."""

    DUR = 2_498_304  # Bones S07E01
    ORDER = SOURCE_ORDER
    FILM = 24000 / 1001
    FILM_ON_PAL = FILM / 25

    def _ctx(self, frame_rate, types=(MarkerType.INTRO,)):
        return DecisionContext(self.DUR, False, "medium", frozenset(types), self.ORDER, frame_rate=frame_rate)

    @staticmethod
    def _audio(start, end):
        return Candidate(MarkerType.INTRO, start, end, S.SEASON_AUDIO, 1.0, "11/12")

    @staticmethod
    def _plex(start, end):
        return Candidate(MarkerType.INTRO, start, end, S.SERVER_MARKERS, origin="plex")

    @pytest.mark.parametrize("online", [S.INTRODB, S.THEINTRODB])
    def test_film_rate_times_on_a_25_fps_file_agree_once_scaled_and_publish_scaled(self, online):
        c = [self._audio(310_000, 338_000), Candidate(MarkerType.INTRO, 324_000, 354_000, online)]
        d = decide(c, self._ctx(25.0), {})[MarkerType.INTRO]
        start, end = round(324_000 * self.FILM_ON_PAL), round(354_000 * self.FILM_ON_PAL)
        assert (start, end) == (310_729, 339_500)
        assert (d.status, d.reason) == (DecisionStatus.DECIDED, f"sources agree: {online.value}, season_audio")
        # The scaled start is the later (shorter skip); the end is season audio's, which reads this file.
        assert next(iter(d.markers), None) == Marker(MarkerType.INTRO, start, 338_000, (online.value, "season_audio"))

    @pytest.mark.parametrize("frame_rate", [24000 / 1001, 24.0], ids=["23.976", "24"])
    def test_pal_times_on_a_film_rate_file_agree_once_scaled(self, frame_rate):
        # The same show the other way round: a database entry taken from a 25 fps release, on a film-rate file.
        c = [self._audio(323_000, 352_000), Candidate(MarkerType.INTRO, 310_000, 338_000, S.INTRODB)]
        d = decide(c, self._ctx(frame_rate), {})[MarkerType.INTRO]
        scale = 25 / self.FILM
        assert (round(310_000 * scale), round(338_000 * scale)) == (323_240, 352_435)
        assert d.status is DecisionStatus.DECIDED
        # Season audio, which reads this file, sets the end; the start is the later one (IntroDB's, scaled).
        assert next(iter(d.markers), None) == Marker(MarkerType.INTRO, 323_240, 352_000, ("introdb", "season_audio"))

    @pytest.mark.parametrize("frame_rate", [24000 / 1001, 24.0, 25.0, None], ids=["23.976", "24", "25", "unknown"])
    def test_raw_times_that_agree_are_kept_even_where_the_scaled_ones_would_agree_too(self, frame_rate):
        # An early intro: 4.3 % of a 60 s end is 2.6 s, inside the 5 s tolerance either way. The raw reading agrees, so
        # it is never scaled (scaled here it would end at 62.6 s on a film-rate file: later than any source said).
        c = [Candidate(MarkerType.INTRO, 30_000, 60_000, S.INTRODB), self._audio(31_000, 61_500)]
        d = decide(c, self._ctx(frame_rate), {})[MarkerType.INTRO]
        assert (d.status, d.reason) == (DecisionStatus.DECIDED, "sources agree: introdb, season_audio")
        assert next(iter(d.markers), None) == Marker(
            MarkerType.INTRO, 31_000, 61_500, ("introdb", "season_audio")
        )  # season audio's end
        assert c[0] in decide_module._on_file_clock(c, self._ctx(frame_rate))  # read as it is

    def test_raw_times_of_a_25_fps_show_timed_at_its_own_speed_are_kept(self):
        c = [self._audio(310_000, 338_000), Candidate(MarkerType.INTRO, 311_000, 339_000, S.INTRODB)]
        d = decide(c, self._ctx(25.0), {})[MarkerType.INTRO]
        assert next(iter(d.markers), None) == Marker(MarkerType.INTRO, 311_000, 338_000, ("introdb", "season_audio"))
        assert c[1] in decide_module._on_file_clock(c, self._ctx(25.0))  # read as it is, not scaled

    @pytest.mark.parametrize("frame_rate", [None, 29.97, 30.0, 50.0], ids=["unknown-rate", "29.97", "30", "50"])
    def test_without_a_film_or_pal_rate_the_times_are_compared_as_they_are(self, frame_rate):
        # Read as they are, IntroDB's times disagree with season audio; an intro disagreement writes nothing.
        c = [self._audio(310_000, 338_000), Candidate(MarkerType.INTRO, 324_000, 354_000, S.INTRODB)]
        d = decide(c, self._ctx(frame_rate), {})[MarkerType.INTRO]
        assert (d.status, d.reason) == (
            DecisionStatus.NO_EVIDENCE,
            "sources disagree: introdb/theintrodb, season_audio",
        )
        assert (next(iter(d.markers), None), d.proposed) == (
            None,
            Marker(MarkerType.INTRO, 324_000, 354_000, ("introdb",)),
        )

    @pytest.mark.parametrize("frame_rate", [25.0, 24000 / 1001], ids=["25", "23.976"])
    def test_an_answer_that_agrees_neither_way_still_disagrees_and_proposes_its_raw_times(self, frame_rate):
        c = [self._audio(310_000, 338_000), Candidate(MarkerType.INTRO, 60_000, 90_000, S.INTRODB)]
        d = decide(c, self._ctx(frame_rate), {})[MarkerType.INTRO]
        assert (d.status, d.reason) == (
            DecisionStatus.NO_EVIDENCE,
            "sources disagree: introdb/theintrodb, season_audio",
        )
        assert (next(iter(d.markers), None), d.proposed) == (
            None,
            Marker(MarkerType.INTRO, 60_000, 90_000, ("introdb",)),
        )

    @pytest.mark.parametrize("frame_rate", [25.0, 24000 / 1001, None], ids=["25", "23.976", "unknown"])
    def test_raw_online_times_a_servers_marker_agrees_with_are_kept_whatever_the_files_own_audio_says(self, frame_rate):
        # Two agreeing sources outweigh one that disagrees, on a 25 fps file too (a marker made for an earlier file of
        # the item, as Plex's film-rate Bones markers are, never reaches decide).
        c = [self._audio(310_466, 338_206), Candidate(MarkerType.INTRO, 324_000, 354_000, S.INTRODB),
             self._plex(322_622, 354_901)]  # fmt: skip
        d = decide(c, self._ctx(frame_rate), {})[MarkerType.INTRO]
        assert (d.status, d.reason) == (DecisionStatus.DECIDED, "sources agree: introdb, server_markers")
        assert next(iter(d.markers), None) == Marker(MarkerType.INTRO, 324_000, 354_000, ("introdb", "server_markers"))

    @pytest.mark.parametrize("frame_rate", [25.0, 24000 / 1001, None], ids=["25", "23.976", "unknown"])
    def test_a_servers_marker_confirms_online_times_on_a_file_of_any_rate(self, frame_rate):
        # A native 25 fps show (UK, European, Australian TV): IntroDB and Plex's own marker agree and are both right.
        c = [Candidate(MarkerType.INTRO, 324_000, 354_000, S.INTRODB), self._plex(322_622, 354_901)]
        d = decide(c, self._ctx(frame_rate), {})[MarkerType.INTRO]
        assert (d.status, d.reason) == (DecisionStatus.DECIDED, "sources agree: introdb, server_markers")
        assert next(iter(d.markers), None) == Marker(MarkerType.INTRO, 324_000, 354_000, ("introdb", "server_markers"))

    def test_on_a_25_fps_file_a_servers_marker_the_files_own_check_agrees_with_still_counts(self):
        # A 25 fps show timed at its own speed: everything agrees, the server's marker shortens the skip as usual (its
        # later start); the end is season audio's, which reads this file.
        c = [Candidate(MarkerType.INTRO, 300_000, 330_000, S.INTRODB), self._audio(301_000, 331_000),
             self._plex(302_000, 329_500)]  # fmt: skip
        d = decide(c, self._ctx(25.0), {})[MarkerType.INTRO]
        assert next(iter(d.markers), None) == Marker(
            MarkerType.INTRO, 302_000, 331_000, ("introdb", "season_audio", "server_markers")
        )

    @pytest.mark.parametrize("frame_rate", [25.0, 24000 / 1001], ids=["25", "23.976"])
    def test_online_and_server_times_that_agree_contradict_a_chapter_at_any_rate(self, frame_rate):
        chapter = Candidate(MarkerType.INTRO, 310_000, 338_000, S.CHAPTERS, origin="Intro")
        c = [chapter, Candidate(MarkerType.INTRO, 324_000, 354_000, S.INTRODB), self._plex(322_622, 354_901)]
        d = decide(c, self._ctx(frame_rate), {})[MarkerType.INTRO]
        assert (d.status, next(iter(d.markers), None)) == (DecisionStatus.NO_EVIDENCE, None)
        assert d.proposed == Marker(MarkerType.INTRO, 310_000, 338_000, ("chapters",))
        assert d.reason == "chapters contradicted by agreeing sources: introdb, server_markers"

    def test_a_lone_online_answer_still_needs_a_check_against_the_file(self):
        c = [Candidate(MarkerType.INTRO, 324_000, 354_000, S.INTRODB)]
        d = decide(c, self._ctx(25.0), {})[MarkerType.INTRO]
        assert (d.status, next(iter(d.markers), None)) == (DecisionStatus.NO_EVIDENCE, None)
        assert d.proposed == Marker(MarkerType.INTRO, 324_000, 354_000, ("introdb",))
        assert d.reason == "only IntroDB has the intro; an online answer needs a check against the file"

    def test_skipdb_matches_the_files_own_duration_and_is_never_scaled(self):
        # Never scaled, SkipDB disagrees with season audio: an intro disagreement writes nothing.
        c = [self._audio(310_000, 338_000), Candidate(MarkerType.INTRO, 324_000, 354_000, S.SKIPDB)]
        d = decide(c, self._ctx(25.0), {})[MarkerType.INTRO]
        assert (d.status, d.reason) == (DecisionStatus.NO_EVIDENCE, "sources disagree: season_audio, skipdb")
        assert (next(iter(d.markers), None), d.proposed) == (
            None,
            Marker(MarkerType.INTRO, 324_000, 354_000, ("skipdb",)),
        )

    @pytest.mark.parametrize(
        ("copied_from", "agrees"), [("introdb", True), ("skipdb", False)], ids=["introdb-copy", "skipdb-copy"]
    )
    def test_an_importer_plugins_copy_of_introdb_is_read_like_introdb(self, copied_from, agrees):
        copy = Candidate(MarkerType.INTRO, 324_000, 354_000, S.SERVER_MARKERS_IMPORTED, origin="jf",
                         copied_from=copied_from)  # fmt: skip
        d = decide([self._audio(310_000, 338_000), copy], self._ctx(25.0), {})[MarkerType.INTRO]
        own = Marker(MarkerType.INTRO, 310_000, 338_000, ("season_audio",))
        if agrees:
            # Scaled, the copy agrees; being a server's marker it only lets season audio decide as it would alone.
            assert (d.status, next(iter(d.markers), None), d.reason) == (
                DecisionStatus.DECIDED,
                own,
                "single source (season_audio)",
            )
        else:
            # Not scaled, the copy disagrees: an intro disagreement writes nothing.
            assert (d.status, next(iter(d.markers), None), d.proposed) == (DecisionStatus.NO_EVIDENCE, None, own)
            assert d.reason == "sources disagree: season_audio, skipdb"

    def test_a_scaled_answer_agreeing_with_a_servers_own_marker_decides_like_a_raw_one_would(self):
        # The server's marker was made on this file (it sits at the file's times, not IntroDB's raw ones).
        c = [self._plex(310_000, 338_000), Candidate(MarkerType.INTRO, 324_000, 354_000, S.INTRODB)]
        d = decide(c, self._ctx(25.0), {})[MarkerType.INTRO]
        assert d.status is DecisionStatus.DECIDED
        start, end = round(324_000 * self.FILM_ON_PAL), round(354_000 * self.FILM_ON_PAL)
        assert next(iter(d.markers), None) == Marker(MarkerType.INTRO, start, end, ("introdb", "server_markers"))

    @pytest.mark.parametrize(
        ("text_at", "decided_by"),
        [(2_398_000, ("introdb", "credits_text")), (2_300_000, ("credits_text",))],
        ids=["agrees-scaled", "agrees-neither-way"],
    )
    def test_credits_timed_on_the_longer_film_release_are_read_scaled_though_raw_they_start_past_the_end(
        self, text_at, decided_by
    ):
        # The film-rate release runs 4.3 % longer: its credits at 41:40-43:24 start after this 41:38 file ends.
        # Scaled they start at 39:57.6; only when that agrees with another source do they count.
        text = Candidate(MarkerType.CREDITS, text_at, None, S.CREDITS_TEXT)
        online = Candidate(MarkerType.CREDITS, 2_500_000, 2_604_000, S.INTRODB)
        ctx = self._ctx(25.0, types=(MarkerType.CREDITS,))
        assert sanity_problem(online, ctx) == "starts past the end of the file"
        d = decide([text, online], ctx, {})[MarkerType.CREDITS]
        assert d.status is DecisionStatus.DECIDED
        assert d.markers[0].decided_by == decided_by
        expected_start = round(2_500_000 * self.FILM_ON_PAL) if "introdb" in decided_by else text_at
        assert d.markers[0].start_ms == expected_start

    def test_the_server_marker_shortening_sees_the_answers_as_read_on_the_files_clock(self):
        c = [self._audio(310_000, 338_000), Candidate(MarkerType.INTRO, 324_000, 354_000, S.INTRODB)]
        with patch.object(
            decide_module, "_shorten_to_server_markers", wraps=decide_module._shorten_to_server_markers
        ) as sh:
            decide(c, self._ctx(25.0), {})
        seen = sh.call_args.args[1]
        scaled = Candidate(MarkerType.INTRO, 310_729, 339_500, S.INTRODB)
        assert scaled in seen and c[1] not in seen


class TestListingsMovedByTheSeason:
    """Below Deck: TheIntroDB times the titles on a release without the channel's logo, 10 s earlier than this file."""

    HEARD = intro(S.SEASON_AUDIO, 93_000, 108_000)
    LISTED = intro(S.THEINTRODB, 83_000, 98_000)

    @staticmethod
    def _decide(*candidates, shift=10_000, locked=None, **kwargs):
        moved = replace(ctx("medium", **kwargs), listing_shifts_ms={S.THEINTRODB: shift})
        return decide(list(candidates), moved, locked or {})

    def test_the_listing_confirms_what_the_file_plays(self):
        d = self._decide(self.HEARD, self.LISTED)[T.INTRO]
        assert d.reason.startswith(f"{LISTING_MOVED_REASON}; sources agree")
        assert [(m.start_ms, m.end_ms) for m in d.markers] == [(93_000, 108_000)]
        assert set(d.markers[0].decided_by) == {"theintrodb", "season_audio"}

    @pytest.mark.parametrize("shifts", [{}, {S.INTRODB: 10_000}, {S.THEINTRODB: 20_000}])
    def test_only_by_a_shift_of_its_own_source_that_fits(self, shifts):
        d = decide([self.HEARD, self.LISTED], replace(ctx("medium"), listing_shifts_ms=shifts), {})[T.INTRO]
        assert d.status is DecisionStatus.NO_EVIDENCE

    def test_a_small_shift_gives_the_start_back(self):
        """Close enough to agree as they are, but the titles would start where they're listed."""
        cands = [self.HEARD, intro(S.THEINTRODB, 97_000, 112_000)]
        assert decide(cands, ctx("medium"), {})[T.INTRO].markers[0].start_ms == 97_000
        assert self._decide(*cands, shift=-4_000)[T.INTRO].markers[0].start_ms == 93_000

    def test_a_listing_another_source_has_too_stays(self):
        cands = [self.HEARD, self.LISTED, intro(S.SKIPDB, 83_000, 98_000)]
        assert self._decide(*cands) == decide(cands, ctx("medium"), {})

    def test_chapters_are_still_heard(self):
        """What the moved listing can't decide is decided as listed."""
        cands = [self.HEARD, self.LISTED, intro(S.CHAPTERS, 300_000, 330_000)]
        assert self._decide(*cands) == decide(cands, ctx("medium"), {})

    def test_what_is_decided_as_listed_comes_before_a_contradiction_settled_from_the_moved_times(self):
        server = intro(S.SERVER_MARKERS, 200_000, 230_000, "plex-1")
        cands = [self.HEARD, self.LISTED, intro(S.SKIPDB, 200_000, 230_000), server]
        d = self._decide(*cands)
        assert d == decide(cands, ctx("medium"), {})
        assert [(m.start_ms, m.end_ms) for m in d[T.INTRO].markers] == [(200_000, 230_000)]

    def test_the_moved_times_settle_a_contradiction_nothing_else_decides(self):
        cands = [
            self.HEARD,
            self.LISTED,
            intro(S.SKIPDB, 200_000, 230_000),
            intro(S.SERVER_MARKERS, 200_000, 230_000, "plex-1"),
            intro(S.INTRODB, 300_000, 330_000),
            intro(S.SERVER_MARKERS, 300_000, 330_000, "plex-2"),
        ]
        assert decide(cands, ctx("medium"), {})[T.INTRO].status is DecisionStatus.NO_EVIDENCE
        d = self._decide(*cands)[T.INTRO]
        assert [(m.start_ms, m.end_ms) for m in d.markers] == [(93_000, 108_000)]
        assert d.reason.startswith(f"{LISTING_MOVED_REASON}; sources agree")

    def test_other_types_and_locks_stay(self):
        lock = (Marker(T.INTRO, 1_000, 30_000, ("user",), locked=True),)
        listed_credits = [credits(S.THEINTRODB, DUR - 60_000), credits(S.CREDITS_TEXT, DUR - 60_000)]
        d = self._decide(self.HEARD, self.LISTED, *listed_credits, locked={T.INTRO: lock})
        assert (d[T.INTRO].markers, d[T.INTRO].reason) == (lock, "locked by user")
        assert d[T.CREDITS].markers[0].start_ms == DUR - 60_000


class TestListingShift:
    @pytest.mark.parametrize(
        ("listed", "shift"),
        [
            ((83_000, 98_000), 10_000),
            ((84_000, 97_000), 10_000),
            ((103_000, 118_000), -10_000),
            ((83_000, 94_000), None),
        ],
    )
    def test_only_titles_of_one_length_are_the_same(self, listed, shift):
        heard = intro(S.SEASON_AUDIO, 93_000, 108_000)
        assert listing_shift_ms(intro(S.INTRODB, *listed), heard, DUR) == shift


class TestFileClockMayMatter:
    """The frame rate is read for a decision only when reading an online answer on the file's clock could change it:
    the answer has a candidate of its type from another group to agree with, and doesn't agree with any as it is (a
    raw reading that agrees is kept unscaled), or its raw times fall outside the file."""

    DUR = 2_498_304  # Bones S07E01, 25 fps

    @pytest.mark.parametrize(
        ("candidates", "may_matter"),
        [
            ([Candidate(T.INTRO, 324_000, 354_000, S.INTRODB)], False),
            (
                [
                    Candidate(T.INTRO, 324_000, 354_000, S.INTRODB),
                    Candidate(T.CREDITS, 2_400_000, None, S.SEASON_AUDIO),
                ],
                False,
            ),
            (
                [
                    Candidate(T.INTRO, 324_000, 354_000, S.INTRODB),
                    Candidate(T.INTRO, 320_000, 353_000, S.THEINTRODB),
                ],
                False,
            ),
            (
                [
                    Candidate(T.INTRO, 324_000, 354_000, S.INTRODB),
                    Candidate(T.INTRO, 322_000, 352_000, S.SEASON_AUDIO),
                ],
                False,
            ),
            (
                [
                    Candidate(T.INTRO, 324_000, 354_000, S.INTRODB),
                    Candidate(T.INTRO, 310_000, 338_000, S.SEASON_AUDIO),
                ],
                True,
            ),
            (
                [
                    Candidate(T.CREDITS, 2_520_000, 2_560_000, S.INTRODB),
                    Candidate(T.CREDITS, 2_418_000, None, S.CREDITS_TEXT),
                ],
                True,
            ),
            (
                [
                    Candidate(T.CREDITS, 2_500_500, None, S.INTRODB),
                    Candidate(T.CREDITS, 2_498_000, None, S.CREDITS_TEXT),
                ],
                True,
            ),
            (
                [
                    Candidate(T.INTRO, 5_000, 35_000, S.SEASON_AUDIO),
                    Candidate(T.INTRO, 5_000, 34_000, S.CHAPTERS),
                ],
                False,
            ),
        ],
        ids=[
            "online-alone",
            "another-type-only",
            "same-group-only",
            "agrees-as-it-is",
            "disagrees-as-it-is",
            "credits-disagree",
            "starts-past-the-file",
            "no-online-answer",
        ],
    )
    def test_the_cells(self, candidates, may_matter):
        assert file_clock_may_matter(candidates, self.DUR) is may_matter


class TestTheFilesOwnIntroEnd:
    """IntroDB's and TheIntroDB's times come from another release, so when a source that reads this file agrees with
    one on an intro or recap, the agreed end is that source's. South Park S01 (held-out set): IntroDB says 0-30 s,
    season audio 0.12-33.6 s (within the 5 s tolerance), the real end is about 35.5 s; IntroDB ranked first, so 30.0
    won and cut the last 5 s of the theme short. Credits keep the source order: that edge is the start. A recap has no
    source that reads the file but chapters, and chapters decide on their own path, so it has no cell of its own."""

    SOUTH_PARK = [
        intro(S.INTRODB, 0, 30_000),
        Candidate(T.INTRO, 120, 33_600, S.SEASON_AUDIO, 1.0, "5/7"),
    ]

    @pytest.mark.parametrize("online", [S.INTRODB, S.THEINTRODB])
    def test_season_audio_supplies_the_end_it_agrees_on(self, online):
        cands = [replace(self.SOUTH_PARK[0], source=online), self.SOUTH_PARK[1]]
        d = decide(cands, ctx("medium"), {})[T.INTRO]
        assert d.status is DecisionStatus.DECIDED
        assert (d.markers[0].start_ms, d.markers[0].end_ms) == (120, 33_600)
        assert set(d.markers[0].decided_by) == {online.value, "season_audio"}

    def test_agreeing_sources_that_dont_read_the_file_keep_the_online_end(self):
        # A server's own marker never supplies an edge (rule 7), and it doesn't read this file for us either.
        cands = [intro(S.INTRODB, 0, 30_000), intro(S.SERVER_MARKERS, 0, 33_000, origin="plex-1")]
        d = decide(cands, ctx("medium"), {})[T.INTRO]
        assert (d.status, d.markers[0].end_ms) == (DecisionStatus.DECIDED, 30_000)

    def test_the_contradiction_check_reads_the_files_end_too(self):
        # Chapters say 0-35.5 s. IntroDB and season audio agree on the intro; composed with IntroDB's end (30.0) they
        # "contradicted" the chapter by 5.5 s, with season audio's (33.6) they don't.
        cands = [intro(S.CHAPTERS, 0, 35_500), *self.SOUTH_PARK]
        d = decide(cands, ctx("medium"), {})[T.INTRO]
        assert d.status is DecisionStatus.DECIDED
        assert d.markers[0].end_ms == 35_500

    def test_credits_keep_the_online_start(self):
        # Credits' checked edge is the start: the rule leaves them to the source order (IntroDB above credit text), up
        # to the second credit text can tell apart.
        cands = [credits(S.INTRODB, 1_250_000), credits(S.CREDITS_TEXT, 1_251_000)]
        d = decide(cands, ctx("medium"), {})[T.CREDITS]
        assert d.status is DecisionStatus.DECIDED
        assert d.markers[0].start_ms == 1_250_000


class TestALoneSkipDbAnswerNeverDecides:
    """SkipDB's duration match proves the file's cut, not the
    segment's edges. Westworld S04E01/E07/E08 each had a lone SkipDB intro covering 20 s of a 97 s title sequence,
    Outlander S08 (online set) four lone SkipDB intros ending 5-11 s late, Mr. Robot S04E01 (held-out) one marking
    another 24 s. A lone SkipDB answer now waits for a check against the file, as IntroDB's does."""

    WW_S04E01 = 3_249_600

    @pytest.mark.parametrize("level", ["high", "medium"])
    @pytest.mark.parametrize(
        "cand",
        [
            intro(S.SKIPDB, 563_100, 582_600),
            Candidate(T.RECAP, 20_000, 60_000, S.SKIPDB),
            credits(S.SKIPDB, 2_900_000, 3_000_000),
            Candidate(T.PREVIEW, 3_100_000, 3_140_000, S.SKIPDB),
        ],
        ids=["intro", "recap", "credits", "preview"],
    )
    def test_skipdb_alone_decides_nothing_for_every_type(self, cand, level):
        x = ctx(level, duration=self.WW_S04E01, types=(cand.type,))
        d = decide([cand], x, {})[cand.type]
        own = Marker(cand.type, cand.start_ms, cand.end_ms, ("skipdb",))
        why = f"only SkipDB has the {cand.type.value}; an online answer needs a check against the file"
        assert (d.status, next(iter(d.markers), None), d.proposed, d.reason) == (
            DecisionStatus.NO_EVIDENCE,
            None,
            own,
            why,
        )

    def test_westworld_s04e08_a_short_skipdb_intro_waits_beside_a_failing_chapter_and_a_stale_marker(self):
        chapter = Candidate(T.INTRO, 223_000, 3_454_000, S.CHAPTERS, origin="Intro")  # runs to the credits: too long
        skipdb = intro(S.SKIPDB, 214_500, 237_100)
        stale = Candidate(T.INTRO, 216_402, 315_037, S.SERVER_MARKERS, origin="plex", stale=True)
        d = decide([chapter, skipdb, stale], ctx("medium", duration=3_525_600, types=(T.INTRO,)), {})[T.INTRO]
        assert (d.status, next(iter(d.markers), None), d.reason) == (
            DecisionStatus.NO_EVIDENCE,
            None,
            "only SkipDB has the intro; an online answer needs a check against the file",
        )
        assert d.proposed == Marker(T.INTRO, 214_500, 237_100, ("skipdb",))

    def test_season_audio_that_ends_the_title_sequence_later_disagrees_with_a_short_skipdb_intro(self):
        # Westworld S04E08 once season audio has read the season: 217.8-315.9 s, the frame-checked title sequence.
        # An intro disagreement writes nothing.
        cands = [intro(S.SKIPDB, 214_500, 237_100), Candidate(T.INTRO, 217_834, 315_915, S.SEASON_AUDIO, 1.0, "1/1")]
        for order in (cands, cands[::-1]):
            d = decide(order, ctx("medium", duration=3_525_600, types=(T.INTRO,)), {})[T.INTRO]
            assert (d.status, d.reason) == (DecisionStatus.NO_EVIDENCE, "sources disagree: season_audio, skipdb")
            assert (next(iter(d.markers), None), d.proposed) == (None, Marker(T.INTRO, 214_500, 237_100, ("skipdb",)))

    def test_skipdb_agreeing_with_season_audio_decides(self):
        # Somebody Somewhere S03E06: SkipDB 66.3-76.7 s, season audio 66.1-76.9 s.
        cands = [intro(S.SKIPDB, 66_300, 76_700), Candidate(T.INTRO, 66_130, 76_904, S.SEASON_AUDIO, 1.0, "3/6")]
        for order in (cands, cands[::-1]):
            d = decide(order, ctx("medium", duration=1_721_472, types=(T.INTRO,)), {})[T.INTRO]
            assert (d.status, d.reason) == (DecisionStatus.DECIDED, "sources agree: skipdb, season_audio")
            assert next(iter(d.markers), None) == Marker(T.INTRO, 66_300, 76_700, ("skipdb", "season_audio"))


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
        x = ctx("medium", duration=duration, types=(T.CREDITS,))
        for order in (cands, cands[::-1]):
            d = decide(order, x, {})[T.CREDITS]
            assert (d.status, d.reason) == (DecisionStatus.DECIDED, "sources agree: introdb, credits_text")
            assert next(iter(d.markers), None) == Marker(T.CREDITS, introdb[0], duration, ("introdb", "credits_text"))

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
        x = ctx("medium", types=(mtype,))
        at_limit = Candidate(mtype, 1_250_000, DUR + allowed_ms, source, copied_from=copied_from)
        past_it = replace(at_limit, end_ms=DUR + allowed_ms + 1)
        assert sanity_problem(at_limit, x) is None
        assert sanity_problem(past_it, x) == "ends past the end of the file"

    def test_an_intro_is_never_allowed_past_the_end(self):
        x = ctx("medium", duration=SHORT_DUR, types=(T.INTRO,))
        assert sanity_problem(intro(S.INTRODB, 60_000, SHORT_DUR + 3_000), x) == "ends past the end of the file"

    @pytest.mark.parametrize(("past_ms", "may_matter"), [(4_000, False), (5_000, False), (5_001, True)])
    def test_the_frame_rate_is_read_only_for_an_answer_still_outside_the_file(self, past_ms, may_matter):
        cands = [credits(S.INTRODB, 1_250_000, DUR + past_ms), credits(S.CREDITS_TEXT, 1_252_000)]
        assert file_clock_may_matter(cands, DUR) is may_matter


_TEXT_WAITS = "chapters contradicted by SkipDB; waiting for credit text to check them"


def _text_wins(names):
    return "credit text and agreeing sources contradict the chapters: " + names


class TestSkipDbAgainstACreditsChapter:
    """Somebody Somewhere S03E02-E07's HMAX "Credits" chapters start
    40-70 s after the credits do; SkipDB (and Plex's marker, made for an earlier file) say so within 2 s. One source
    never overrides a chapter, but SkipDB's times are this file's (its duration matches), so its disagreement has credit
    text read the file's frames: until it answers nothing is decided for the credits; credit text agreeing with SkipDB (or
    another source, Plex's own marker included) outvotes the chapter, with credit text's start; agreeing with the
    chapter, the chapter stands."""

    DUR = 1_638_304  # Somebody Somewhere S03E05
    CHAPTER = Candidate(T.CREDITS, 1_620_243, 1_638_304, S.CHAPTERS, origin="Credits")
    SKIPDB = credits(S.SKIPDB, 1_559_200, 1_638_300)
    PLEX = credits(S.SERVER_MARKERS, 1_562_444, 1_638_272, origin="plex")

    def _decide(self, cands, order=ORDER, level="medium"):
        x = DecisionContext(self.DUR, False, level, frozenset({T.CREDITS}), order)
        results = [decide(list(p), x, {})[T.CREDITS] for p in itertools.permutations(cands)]
        assert all(r == results[0] for r in results)
        return results[0]

    @pytest.mark.parametrize("level", ["high", "medium"])
    def test_skipdb_against_the_chapter_waits_for_credit_text(self, level):
        d = self._decide([self.CHAPTER, self.SKIPDB], level=level)
        chapter = Marker(T.CREDITS, 1_620_243, 1_638_304, ("chapters",))
        assert (d.status, next(iter(d.markers), None), d.proposed, d.reason) == (
            DecisionStatus.NO_EVIDENCE,
            None,
            chapter,
            _TEXT_WAITS,
        )

    def test_credit_text_agreeing_with_skipdb_outvotes_the_chapter_with_its_own_start(self):
        d = self._decide([self.CHAPTER, self.SKIPDB, credits(S.CREDITS_TEXT, 1_560_000)])
        assert (d.status, d.reason) == (DecisionStatus.DECIDED, _text_wins("skipdb, credits_text"))
        assert next(iter(d.markers), None) == Marker(T.CREDITS, 1_560_000, 1_638_300, ("skipdb", "credits_text"))

    def test_credit_text_agreeing_with_the_chapter_keeps_it(self):
        d = self._decide([self.CHAPTER, self.SKIPDB, credits(S.CREDITS_TEXT, 1_621_000)])
        assert (d.status, d.reason) == (DecisionStatus.DECIDED, "chapters")
        assert next(iter(d.markers), None) == Marker(T.CREDITS, 1_620_243, 1_638_304, ("chapters",))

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
        assert (d.status, next(iter(d.markers), None), d.reason) == (DecisionStatus.NO_EVIDENCE, None, _TEXT_WAITS)

    def test_a_marker_made_for_an_earlier_file_confirms_nothing_either_way(self):
        stale = replace(self.PLEX, stale=True)
        waiting = self._decide([self.CHAPTER, self.SKIPDB, stale])
        assert (waiting.status, next(iter(waiting.markers), None), waiting.reason) == (
            DecisionStatus.NO_EVIDENCE,
            None,
            _TEXT_WAITS,
        )
        d = self._decide([self.CHAPTER, self.SKIPDB, stale, credits(S.CREDITS_TEXT, 1_560_000)])
        assert next(iter(d.markers), None) == Marker(T.CREDITS, 1_560_000, 1_638_300, ("skipdb", "credits_text"))

    def test_a_fresh_server_marker_and_skipdb_still_contradict_the_chapter_until_credit_text_reads(self):
        d = self._decide([self.CHAPTER, self.SKIPDB, self.PLEX])
        assert (d.status, next(iter(d.markers), None), d.reason) == (
            DecisionStatus.NO_EVIDENCE,
            None,
            "chapters contradicted by agreeing sources: skipdb, server_markers",
        )
        assert d.proposed == Marker(T.CREDITS, 1_620_243, 1_638_304, ("chapters",))

    def test_credit_text_joining_skipdb_and_a_server_marker_decides_with_the_text_start(self):
        # Source order would give SkipDB's start (1559.2 s); the file's own frames say 1565.0 s.
        d = self._decide([self.CHAPTER, self.SKIPDB, self.PLEX, credits(S.CREDITS_TEXT, 1_565_000)])
        assert (d.status, d.reason) == (DecisionStatus.DECIDED, _text_wins("skipdb, credits_text, server_markers"))
        assert next(iter(d.markers), None) == Marker(
            T.CREDITS, 1_565_000, 1_638_272, ("skipdb", "credits_text", "server_markers")
        )

    def test_credit_text_agreeing_with_plexs_own_marker_outvotes_the_chapter(self):
        d = self._decide([self.CHAPTER, self.PLEX, credits(S.CREDITS_TEXT, 1_560_000)])
        assert (d.status, d.reason) == (DecisionStatus.DECIDED, _text_wins("credits_text, server_markers"))
        assert (d.markers[0].start_ms, set(d.markers[0].decided_by)) == (1_560_000, {"credits_text", "server_markers"})

    def test_an_intro_chapter_skipdb_contradicts_still_decides(self):
        cands = [intro(S.CHAPTERS, 60_000, 90_000), intro(S.SKIPDB, 150_000, 200_000)]
        d = decide(cands, ctx("medium", types=(T.INTRO,)), {})[T.INTRO]
        assert (d.status, d.reason) == (DecisionStatus.DECIDED, "chapters")


class TestAnotherReleasesIntroBesideSeasonAudio:
    """Westworld S03E03-E08's IntroDB intros have season audio's
    length (within 5 s) but sit 50-80 s earlier: a release without the episode's recap. An IntroDB or TheIntroDB intro
    (or an importer plugin's copy of one) agreeing with no other source, with season audio's length and a start more
    than 15 s from it, both at least 30 s long or the show's name on screen in season audio's, is that intro on another
    release's clock and is left out, so season audio decides as it would alone. A few seconds' shift is two answers disagreeing about one segment's edges
    (Daredevil S03, Invasion S03: season audio wrong), and a short one matches by chance (The Big Door Prize's 16 s
    card)."""

    WW_S03E03 = 3_573_574
    DISAGREE = "sources disagree: introdb/theintrodb, season_audio"

    @staticmethod
    def _audio(start, end, source=S.SEASON_AUDIO):
        return Candidate(T.INTRO, start, end, source, 1.0, "5/5")

    def _decide(self, cands, duration=DUR):
        x = ctx("medium", duration=duration, types=(T.INTRO,))
        results = [decide(list(p), x, {})[T.INTRO] for p in itertools.permutations(cands)]
        assert all(r == results[0] for r in results)
        return results[0]

    def test_westworld_s03e03_season_audio_decides(self):
        d = self._decide([intro(S.INTRODB, 243_000, 341_000), self._audio(293_253, 390_838)], self.WW_S03E03)
        assert (d.status, d.reason) == (DecisionStatus.DECIDED, "single source (season_audio)")
        assert next(iter(d.markers), None) == Marker(T.INTRO, 293_253, 390_838, ("season_audio",))

    def test_westworld_s03e07_five_seconds_longer_leaves_the_part_they_share(self):
        d = self._decide([intro(S.INTRODB, 232_000, 334_000), self._audio(288_051, 385_018)], 3_617_638)
        assert d.markers == (Marker(T.INTRO, 288_051, 334_000, ("introdb", "season_audio")),)
        assert d.reason.startswith(SHARED_PART_REASON)

    DISAGREEING = (intro(S.INTRODB, 285_000, 345_000), Candidate(T.INTRO, 300_000, 360_000, S.SEASON_AUDIO, 1.0, "5/5"))

    @pytest.mark.parametrize("server", [(150_000, 210_000), (5_000, 65_000)])
    def test_a_servers_own_intro_elsewhere_stays_instead_of_the_part_they_share(self, server):
        assert self._decide(self.DISAGREEING).reason.startswith(SHARED_PART_REASON)

        d = self._decide([*self.DISAGREEING, intro(S.SERVER_MARKERS, *server)])

        # Nothing is written, so the server keeps its own intro.
        assert (d.status, d.markers) == (DecisionStatus.NO_EVIDENCE, ())

    def test_a_server_intro_the_sanity_checks_reject_doesnt_hold_the_shared_part_back(self):
        late = intro(S.SERVER_MARKERS, 600_000, 660_000)  # past 35% of the file with nothing to back it

        d = self._decide([*self.DISAGREEING, late])

        assert d.markers == (Marker(T.INTRO, 300_000, 345_000, ("introdb", "season_audio")),)

    @pytest.mark.parametrize(
        ("online", "left_out"),
        [
            ((240_000, 305_000), True),  # 5 s longer
            ((240_000, 305_001), False),  # 5.001 s longer
            ((240_000, 295_000), True),  # 5 s shorter
            ((284_999, 344_999), True),  # starts 15.001 s earlier
            ((285_000, 345_000), False),  # starts 15 s earlier: the same segment's edges disagree
            ((375_001, 435_001), True),  # starts 75 s later
        ],
    )
    def test_the_length_and_shift_bounds(self, online, left_out):
        # Left out, season audio decides alone; kept, the two disagree and only 20 s they share decides.
        d = self._decide([intro(S.INTRODB, *online), self._audio(300_000, 360_000)])
        own = Marker(T.INTRO, 300_000, 360_000, ("season_audio",))
        if left_out:
            assert (d.status, next(iter(d.markers), None), d.reason) == (
                DecisionStatus.DECIDED,
                own,
                "single source (season_audio)",
            )
        elif (shared := min(online[1], 360_000) - 300_000) >= 20_000:
            assert d.markers == (Marker(T.INTRO, 300_000, 300_000 + shared, ("introdb", "season_audio")),)
            assert d.reason.startswith(SHARED_PART_REASON)
        else:
            assert (d.status, next(iter(d.markers), None), d.reason) == (
                DecisionStatus.NO_EVIDENCE,
                None,
                self.DISAGREE,
            )
            assert d.proposed == Marker(T.INTRO, *online, ("introdb",))

    @pytest.mark.parametrize(("length", "left_out"), [(29_999, False), (30_000, True)])
    def test_both_must_be_at_least_30_seconds_long(self, length, left_out):
        d = self._decide([intro(S.INTRODB, 250_000, 250_000 + length), self._audio(300_000, 300_000 + length)])
        own = Marker(T.INTRO, 300_000, 300_000 + length, ("season_audio",))
        if left_out:
            assert (d.status, next(iter(d.markers), None), d.reason) == (
                DecisionStatus.DECIDED,
                own,
                "single source (season_audio)",
            )
        else:
            assert (d.status, next(iter(d.markers), None), d.reason) == (
                DecisionStatus.NO_EVIDENCE,
                None,
                self.DISAGREE,
            )

    @pytest.mark.parametrize("shows_name", [True, False, None])
    @pytest.mark.parametrize(
        ("listed", "heard"),
        [((29_850, 49_660), (0, 20_805)), ((17_090, 36_900), (124, 18_576))],
        ids=["top-gear-s04e04", "top-gear-s04e05"],
    )
    def test_a_shorter_one_counts_when_the_shows_name_is_on_screen_in_season_audios(self, listed, heard, shows_name):
        d = self._decide([intro(S.INTRODB, *listed), replace(self._audio(*heard), shows_name=shows_name)])
        assert [(m.start_ms, m.end_ms, m.decided_by) for m in d.markers] == (
            [(*heard, ("season_audio",))] if shows_name else []
        )

    @pytest.mark.parametrize(
        ("source", "copied_from", "left_out"),
        [
            (S.INTRODB, "", True),
            (S.THEINTRODB, "", True),
            (S.SERVER_MARKERS_IMPORTED, "introdb", True),
            (S.SKIPDB, "", False),
            (S.SERVER_MARKERS_IMPORTED, "skipdb", False),
        ],
        ids=["introdb", "theintrodb", "introdb-copy", "skipdb", "skipdb-copy"],
    )
    def test_only_answers_timed_on_any_release_are_read_this_way(self, source, copied_from, left_out):
        other = Candidate(T.INTRO, 243_000, 341_000, source, origin="x", copied_from=copied_from)
        d = self._decide([other, self._audio(293_253, 390_838)], self.WW_S03E03)
        own = Marker(T.INTRO, 293_253, 390_838, ("season_audio",))
        if left_out:
            assert (d.status, next(iter(d.markers), None), d.reason) == (
                DecisionStatus.DECIDED,
                own,
                "single source (season_audio)",
            )
        else:  # a SkipDB answer is timed on this file: it disagrees, so only the part they share counts
            (marker,) = d.markers
            assert (marker.start_ms, marker.end_ms) == (293_253, 341_000)
            assert set(marker.decided_by) == {source.value, "season_audio"}
            assert d.reason.startswith(SHARED_PART_REASON)

    def test_an_answer_another_source_agrees_with_is_kept(self):
        plex = intro(S.SERVER_MARKERS, 243_500, 340_000, "plex")
        d = self._decide([intro(S.INTRODB, 243_000, 341_000), plex, self._audio(293_253, 390_838)], self.WW_S03E03)
        assert (d.status, d.reason) == (DecisionStatus.DECIDED, "sources agree: introdb, server_markers")

    def test_the_previous_seasons_audio_is_no_such_check(self):
        # The hint never decides alone, so the disagreement leaves the intro undecided.
        cands = [intro(S.INTRODB, 243_000, 341_000), self._audio(293_253, 390_838, S.SEASON_AUDIO_PREVIOUS)]
        d = self._decide(cands, self.WW_S03E03)
        assert (d.status, next(iter(d.markers), None), d.reason) == (DecisionStatus.NO_EVIDENCE, None, self.DISAGREE)
        assert d.proposed == Marker(T.INTRO, 243_000, 341_000, ("introdb",))


class TestKeepPublishedThroughARuleChange:
    """``keep_published``: a marker published before a rule change stays where today's rules would leave its type
    without a marker, while an answer it rests on still agrees and nothing newer disagrees."""

    INTRO = Marker(T.INTRO, 60_000, 90_000, ("skipdb",))
    CREDITS = Marker(T.CREDITS, 1_250_000, DUR, ("skipdb",))
    UNDECIDED = TypeDecision(T.INTRO, DecisionStatus.NO_EVIDENCE, (), None, "SkipDB alone: needs a check")

    def _keep(self, decision, published, candidates, changed=()):
        return decide_module.keep_published(
            decision, published, candidates=candidates, changed=changed, duration_ms=DUR
        )

    def test_kept_where_todays_rules_leave_the_type_undecided(self):
        decision = TypeDecision(T.INTRO, DecisionStatus.NO_EVIDENCE, (), None, "why today")
        kept = self._keep(decision, self.INTRO, [Candidate(T.INTRO, 60_000, 90_000, S.SKIPDB)])
        assert (kept.status, next(iter(kept.markers), None), kept.proposed) == (
            DecisionStatus.DECIDED,
            self.INTRO,
            None,
        )
        assert kept.reason == "kept: published before a rule change; today's rules: why today"
        assert decide_module.kept_before_rule_change(kept.reason)

    def test_a_marker_a_former_review_cell_published_is_kept_through_the_rule_change(self):
        # A lone SkipDB intro, once "Needs review", now decides nothing; the marker it published before stays while
        # SkipDB's answer still agrees with it and nothing newer disagrees.
        skipdb = Candidate(T.INTRO, 60_000, 90_000, S.SKIPDB)
        today = decide([skipdb], ctx("medium"), {})[T.INTRO]
        assert (today.status, next(iter(today.markers), None)) == (DecisionStatus.NO_EVIDENCE, None)
        assert today.reason == "only SkipDB has the intro; an online answer needs a check against the file"
        kept = self._keep(today, self.INTRO, [skipdb])
        assert kept.status is DecisionStatus.DECIDED
        assert (kept.markers[0].start_ms, kept.markers[0].end_ms, kept.markers[0].decided_by) == (
            60_000,
            90_000,
            ("skipdb",),
        )
        assert kept.proposed is None
        assert kept.reason.startswith(decide_module.KEPT_BEFORE_RULE_CHANGE)
        assert kept.reason.endswith(f"; today's rules: {today.reason}")

    @pytest.mark.parametrize("status", [DecisionStatus.DECIDED, DecisionStatus.DISABLED], ids=["decided", "off"])
    def test_todays_decided_or_disabled_type_wins(self, status):
        other = Marker(T.INTRO, 10_000, 40_000, ("chapters",)) if status is DecisionStatus.DECIDED else None
        decision = TypeDecision(T.INTRO, status, ((other,) if other is not None else ()), None, "today")
        assert self._keep(decision, self.INTRO, [Candidate(T.INTRO, 60_000, 90_000, S.SKIPDB)]) is decision

    @pytest.mark.parametrize(
        ("end_ms", "kept"), [(95_000, True), (95_001, False), (85_000, True), (84_999, False)], ids=str
    )
    def test_an_intros_answer_agrees_within_5_s_of_its_end(self, end_ms, kept):
        out = self._keep(self.UNDECIDED, self.INTRO, [Candidate(T.INTRO, 60_000, end_ms, S.SKIPDB)])
        assert (out.status is DecisionStatus.DECIDED) is kept

    @pytest.mark.parametrize(("start_ms", "kept"), [(1_260_000, True), (1_260_001, False)], ids=str)
    def test_a_credits_answer_agrees_within_10_s_of_its_start(self, start_ms, kept):
        undecided = TypeDecision(T.CREDITS, DecisionStatus.NO_EVIDENCE, (), None, "why")
        out = self._keep(undecided, self.CREDITS, [Candidate(T.CREDITS, start_ms, None, S.SKIPDB)])
        assert (out.status is DecisionStatus.DECIDED) is kept

    def test_an_agreeing_answer_from_a_source_it_wasnt_decided_by_doesnt_hold_it(self):
        out = self._keep(self.UNDECIDED, self.INTRO, [Candidate(T.INTRO, 60_000, 90_000, S.THEINTRODB)])
        assert out is self.UNDECIDED

    def test_nothing_left_of_its_source_doesnt_hold_it(self):
        assert self._keep(self.UNDECIDED, self.INTRO, []) is self.UNDECIDED

    def test_a_new_or_changed_disagreeing_answer_replaces_it_and_an_agreeing_one_doesnt(self):
        own = Candidate(T.INTRO, 60_000, 90_000, S.SKIPDB)
        agreeing = Candidate(T.INTRO, 61_000, 92_000, S.THEINTRODB)
        disagreeing = Candidate(T.INTRO, 200_000, 230_000, S.THEINTRODB)
        assert self._keep(self.UNDECIDED, self.INTRO, [own, agreeing], [agreeing]).status is DecisionStatus.DECIDED
        assert self._keep(self.UNDECIDED, self.INTRO, [own, disagreeing], [disagreeing]) is self.UNDECIDED

    def test_a_marker_carried_over_from_a_replaced_file_rests_on_no_source_and_isnt_kept(self):
        carried = Marker(T.INTRO, 60_000, 90_000, ("carried_over",))
        assert self._keep(self.UNDECIDED, carried, [Candidate(T.INTRO, 60_000, 90_000, S.SKIPDB)]) is self.UNDECIDED

    # A lone online answer was kept for installs with nothing that reads the file to check it.
    @pytest.mark.parametrize(
        ("read_by", "candidates", "kept"),
        [
            ((), [], True),  # nothing read the file: kept, as before
            ((S.SEASON_AUDIO,), [], False),  # season audio read it and found nothing (Somebody Somewhere S03E07)
            ((S.SEASON_AUDIO,), [Candidate(T.INTRO, 61_000, 91_000, S.SEASON_AUDIO)], True),  # and agrees
            ((S.SEASON_AUDIO,), [Candidate(T.INTRO, 61_000, 91_000, S.SEASON_AUDIO_PREVIOUS)], True),  # its hint agrees
            ((S.SEASON_AUDIO,), [Candidate(T.INTRO, 5_000, 36_000, S.SEASON_AUDIO)], False),  # and disagrees
            ((), [Candidate(T.INTRO, 5_000, 36_000, S.SEASON_AUDIO)], False),  # a disagreeing answer, stored before
            ((), [Candidate(T.INTRO, 5_000, 36_000, S.CHAPTERS)], False),  # a chapter that disagrees
            ((), [Candidate(T.INTRO, 5_000, 36_000, S.THEINTRODB)], True),  # an online answer is no check of the file
        ],
        ids=[
            "unread",
            "read-nothing",
            "read-agrees",
            "hint-agrees",
            "read-disagrees",
            "stored-disagrees",
            "chapter-disagrees",
            "online-disagrees",
        ],  # fmt: skip
    )
    def test_a_lone_online_answer_goes_once_the_file_is_read_without_agreeing(self, read_by, candidates, kept):
        own = Candidate(T.INTRO, 60_000, 90_000, S.SKIPDB)
        out = decide_module.keep_published(
            self.UNDECIDED, self.INTRO, candidates=[own, *candidates], changed=(), duration_ms=DUR, read_by=read_by
        )
        assert (out.status is DecisionStatus.DECIDED) is kept

    def test_a_marker_a_source_that_reads_the_file_decided_is_kept_whatever_the_detectors_read(self):
        # Only markers resting on sources that never decide alone lose the keep this way.
        published = Marker(T.INTRO, 60_000, 90_000, ("chapters",))
        out = decide_module.keep_published(
            self.UNDECIDED,
            published,
            candidates=[Candidate(T.INTRO, 60_000, 90_000, S.CHAPTERS)],
            changed=(),
            duration_ms=DUR,
            read_by=(S.SEASON_AUDIO,),
        )
        assert out.status is DecisionStatus.DECIDED


class TestSeasonAudioChecksAnIntroChapter:
    """Rule 3 (Spring of the Blade S01E14: an "Intro" chapter 0-134 s, IntroDB 0-103 s, the opening
    ending at 106 s): an online answer ending inside an intro chapter has season audio read the file, and season audio
    agreeing with it ends the intro there."""

    CHAPTER = intro(S.CHAPTERS, 0, 134_000, "Intro")

    def test_an_online_answer_ending_inside_the_chapter_waits_for_season_audio(self):
        d = decide([self.CHAPTER, intro(S.INTRODB, 0, 103_000)], ctx("medium"), {})[T.INTRO]
        assert (d.status, next(iter(d.markers), None), d.reason) == (
            DecisionStatus.NO_EVIDENCE,
            None,
            decide_module.AUDIO_CHECKS_CHAPTER_REASON,
        )
        assert d.proposed == Marker(T.INTRO, 0, 134_000, ("chapters",))

    def test_without_season_audio_to_ask_the_chapter_decides_as_before(self):
        # The pipeline leaves season audio out of the order once it has read the file and found nothing, can't run
        # here, or failed to read the file (``LocalDetectorSpec.failed_here``); one source never overrides a chapter.
        order = tuple(s for s in ORDER if s != "season_audio")
        d = decide([self.CHAPTER, intro(S.INTRODB, 0, 103_000)], ctx("medium", order=order), {})[T.INTRO]
        assert (d.status, next(iter(d.markers), None)) == (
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
        d = decide([self.CHAPTER, online], ctx("medium"), {})[T.INTRO]
        assert (d.reason == decide_module.AUDIO_CHECKS_CHAPTER_REASON) is waits

    def test_an_online_answer_ending_before_the_chapter_starts_is_another_segment(self):
        chapter = intro(S.CHAPTERS, 159_500, 196_500, "Intro")
        d = decide([chapter, intro(S.INTRODB, 0, 15_000)], ctx("medium"), {})[T.INTRO]
        assert (d.status, d.markers[0].start_ms) == (DecisionStatus.DECIDED, 159_500)

    def test_season_audio_agreeing_with_the_online_answer_ends_the_intro_there(self):
        cands = [self.CHAPTER, intro(S.INTRODB, 0, 103_000), intro(S.SEASON_AUDIO, 0, 104_211)]
        d = decide(cands, ctx("medium"), {})[T.INTRO]
        assert d.status is DecisionStatus.DECIDED
        assert next(iter(d.markers), None) == Marker(T.INTRO, 0, 104_211, ("introdb", "season_audio"))
        assert d.reason == decide_module.AUDIO_OVER_CHAPTER_REASON + "introdb, season_audio"

    def test_season_audio_agreeing_with_the_chapter_keeps_it(self):
        cands = [self.CHAPTER, intro(S.INTRODB, 0, 103_000), intro(S.SEASON_AUDIO, 5_000, 132_000)]
        d = decide(cands, ctx("medium"), {})[T.INTRO]
        assert (d.status, d.markers[0].end_ms) == (DecisionStatus.DECIDED, 134_000)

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
            d = decide(order, ctx("medium", duration=2_867_000), {})[T.INTRO]
            assert d.status is DecisionStatus.DECIDED
            assert d.markers == (
                Marker(T.INTRO, 200_600, 310_000, ("theintrodb", "introdb", "skipdb", "season_audio")),
            )
            assert d.reason == decide_module.AUDIO_OVER_CHAPTER_REASON + "theintrodb, introdb, skipdb, season_audio"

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
        d = decide(cands, ctx("medium"), {})[T.INTRO]
        assert d.status is DecisionStatus.DECIDED
        assert d.reason.startswith(decide_module.AUDIO_OVER_CHAPTER_REASON)
        assert d.markers[0].start_ms == 121_000
        assert d.markers[0].end_ms == (201_000 if online is S.SKIPDB else 200_000)
        assert set(d.markers[0].decided_by) == {online.value, "season_audio"}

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
        d = decide([intro(S.CHAPTERS, 65_000, 72_000), *agreeing], ctx("medium"), {})[T.INTRO]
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
        d = decide(cands, ctx("medium"), {})[T.INTRO]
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
        d = decide(cands, ctx("medium"), {})[T.INTRO]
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
            d = decide(order, ctx("medium"), {})[T.INTRO]
            if kept:
                assert d.status is DecisionStatus.DECIDED
                assert d.markers == (Marker(T.INTRO, 151_000, 257_000, ("chapters", "season_audio")),)
                assert d.reason == (
                    "chapters, season audio agrees; chapters contradicted by agreeing sources: introdb, skipdb"
                )
            else:
                # Season audio agrees with neither side: only the part all of them share.
                by = ("chapters", "introdb", "skipdb", "season_audio")
                assert d.markers == (Marker(T.INTRO, 153_000, min(257_000, audio_end), by),)
                assert d.reason.startswith(SHARED_PART_REASON)

    def test_season_audio_keeps_the_chapter_when_the_contradicting_pair_hides_behind_a_bridge(self):
        # TheIntroDB agrees with the chapter and with SkipDB, so its cluster doesn't contradict the chapter; SkipDB and
        # the imported IntroDB answer still agree with each other beyond it.
        cands = [
            intro(S.CHAPTERS, 10_000, 100_000),
            intro(S.SEASON_AUDIO, 10_000, 98_000, "8/9"),
            intro(S.THEINTRODB, 10_000, 105_000),
            intro(S.SKIPDB, 10_000, 106_000),
            intro(S.INTRODB, 10_000, 107_000),
        ]
        d = decide(cands, ctx("medium"), {})[T.INTRO]
        assert d.status is DecisionStatus.DECIDED
        assert d.markers[0].end_ms == 100_000

    def test_the_previous_seasons_audio_doesnt_keep_a_contradicted_chapter(self):
        cands = [
            intro(S.CHAPTERS, 11_000, 37_000),
            intro(S.SEASON_AUDIO_PREVIOUS, 12_000, 38_000),
            intro(S.THEINTRODB, 127_000, 157_000),
            intro(S.SKIPDB, 128_000, 158_000),
        ]
        d = decide(cands, ctx("medium"), {})[T.INTRO]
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
        d = decide(cands, ctx("medium"), {})[T.INTRO]
        assert d.status is DecisionStatus.DECIDED
        assert d.markers[0].end_ms == expected


class TestAPartialSeasonMatchDoesntSetTheStart:
    """Rule 4 (Game of Thrones S03E04/E09: the season split over three disks, two episodes matched
    with each other alone at 63-112 s of a 5-112 s title sequence IntroDB had right)."""

    @pytest.mark.parametrize(
        ("label", "audio_start", "start", "decided_by"),
        [
            ("1/1", 63_406, 6_000, ("introdb", "season_audio")),
            ("1/2", 63_406, 6_000, ("introdb", "season_audio")),
            ("2/4", 63_406, 63_406, ("introdb", "season_audio")),  # more episodes share it: the opening's start
            ("1/1", 21_000, 21_000, ("introdb", "season_audio")),  # 15 s after: an ordinary disagreement on the start
            ("1/1", 21_001, 6_000, ("introdb", "season_audio")),
        ],
        ids=["one-of-one", "one-of-two", "two-of-four", "15-s", "15.001-s"],
    )
    def test_season_audio_one_other_episode_supports_leaves_an_earlier_agreeing_start(
        self, label, audio_start, start, decided_by
    ):
        cands = [intro(S.INTRODB, 6_000, 113_000), intro(S.SEASON_AUDIO, audio_start, 112_075, label)]
        d = decide(cands, ctx("medium"), {})[T.INTRO]
        assert d.status is DecisionStatus.DECIDED
        assert next(iter(d.markers), None) == Marker(T.INTRO, start, 112_075, decided_by)

    def test_a_servers_marker_starting_earlier_never_moves_it(self):
        cands = [
            intro(S.SKIPDB, 60_000, 113_000),
            intro(S.SEASON_AUDIO, 63_406, 112_075, "1/1"),
            intro(S.SERVER_MARKERS, 6_000, 112_500, "plex-1"),
        ]
        d = decide(cands, ctx("medium"), {})[T.INTRO]
        assert d.markers[0].start_ms == 63_406  # SkipDB starts only 3.4 s earlier; the server's marker never counts


class TestSupportOfASeasonAudioAnswer:
    """How many other episodes share the sound, which season audio writes into the answer's label."""

    @pytest.mark.parametrize(
        ("label", "support"),
        [("8/9", 8), ("1/1", 1), ("12/23", 12), ("", 0), ("3", 0), ("Title Sequence", 0), ("a/b", 0)],
    )
    def test_it_is_read_from_the_label_and_0_without_one(self, label, support):
        assert support_of(intro(S.SEASON_AUDIO, 60_000, 90_000, label)) == support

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


class TestAgreeingSourcesContradictAChapter:
    """Issue #629: a file whose sources contradict its chapter gets the answer a read of the file settles, else what
    the sources have in common."""

    def _credits(self, cands, x=None):
        d = decide(cands, x or ctx("medium"), {})[T.CREDITS]
        assert decide(cands[::-1], x or ctx("medium"), {})[T.CREDITS] == d
        return d

    def _intro(self, cands, x=None):
        d = decide(cands, x or ctx("medium"), {})[T.INTRO]
        assert decide(cands[::-1], x or ctx("medium"), {})[T.INTRO] == d
        return d

    def test_online_answers_agreeing_with_each_other_do_not_outvote_credit_text(self):
        # Family Guy S10E09: credit text and TheIntroDB agree; SkipDB agrees only with TheIntroDB.
        cands = [
            credits(S.CHAPTERS, 1_283_000, 1_293_200),
            credits(S.CREDITS_TEXT, 1_256_000),
            credits(S.THEINTRODB, 1_255_800),
            credits(S.SKIPDB, 1_245_900, 1_293_200),
        ]
        d = self._credits(cands)
        assert (d.status, d.markers[0].start_ms) == (DecisionStatus.DECIDED, 1_256_000)
        assert d.reason.startswith(TEXT_OVER_CHAPTER_REASON)

    def test_credit_text_agreeing_with_a_chapter_backs_it_against_an_agreeing_pair(self):
        # Suits S02E04: the chapter decided alone, credit text agrees, IntroDB and SkipDB start 12 s later.
        cands = [
            credits(S.CHAPTERS, 1_260_000, DUR),
            credits(S.CREDITS_TEXT, 1_263_000),
            credits(S.INTRODB, 1_272_000, 1_310_000),
            credits(S.SKIPDB, 1_272_000, 1_310_000),
        ]
        d = self._credits(cands)
        assert d.markers == (Marker(T.CREDITS, 1_260_000, DUR, ("chapters", "credits_text")),)
        assert d.reason == (
            "chapters, credit text agrees; agreeing sources contradict the result: IntroDB/TheIntroDB, SkipDB"
        )

    def test_a_chapter_season_audio_agrees_with_keeps_its_end_against_a_shorter_agreeing_answer(self):
        # Season audio and SkipDB end 4 s before each other and the chapter; IntroDB and the server end 60 s before them.
        # The chapter was kept before: nothing here may shorten it.
        cands = [
            intro(S.CHAPTERS, 30_000, 130_000),
            intro(S.SEASON_AUDIO, 30_000, 126_000),
            intro(S.SKIPDB, 30_000, 122_000),
            intro(S.INTRODB, 30_000, 70_000),
            intro(S.SERVER_MARKERS, 30_000, 70_000, "plex-1"),
        ]
        d = self._intro(cands)
        assert d.markers == (Marker(T.INTRO, 30_000, 130_000, ("chapters", "season_audio")),)

    def test_a_confirmed_short_opening_comes_before_another_chapter(self):
        cands = [
            intro(S.CHAPTERS, 0, 15_000),
            intro(S.CHAPTERS, 60_000, 100_000),
            intro(S.SEASON_AUDIO, 0, 15_000, "7/7"),
            intro(S.INTRODB, 60_000, 100_000),
            intro(S.SKIPDB, 60_000, 100_000),
        ]
        x = ctx(publish_when="medium")
        assert [m.end_ms for m in decide(cands, x, {})[T.INTRO].markers] == [100_000]
        d = decide(cands, replace(x, opening_plays_later=True), {})[T.INTRO]
        assert [(m.start_ms, m.end_ms) for m in d.markers] == [(0, 15_000)]

    def test_an_intro_settled_here_never_takes_a_decided_recap_away(self):
        intros = [
            intro(S.CHAPTERS, 0, 45_000),
            intro(S.CHAPTERS, 45_500, 90_500),
            intro(S.SKIPDB, 60_000, 90_000),
        ]
        recap = Candidate(T.RECAP, 30_000, 53_000, S.CHAPTERS)
        x = replace(ctx("medium"), enabled_types=frozenset(T))
        assert decide(intros, x, {})[T.INTRO].status is DecisionStatus.DECIDED
        out = decide([*intros, recap], x, {})
        assert out[T.RECAP].markers == (Marker(T.RECAP, 30_000, 53_000, ("chapters",)),)
        assert out[T.INTRO].status is DecisionStatus.NO_EVIDENCE

    def test_credits_settled_here_never_take_a_decided_preview_away(self):
        cands = [
            credits(S.CHAPTERS, 1_290_000, DUR),
            credits(S.INTRODB, 1_240_000),
            credits(S.SKIPDB, 1_240_000),
        ]
        preview = Candidate(T.PREVIEW, 1_295_000, DUR, S.CHAPTERS)
        x = replace(ctx("medium"), enabled_types=frozenset(T))
        assert decide(cands, x, {})[T.CREDITS].status is DecisionStatus.DECIDED
        out = decide([*cands, preview], x, {})
        assert out[T.PREVIEW].status is DecisionStatus.DECIDED
        assert out[T.CREDITS].status is DecisionStatus.NO_EVIDENCE

    @pytest.mark.parametrize(("gap", "joined"), [(0, True), (1_000, True), (1_001, False)])
    def test_credits_chapters_that_touch_are_one_roll(self, gap, joined):
        # Little Miss Sunshine: "Credits" then "End Credits"; Plex starts in the first and runs to the end.
        cands = [
            credits(S.CHAPTERS, 1_200_000, 1_216_000),
            credits(S.CHAPTERS, 1_216_000 + gap, 1_320_000),
            credits(S.SERVER_MARKERS, 1_202_000, None, "plex-1"),
        ]
        end = 1_320_000 if joined else 1_216_000
        assert self._credits(cands).markers == (Marker(T.CREDITS, 1_200_000, end, ("chapters",)),)

    def test_a_touching_chapter_the_agreeing_source_ends_before_is_left_out(self):
        # Tomo-chan S01E03: the last "Credits" chapter is the scene after them.
        cands = [
            credits(S.CHAPTERS, 1_200_000, 1_260_000),
            credits(S.CHAPTERS, 1_260_000, 1_321_000),
            credits(S.THEINTRODB, 1_199_500, 1_260_000),
        ]
        assert self._credits(cands).markers == (Marker(T.CREDITS, 1_200_000, 1_260_000, ("chapters",)),)

    def test_intro_chapters_that_touch_are_one_opening(self):
        # The Peripheral S01E03.
        cands = [
            intro(S.CHAPTERS, 311_000, 387_000),
            intro(S.CHAPTERS, 387_000, 407_000),
            intro(S.SERVER_MARKERS, 310_500, 405_200, "plex-1"),
        ]
        assert self._intro(cands).markers == (Marker(T.INTRO, 311_000, 407_000, ("chapters",)),)

    def test_of_two_chapters_that_touch_the_one_that_adds_least_is_joined(self):
        cands = [
            intro(S.CHAPTERS, 0, 20_000),
            intro(S.CHAPTERS, 40_000, 60_000),
            intro(S.CHAPTERS, 50_000, 60_000),
            intro(S.CHAPTERS, 60_000, 100_000),
            intro(S.SKIPDB, 41_000, 100_000),
        ]
        assert self._intro(cands).markers == (Marker(T.INTRO, 50_000, 100_000, ("chapters",)),)

    def test_a_touching_chapter_that_would_make_the_intro_too_long_is_left_out(self):
        cands = [
            intro(S.CHAPTERS, 0, 5_000),
            intro(S.CHAPTERS, 10_000, 200_000),
            intro(S.CHAPTERS, 200_000, 320_000),
            intro(S.SKIPDB, 15_000, 315_000),
            intro(S.INTRODB, 15_000, 315_000),
        ]
        assert [(m.start_ms, m.end_ms) for m in self._intro(cands).markers] == [(200_000, 320_000)]

    def test_a_chapter_credit_text_read_as_story_is_no_side(self):
        cands = [
            credits(S.CHAPTERS, 1_270_000, 1_300_000),
            credits(S.CHAPTERS, 1_200_000, 1_215_000),
            chapter_over_story(1_270_000, DUR),
            credits(S.THEINTRODB, 1_230_000),
            credits(S.SKIPDB, 1_230_000),
        ]
        assert [m.start_ms for m in self._credits(cands).markers] == [1_230_000]

    def test_a_file_the_first_chapter_already_decided_keeps_it(self):
        # Panchayat S03E05: season audio is 5.2 s off the first chapter's end, 4.8 s off the second's.
        cands = [
            intro(S.CHAPTERS, 94_000, 147_000),
            intro(S.CHAPTERS, 147_000, 157_000),
            intro(S.SEASON_AUDIO, 93_600, 152_200, "7/7"),
            intro(S.THEINTRODB, 96_000, 153_000),
        ]
        d = self._intro(cands)
        assert d.markers == (Marker(T.INTRO, 96_000, 152_200, ("theintrodb", "season_audio")),)

    def test_a_chapter_at_an_earlier_section_credit_text_read_stands(self):
        # Cyberpunk: Edgerunners S02: the roll, a scene, then more of the roll. The chapter marks the first part.
        cands = [
            credits(S.CHAPTERS, 1_190_000, DUR),
            credits(S.CREDITS_TEXT, 1_186_000, 1_250_000),
            replace(credits(S.CREDITS_TEXT, 1_270_000), credit_roll=True),
            credits(S.INTRODB, 1_200_100, DUR),
            credits(S.SKIPDB, 1_200_100, DUR),
        ]
        d = self._credits(cands)
        assert [(m.start_ms, m.end_ms) for m in d.markers] == [(1_190_000, 1_250_000), (1_270_000, DUR)]

    def test_credits_nothing_settles_start_at_the_latest_start(self):
        # Community S02E06: the online answers start on the tag scene.
        cands = [
            credits(S.CHAPTERS, 1_270_000, 1_283_700),
            credits(S.THEINTRODB, 1_238_300),
            credits(S.SKIPDB, 1_238_700, 1_278_400),
        ]
        d = self._credits(cands)
        assert d.markers == (Marker(T.CREDITS, 1_270_000, 1_278_400, ("chapters", "theintrodb", "skipdb")),)
        assert d.reason == f"{LATEST_START_REASON}: chapters and TheIntroDB and SkipDB"
        assert rests_on_a_disagreement(d.reason)

    def test_the_latest_start_leaves_out_earlier_credit_text_sections(self):
        # Community S04E06: a joke credit and credits over the tag scene, before the chapter nothing else agrees with.
        cands = [
            credits(S.CHAPTERS, 1_285_000, 1_299_500),
            credits(S.CREDITS_TEXT, 1_201_000, 1_204_000),
            replace(credits(S.CREDITS_TEXT, 1_227_400, 1_274_000), credit_roll=True),
            credits(S.SKIPDB, 1_248_200, 1_293_000),
            credits(S.THEINTRODB, 1_249_300),
        ]
        assert [(m.start_ms, m.end_ms) for m in self._credits(cands).markers] == [(1_285_000, 1_293_000)]

    @pytest.mark.parametrize(("end", "used"), [(1_272_999, False), (1_273_000, True)])
    def test_an_end_too_near_the_latest_start_is_left_out(self, end, used):
        # Everybody Loves Raymond S08E03: SkipDB ends 1.3 s into the chapter.
        cands = [
            credits(S.CHAPTERS, 1_270_000, 1_300_000),
            credits(S.THEINTRODB, 1_230_000),
            credits(S.SKIPDB, 1_230_000, end),
        ]
        assert self._credits(cands).markers[0].end_ms == (end if used else 1_300_000)

    @pytest.mark.parametrize(("start", "decided"), [(70_000, True), (70_001, False)])
    def test_an_intro_nothing_settles_is_the_part_every_side_has_if_20_seconds(self, start, decided):
        # The Leftovers S03E07: IntroDB and SkipDB end the titles 24 s after the chapter starts them.
        cands = [
            intro(S.CHAPTERS, start, 163_000),
            intro(S.INTRODB, 2_000, 90_000),
            intro(S.SKIPDB, 2_000, 90_000),
        ]
        d = self._intro(cands)
        if decided:
            assert d.markers == (Marker(T.INTRO, 70_000, 90_000, ("chapters", "introdb", "skipdb")),)
            assert rests_on_a_disagreement(d.reason)
        else:
            assert (d.status, d.markers) == (DecisionStatus.NO_EVIDENCE, ())

    @pytest.mark.parametrize(("audio_end", "end"), [(50_400, 50_400), (33_800, 33_800), (33_799, 67_700)])
    def test_lone_season_audio_limits_the_shared_part_while_20_seconds_are_left(self, audio_end, end):
        # Dark Matter S02E08: season audio stops with the titles, everything else runs on into the first scene.
        cands = [
            intro(S.CHAPTERS, 13_800, 67_700),
            intro(S.INTRODB, 12_000, 93_000),
            intro(S.SKIPDB, 9_400, 93_400),
            intro(S.SEASON_AUDIO, 0, audio_end, "7/7"),
        ]
        by = (
            ("chapters", "introdb", "skipdb", "season_audio") if end == audio_end else ("chapters", "introdb", "skipdb")
        )
        assert self._intro(cands).markers == (Marker(T.INTRO, 13_800, end, by),)

    def test_lone_credit_text_can_give_the_latest_start(self):
        cands = [
            credits(S.CHAPTERS, 1_240_000, 1_300_000),
            credits(S.THEINTRODB, 1_220_000),
            credits(S.SKIPDB, 1_221_000, 1_310_000),
            credits(S.CREDITS_TEXT, 1_262_000),
        ]
        d = self._credits(cands)
        assert [(m.start_ms, m.end_ms) for m in d.markers] == [(1_262_000, 1_300_000)]

    @pytest.mark.parametrize("mtype", [T.INTRO, T.CREDITS])
    def test_a_servers_own_marker_stays_instead_of_the_part_they_share(self, mtype):
        # Plex keeps its own marker while nothing is written, which is at least as good as the shared part.
        if mtype is T.INTRO:
            pair = [intro(S.THEINTRODB, 2_000, 90_000), intro(S.SERVER_MARKERS, 2_000, 90_000, "plex-1")]
            cands = [intro(S.CHAPTERS, 30_000, 163_000), *pair]
        else:
            pair = [credits(S.THEINTRODB, 1_238_000), credits(S.SERVER_MARKERS, 1_239_000, None, "plex-1")]
            cands = [credits(S.CHAPTERS, 1_270_000, 1_283_000), *pair]
        d = decide(cands, ctx("medium"), {})[mtype]
        assert (d.status, d.markers) == (DecisionStatus.NO_EVIDENCE, ())
        assert d.reason.startswith("chapters contradicted by agreeing sources")

    def test_a_lone_disagreeing_answer_still_waits_for_credit_text(self):
        # One source never overrides a chapter, so there is no shared part to fall back on.
        cands = [credits(S.CHAPTERS, 1_270_000, 1_283_000), credits(S.SKIPDB, 1_238_000, DUR)]
        d = self._credits(cands)
        assert (d.status, d.reason) == (DecisionStatus.NO_EVIDENCE, TEXT_CHECKS_CHAPTER_REASON)


class TestAgreedIntroStart:
    """Where an agreed intro starts: no later than the sources have it together."""

    DUR = 2_700_000
    FILM = 24000 / 1001

    def _intro(self, *found, frame_rate=None):
        c = [Candidate(MarkerType.INTRO, s * 1000, e * 1000, source) for source, s, e in found]
        ctx = DecisionContext(
            self.DUR, False, "medium", frozenset({MarkerType.INTRO}), SOURCE_ORDER, frame_rate=frame_rate
        )
        return decide(c, ctx, {})[MarkerType.INTRO]

    @pytest.mark.parametrize(
        ("found", "start_s"),
        [
            # Cosmos S01E08: the titles start at 64 s.
            ([(S.INTRODB, 93, 154), (S.THEINTRODB, 64, 151), (S.SERVER_MARKERS, 60, 150)], 64),
            # What If...? S02E08: they start by 182 s.
            (
                [(S.INTRODB, 179, 233), (S.THEINTRODB, 179, 234), (S.SKIPDB, 198, 232), (S.SERVER_MARKERS, 188, 229)],
                179,
            ),
            # Two against one: the later start is the one two of them have.
            ([(S.INTRODB, 21, 88), (S.SKIPDB, 21, 88), (S.SERVER_MARKERS, 1, 89)], 21),
            # Starts within 5 s of each other back each other, so the latest of them still counts.
            ([(S.THEINTRODB, 64, 151), (S.SKIPDB, 68, 151), (S.SERVER_MARKERS, 60, 150)], 68),
            # The same source twice is still one source.
            ([(S.INTRODB, 64, 151), (S.INTRODB, 64, 151), (S.SKIPDB, 78, 151), (S.SERVER_MARKERS, 50, 150)], 78),
            # Nobody backs anybody: the latest, which shows the viewer more.
            ([(S.INTRODB, 93, 154), (S.SKIPDB, 78, 151), (S.SERVER_MARKERS, 60, 150)], 93),
            # Two sources can't outvote each other (Dark Matter S02E01: the later one is right).
            ([(S.INTRODB, 384, 464), (S.SERVER_MARKERS, 373, 460)], 384),
        ],
        ids=["one-late", "one-late-of-four", "two-late", "close-together", "one-twice", "all-apart", "two-sources"],
    )
    def test_a_start_only_one_source_has_gives_way_to_one_two_have(self, found, start_s):
        decided = self._intro(*found)
        assert decided.status is DecisionStatus.DECIDED
        assert decided.markers[0].start_ms == start_s * 1000

    @pytest.mark.parametrize(
        ("found", "span_s"),
        [
            # Hijack S02E07: the titles start at 222 s, as TheIntroDB lists them. 4.3 % later their end meets Plex's by
            # chance, and their start is 10 s into the titles.
            ([(S.THEINTRODB, 222, 267), (S.SERVER_MARKERS, 214, 278)], (222, 278)),
            # The Orville S02E09: 4.3 % later IntroDB would end 4 s after anyone has it.
            ([(S.INTRODB, 182, 246), (S.SKIPDB, 184, 252)], (184, 252)),
        ],
        ids=["short-of-plex", "ends-past-the-other"],
    )
    def test_a_start_is_not_scaled_where_that_only_brings_the_ends_together(self, found, span_s):
        decided = self._intro(*found, frame_rate=self.FILM)
        assert decided.status is DecisionStatus.DECIDED
        assert (decided.markers[0].start_ms, decided.markers[0].end_ms) == (span_s[0] * 1000, span_s[1] * 1000)

    def test_a_listed_start_that_fails_the_checks_is_not_kept(self):
        # Listed after 35 % of the file, where one source can't put an intro; at the file's own speed it is before that.
        found = [
            Candidate(MarkerType.INTRO, 351_000, 381_000, S.THEINTRODB),
            Candidate(MarkerType.INTRO, 349_000, 365_000, S.SKIPDB),
        ]
        x = DecisionContext(1_000_000, False, "medium", frozenset({MarkerType.INTRO}), SOURCE_ORDER, frame_rate=25.0)
        decided = decide(found, x, {})[MarkerType.INTRO]
        assert decided.status is DecisionStatus.DECIDED
        assert decided.markers[0].start_ms == 349_000

    @pytest.mark.parametrize(
        ("found", "frame_rate", "start_s"),
        [
            # Blinded by the Lights S01E08 (25 fps): both ends come closer.
            ([(S.THEINTRODB, 362, 455), (S.SERVER_MARKERS, 341, 432)], 25.0, 347.2),
            # A start this early moves by less than the starts differ anyway.
            ([(S.THEINTRODB, 20, 130), (S.SERVER_MARKERS, 19, 136)], FILM, 20.9),
        ],
        ids=["other-speed", "early-start"],
    )
    def test_times_from_a_release_at_another_speed_are_still_scaled(self, found, frame_rate, start_s):
        decided = self._intro(*found, frame_rate=frame_rate)
        assert decided.status is DecisionStatus.DECIDED
        assert decided.markers[0].start_ms == pytest.approx(start_s * 1000, abs=100)
