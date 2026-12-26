"""The decision for one type from its sources when no chapter gives it (rules 5 to 7)."""

from dataclasses import replace

import pytest

from media_preview_generator.markers.decide import (
    decide,
)
from media_preview_generator.markers.decide_model import (
    DecisionContext,
    DecisionStatus,
)
from media_preview_generator.markers.decide_sources import (
    SHARED_PART_REASON,
    _holds_the_opening,
    _part_both_have,
    decide_short_opening,
    openings,
)
from media_preview_generator.markers.decision_rules import Rule
from media_preview_generator.markers.models import (
    Candidate,
    Marker,
    MarkerType,
    Source,
)
from tests.markers.decision_helpers import DUR, ORDER, S, T, credits, ctx, intro, the_marker
from tests.markers.pipeline_helpers import SOURCE_ORDER


class TestSingleSource:
    @pytest.mark.parametrize(
        ("cands", "expected", "reason"),
        [
            # SkipDB's duration match proves the cut, not the edges: an online answer like IntroDB's
            (
                [intro(S.SKIPDB, 127_000, 157_000)],
                DecisionStatus.NO_EVIDENCE,
                "only SkipDB has the intro; an online answer needs a check against the file",
            ),
            # season audio reads the file and decides an intro alone; the previous season's is a hint
            (
                [intro(S.SEASON_AUDIO, 127_000, 157_000)],
                DecisionStatus.DECIDED,
                None,
            ),
            (
                [intro(S.SEASON_AUDIO_PREVIOUS, 127_000, 157_000)],
                DecisionStatus.NO_EVIDENCE,
                "only last season's audio found the intro; matching audio needs another source to agree",
            ),
            (
                [intro(S.SEASON_AUDIO, 127_000, 157_000), intro(S.SEASON_AUDIO_PREVIOUS, 126_500, 157_200)],
                DecisionStatus.DECIDED,
                None,
            ),
            # chapters are rule 3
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
    def test_single_source_matrix(self, cands, expected, reason):
        chapter = cands[0].source is S.CHAPTERS
        for order in (cands, cands[::-1]):
            d = decide(order, ctx(), {})[T.INTRO]
            assert d.status is expected
            shown = the_marker(d) if expected is DecisionStatus.DECIDED else d.proposed
            assert (shown.start_ms, shown.end_ms, shown.decided_by) == (127_000, 157_000, (cands[0].source.value,))
            if expected is DecisionStatus.NO_EVIDENCE:
                assert (the_marker(d), d.reason) == (None, reason)
            elif chapter:
                assert d.reason == "chapters"
            else:
                assert d.reason.startswith(f"single source ({cands[0].source.value})"), d.reason

    def test_no_candidates(self):
        d = decide([], ctx(), {})[T.CREDITS]
        assert d.status is DecisionStatus.NO_EVIDENCE and the_marker(d) is None and d.proposed is None

    def test_single_candidate_failing_sanity_has_no_marker(self):
        # Season audio decides alone, so only the sanity check keeps its 2 s answer out.
        d = decide([intro(S.SEASON_AUDIO, 10_000, 12_000)], ctx(), {})[T.INTRO]
        assert (d.status, d.markers, d.proposed, d.reason) == (
            DecisionStatus.NO_EVIDENCE,
            (),
            None,
            "1 answer failed the sanity checks: its times can't be right for this file",
        )


class TestContradiction:
    """Only credit text wins a disagreement with another source; season audio and the sources that don't read
    the file decide nothing against a contradiction, except an intro's shared part of at least 20 s where no
    server has its own marker."""

    @pytest.mark.parametrize("other", [S.THEINTRODB, S.SKIPDB, S.SERVER_MARKERS, S.SERVER_MARKERS_IMPORTED])
    def test_a_contradicting_source_doesnt_stop_credit_text(self, other):
        # Credit text wins a credits disagreement and decides with its own edges; the other
        # answer starts before it, so rule 7 has no later server start to shorten the skip to.
        cands = [credits(S.CREDITS_TEXT, 1_250_000), credits(other, 1_200_000, origin="plex-1")]
        d = decide(cands, ctx(), {})[T.CREDITS]
        assert d.status is DecisionStatus.DECIDED
        assert (the_marker(d), d.proposed) == (Marker(T.CREDITS, 1_250_000, DUR, ("credits_text",)), None)
        names = {
            S.THEINTRODB: "credit text, IntroDB/TheIntroDB",
            S.SKIPDB: "credit text, SkipDB",
            S.SERVER_MARKERS: "credit text, a server's own marker",
            S.SERVER_MARKERS_IMPORTED: "credit text, IntroDB/TheIntroDB",
        }[other]
        assert d.reason == f"single source (credits_text); sources disagree: {names}"

    @pytest.mark.parametrize("other", [S.THEINTRODB, S.SKIPDB, S.SERVER_MARKERS, S.SERVER_MARKERS_IMPORTED])
    def test_a_contradicting_source_stops_season_audio(self, other):
        # The two intros share nothing (where both sides disagree they were wrong 6/10); the best-ranked
        # answer is proposed. The other intro is 10 s longer, so it isn't read as another release's (rule 14).
        cands = [intro(S.SEASON_AUDIO, 10_000, 40_000), intro(other, 100_000, 140_000, "plex-1")]
        d = decide(cands, ctx(), {})[T.INTRO]
        assert (d.status, the_marker(d)) == (DecisionStatus.NO_EVIDENCE, None)
        first = min(cands, key=lambda c: ORDER.index(c.source.value))
        assert d.proposed == Marker(T.INTRO, first.start_ms, first.end_ms, (first.source.value,))
        names = {
            S.THEINTRODB: "IntroDB/TheIntroDB, season audio",
            S.SKIPDB: "season audio, SkipDB",
            S.SERVER_MARKERS: "season audio, a server's own marker",
            S.SERVER_MARKERS_IMPORTED: "IntroDB/TheIntroDB, season audio",
        }[other]
        assert d.reason == f"sources disagree: {names}"

    @pytest.mark.parametrize("other", [S.THEINTRODB, S.SERVER_MARKERS])
    def test_a_contradicting_source_still_stops_a_source_that_doesnt_read_the_file(self, other):
        cands = [intro(S.SKIPDB, 10_000, 40_000), intro(other, 100_000, 130_000, "plex-1")]
        d = decide(cands, ctx(), {})[T.INTRO]
        assert (d.status, the_marker(d)) == (DecisionStatus.NO_EVIDENCE, None)
        first = min(cands, key=lambda c: ORDER.index(c.source.value))
        assert d.proposed == Marker(T.INTRO, first.start_ms, first.end_ms, (first.source.value,))
        names = "IntroDB/TheIntroDB, SkipDB" if other is S.THEINTRODB else "a server's own marker, SkipDB"
        assert d.reason == f"sources disagree: {names}"

    def test_agreeing_server_marker_decides_with_any_source(self):
        # Two groups agree, so this is rule 4, not the single-source rule.
        cands = [intro(S.THEINTRODB, 127_000, 157_000), intro(S.SERVER_MARKERS, 127_500, 157_200, "plex-1")]
        d = decide(cands, ctx(), {})[T.INTRO]
        assert d.status is DecisionStatus.DECIDED
        assert the_marker(d) == Marker(T.INTRO, 127_500, 157_000, ("theintrodb", "server_markers"))

    @pytest.mark.parametrize(
        ("low_end", "high_end", "expected", "reason"),
        [
            (98_000, 102_000, DecisionStatus.DECIDED, "single source (season_audio)"),
            # each other season audio end is within 5s of the first's, but 8s from the other one
            (96_000, 104_000, DecisionStatus.NO_EVIDENCE, "source disagrees with itself"),
        ],
    )
    def test_every_pair_of_a_single_sources_candidates_must_agree(self, low_end, high_end, expected, reason):
        cands = [
            Candidate(T.INTRO, 60_000, 100_000, S.SEASON_AUDIO, confidence=1.0),
            Candidate(T.INTRO, 60_000, low_end, S.SEASON_AUDIO, confidence=0.5),
            Candidate(T.INTRO, 60_000, high_end, S.SEASON_AUDIO, confidence=0.5),
        ]
        d = decide(cands, ctx(), {})[T.INTRO]
        own = Marker(T.INTRO, 60_000, 100_000, ("season_audio",))
        assert d.status is expected
        assert d.reason == reason
        if expected is DecisionStatus.DECIDED:
            assert (the_marker(d), d.proposed) == (own, None)
        else:
            assert (the_marker(d), d.proposed) == (None, own)

    @pytest.mark.parametrize("reverse", [False, True])
    @pytest.mark.parametrize(
        ("longer", "shorter"),
        [
            # SkipDB never decides alone (rule 6), so the sources that read the file stand in
            (intro(S.SEASON_AUDIO, 10_000, 100_000), intro(S.SEASON_AUDIO, 80_000, 100_000)),
            (credits(S.CREDITS_TEXT, 1_300_000), credits(S.CREDITS_TEXT, 1_300_000, 1_310_000)),
        ],
    )
    def test_same_source_pair_publishes_the_safer_other_edge(self, longer, shorter, reverse):
        cands = [shorter, longer] if reverse else [longer, shorter]
        d = decide(cands, ctx(types=(longer.type,)), {})[longer.type]
        name = longer.source.value
        assert d.status is DecisionStatus.DECIDED
        assert the_marker(d) == Marker(shorter.type, shorter.start_ms, shorter.end_ms, (name,))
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
        assert the_marker(d) is None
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
    def test_other_edge_is_the_safer_value_across_the_sources_candidates(self, cands, marker):
        for order in (cands, cands[::-1]):
            d = decide(order, ctx(types=(marker.type,)), {})[marker.type]
            assert d.status is DecisionStatus.DECIDED
            assert (the_marker(d), d.proposed) == (marker, None)
            assert d.reason == f"single source ({marker.decided_by[0]})"

    def test_composed_intro_marker_failing_sanity_decides_nothing(self):
        # the other answer's later start (98s) with the first's end (100s) leaves a 2s segment; season audio's own
        # edges don't settle an intro disagreement
        cands = [
            Candidate(T.INTRO, 60_000, 100_000, S.SEASON_AUDIO),
            Candidate(T.INTRO, 98_000, 101_000, S.SEASON_AUDIO, 0.5),
        ]
        d = decide(cands, ctx(), {})[T.INTRO]
        assert (d.status, the_marker(d)) == (DecisionStatus.NO_EVIDENCE, None)
        assert d.proposed == Marker(T.INTRO, 60_000, 100_000, ("season_audio",))
        assert d.reason == "sources disagree on the other edge"

    def test_composed_credits_marker_failing_sanity_publishes_credit_texts_own_edges(self):
        # two readings of the frames: the first's start (1290 s) with the second's earlier end (1292 s) leaves a 2 s
        # segment; credit text decides with its own edges
        cands = [
            Candidate(T.CREDITS, 1_290_000, None, S.CREDITS_TEXT),
            Candidate(T.CREDITS, 1_289_000, 1_292_000, S.CREDITS_TEXT, 0.5),
        ]
        d = decide(cands, ctx(), {})[T.CREDITS]
        assert d.status is DecisionStatus.DECIDED
        assert (the_marker(d), d.proposed) == (Marker(T.CREDITS, 1_290_000, DUR, ("credits_text",)), None)
        assert d.reason == "single source (credits_text); sources disagree on the other edge"

    def test_single_source_disagreeing_with_its_own_duplicate_does_not_decide(self):
        cands = [intro(S.SEASON_AUDIO, 10_000, 40_000), intro(S.SEASON_AUDIO, 100_000, 130_000)]
        d = decide(cands, ctx(), {})[T.INTRO]
        assert (d.status, the_marker(d)) == (DecisionStatus.NO_EVIDENCE, None)
        assert d.proposed == Marker(T.INTRO, 10_000, 40_000, ("season_audio",))  # the shorter skip ranks first
        assert d.reason == "source disagrees with itself"


class TestSkipDbWithAnotherSource:
    """Rule 6: SkipDB alone never decides (on a scale run every lone SkipDB credits answer started early, Battlestar
    Galactica S04E05 by 6.7 min; lone intros missed their edges, ``TestALoneSkipDbAnswerNeverDecides``),
    but it still decides with an agreeing independent source."""

    def test_skipdb_credits_still_decide_with_an_agreeing_independent_source(self):
        cands = [credits(S.SKIPDB, 1_239_000), credits(S.CREDITS_TEXT, 1_243_000, 1_300_000)]
        for order in (cands, cands[::-1]):
            d = decide(order, ctx(), {})[T.CREDITS]
            assert d.status is DecisionStatus.DECIDED
            assert the_marker(d) == Marker(T.CREDITS, 1_243_000, 1_300_000, ("skipdb", "credits_text"))


class TestRecapAndPreview:
    """Recap/Preview drive the exact same rules as Intro/Credits, end-to-end through decide()."""

    def test_recap_chapters_pick_first(self):
        cands = [Candidate(T.RECAP, 5_000, 30_000, S.CHAPTERS), Candidate(T.RECAP, 60_000, 90_000, S.CHAPTERS)]
        d = decide(cands, ctx(types=(T.RECAP,)), {})[T.RECAP]
        assert d.status is DecisionStatus.DECIDED
        assert (the_marker(d).start_ms, the_marker(d).end_ms, the_marker(d).decided_by) == (
            5_000,
            30_000,
            ("chapters",),
        )

    def test_preview_chapters_pick_last(self):
        cands = [
            Candidate(T.PREVIEW, 1_200_000, 1_250_000, S.CHAPTERS),
            Candidate(T.PREVIEW, 1_290_000, None, S.CHAPTERS),
        ]
        d = decide(cands, ctx(types=(T.PREVIEW,)), {})[T.PREVIEW]
        assert d.status is DecisionStatus.DECIDED
        assert (the_marker(d).start_ms, the_marker(d).end_ms, the_marker(d).decided_by) == (
            1_290_000,
            DUR,
            ("chapters",),
        )

    @pytest.mark.parametrize(
        ("end_b", "expected"), [(45_000, DecisionStatus.DECIDED), (45_001, DecisionStatus.NO_EVIDENCE)]
    )
    def test_recap_end_tolerance_is_5s(self, end_b, expected):
        cands = [Candidate(T.RECAP, 10_000, 40_000, S.THEINTRODB), Candidate(T.RECAP, 11_000, end_b, S.SKIPDB)]
        d = decide(cands, ctx(types=(T.RECAP,)), {})[T.RECAP]
        assert d.status is expected
        if expected is DecisionStatus.DECIDED:
            assert (the_marker(d).start_ms, the_marker(d).end_ms) == (11_000, 40_000)
        else:
            assert the_marker(d) is None
            assert d.proposed is not None
            assert (d.proposed.start_ms, d.proposed.end_ms) == (10_000, 40_000)


class TestThePartBothHave:
    """Season audio and another source with the same titles, whose edges lie too far apart to agree."""

    @staticmethod
    def _decide(*cands):
        return decide(list(cands), ctx(), {})[T.INTRO]

    @pytest.mark.parametrize("other", [S.INTRODB, S.THEINTRODB, S.SKIPDB, S.SERVER_MARKERS_IMPORTED])
    @pytest.mark.parametrize(
        ("audio", "listed", "both"),
        [((0, 25_000), (0, 38_000), (0, 25_000)), ((200_000, 260_000), (205_000, 250_000), (205_000, 250_000))],
        ids=["it-stops-sooner", "it-runs-on-at-both-ends"],
    )
    def test_it_counts(self, other, audio, listed, both):
        d = self._decide(intro(S.SEASON_AUDIO, *audio), intro(other, *listed))
        assert d.markers == (Marker(T.INTRO, *both, the_marker(d).decided_by),)
        assert set(the_marker(d).decided_by) == {"season_audio", other.value}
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

    def test_a_servers_own_intro_elsewhere_blocks_the_part_season_audio_shares(self):
        d = self._decide(intro(S.SEASON_AUDIO, 0, 44_000), intro(S.SERVER_MARKERS, 1_000, 60_000, "plex"))
        assert (d.status, d.reason) == (
            DecisionStatus.NO_EVIDENCE,
            "sources disagree: season audio, a server's own marker",
        )

    def test_a_servers_own_intro_blocks_the_part_two_other_sources_share(self):
        plex = intro(S.SERVER_MARKERS, 1_000, 60_000, "plex")
        d = self._decide(intro(S.SEASON_AUDIO, 0, 44_500), intro(S.INTRODB, 0, 32_000), plex)
        assert (d.status, d.markers) == (DecisionStatus.NO_EVIDENCE, ())

    def test_the_source_that_shares_the_most_is_taken(self):
        audio, apart = intro(S.SEASON_AUDIO, 0, 114_000), intro(S.THEINTRODB, 183_000, 293_000)
        d = self._decide(audio, intro(S.INTRODB, 0, 124_000), apart)
        assert d.markers == (Marker(T.INTRO, 0, 114_000, the_marker(d).decided_by),)
        assert set(the_marker(d).decided_by) == {"season_audio", "introdb"}

    @pytest.mark.parametrize("sources", [(S.INTRODB, S.SKIPDB), (S.SEASON_AUDIO_PREVIOUS, S.INTRODB)])
    def test_only_this_seasons_audio_settles_it(self, sources):
        d = self._decide(intro(sources[0], 0, 25_000), intro(sources[1], 0, 38_000))
        assert d.status is DecisionStatus.NO_EVIDENCE

    def test_a_named_opening_shorter_than_10s_counts_when_all_of_it_is_listed(self):
        audio = replace(intro(S.SEASON_AUDIO, 2_000, 11_000), shows_name=True)
        d = decide([audio, intro(S.SKIPDB, 1_999, 18_999)], ctx(), {})[T.INTRO]
        assert (d.rule, [(m.start_ms, m.end_ms) for m in d.markers]) == (Rule.SHARED_PART, [(2_000, 11_000)])


class TestSeasonAudioSources:
    """This season's audio decides an intro alone, the previous season's hint never does, the two are
    one independent source, and season audio and markers already on a server never agree on their own."""

    DUR = 1_321_472
    ORDER = SOURCE_ORDER

    def _ctx(self):
        return DecisionContext(self.DUR, False, frozenset({MarkerType.INTRO}), self.ORDER)

    @pytest.mark.parametrize("mtype", [MarkerType.CREDITS, MarkerType.RECAP, MarkerType.PREVIEW])
    def test_season_audio_alone_decides_nothing_but_an_intro(self, mtype):
        # A guard: season audio only answers intros, so this input cannot come from a file.
        start, end = (20_000, 60_000) if mtype is MarkerType.RECAP else (1_290_000, 1_310_000)
        c = [Candidate(mtype, start, end, S.SEASON_AUDIO, 1.0, "10/10")]
        ctx = DecisionContext(self.DUR, False, frozenset({mtype}), self.ORDER)
        d = decide(c, ctx, {})[mtype]
        assert (d.status, the_marker(d)) == (DecisionStatus.NO_EVIDENCE, None)
        assert d.proposed == Marker(mtype, start, end, ("season_audio",))
        assert d.reason == f"only season audio found the {mtype.value}; matching audio needs another source to agree"

    def test_season_audio_and_an_online_intro_that_dont_overlap_decide_nothing(self):
        # Measured: where season audio and an online intro disagreed, both were wrong 6 times in 10.
        c = [
            Candidate(MarkerType.INTRO, 126_000, 157_000, S.SEASON_AUDIO, 1.0, "10/10"),
            Candidate(MarkerType.INTRO, 20_000, 60_000, S.INTRODB),
        ]
        d = decide(c, self._ctx(), {})[MarkerType.INTRO]
        assert (d.status, the_marker(d)) == (DecisionStatus.NO_EVIDENCE, None)
        assert d.proposed == Marker(MarkerType.INTRO, 20_000, 60_000, ("introdb",))
        assert d.reason == "sources disagree: IntroDB/TheIntroDB, season audio"

    def test_hint_confirmed_by_an_independent_source_decides(self):
        c = [
            Candidate(MarkerType.INTRO, 126_000, 157_000, Source.SEASON_AUDIO_PREVIOUS, 1.0, "4/4"),
            Candidate(MarkerType.INTRO, 127_000, 158_800, Source.SKIPDB, 0.9),
        ]
        d = decide(c, self._ctx(), {})[MarkerType.INTRO]
        assert d.status is DecisionStatus.DECIDED
        assert the_marker(d).decided_by == ("skipdb", "season_audio_previous")
        # The agreed end comes from the first agreeing source in the user's order (SkipDB), the start is the later one.
        assert (the_marker(d).start_ms, the_marker(d).end_ms) == (127_000, 158_800)

    @pytest.mark.parametrize("server", [S.SERVER_MARKERS, S.SERVER_MARKERS_IMPORTED])
    @pytest.mark.parametrize("reverse", [False, True])
    def test_season_audio_with_an_agreeing_server_marker_decides_as_if_alone(self, server, reverse):
        # A server's own intro detection matches audio too, so it is no second source, but it doesn't hold season
        # audio back either: the intro is season audio's own, credited to it alone, and not "agreed".
        c = [
            Candidate(MarkerType.INTRO, 126_000, 157_000, S.SEASON_AUDIO, 1.0, "9/9"),
            Candidate(MarkerType.INTRO, 130_000, 158_000, server, 1.0, "plex-1"),
        ]
        d = decide(c[::-1] if reverse else c, self._ctx(), {})[MarkerType.INTRO]
        assert (d.status, d.reason) == (DecisionStatus.DECIDED, "single source (season_audio)")
        assert the_marker(d) == Marker(MarkerType.INTRO, 126_000, 157_000, ("season_audio",))

    @pytest.mark.parametrize("server", [S.SERVER_MARKERS, S.SERVER_MARKERS_IMPORTED], ids=["server", "importer-copy"])
    def test_the_previous_seasons_hint_and_a_server_marker_decide_nothing(self, server):
        # a server's own intro detection matches audio across episodes too, so they aren't independent;
        # the previous season's hint never decides alone.
        c = [
            Candidate(MarkerType.INTRO, 126_000, 157_000, S.SEASON_AUDIO_PREVIOUS, 1.0, "9/9"),
            Candidate(MarkerType.INTRO, 125_000, 158_000, server, 1.0, "plex-1"),
        ]
        d = decide(c, self._ctx(), {})[MarkerType.INTRO]
        assert (d.status, the_marker(d)) == (DecisionStatus.NO_EVIDENCE, None)
        assert d.proposed == Marker(MarkerType.INTRO, 126_000, 157_000, ("season_audio_previous",))
        # Said plainly: "only season audio found the intro" would be wrong, a server's marker agrees.
        assert d.reason == (
            "Season audio and a server's own marker agree, but both come from matching audio; needs another source"
        )

    def test_a_hint_disagreeing_with_this_seasons_audio_is_one_source_contradicting_itself(self):
        c = [
            Candidate(MarkerType.INTRO, 126_000, 157_000, S.SEASON_AUDIO, 1.0, "9/9"),
            Candidate(MarkerType.INTRO, 140_000, 171_000, S.SEASON_AUDIO_PREVIOUS, 1.0, "x"),
        ]
        d = decide(c, self._ctx(), {})[MarkerType.INTRO]
        assert (d.status, d.markers, d.reason) == (DecisionStatus.NO_EVIDENCE, (), "source disagrees with itself")
        assert d.proposed == Marker(MarkerType.INTRO, 126_000, 157_000, ("season_audio",))

    def test_season_audio_and_markers_on_servers_publish_once_an_outside_source_agrees(self):
        c = [
            Candidate(MarkerType.INTRO, 126_000, 157_000, Source.SEASON_AUDIO, 1.0, "9/9"),
            Candidate(MarkerType.INTRO, 125_000, 158_000, Source.SERVER_MARKERS, 1.0, "plex-1"),
            Candidate(MarkerType.INTRO, 124_000, 156_000, Source.THEINTRODB),
        ]
        d = decide(c, self._ctx(), {})[MarkerType.INTRO]
        assert d.status is DecisionStatus.DECIDED
        # Season audio reads this file, so its end is the agreed one, not TheIntroDB's (another release's times).
        assert the_marker(d) == Marker(
            MarkerType.INTRO, 126_000, 157_000, ("theintrodb", "season_audio", "server_markers")
        )

    def test_same_season_audio_confirmed_by_an_agreement_only_source_decides(self):
        c = [
            Candidate(MarkerType.INTRO, 126_000, 157_000, Source.SEASON_AUDIO, 1.0, "7/9"),
            Candidate(MarkerType.INTRO, 125_000, 160_000, Source.INTRODB),
        ]
        d = decide(c, self._ctx(), {})[MarkerType.INTRO]
        assert d.status is DecisionStatus.DECIDED
        assert (the_marker(d).start_ms, the_marker(d).end_ms, the_marker(d).decided_by) == (
            126_000,
            157_000,  # season audio's end: IntroDB's times are another release's
            ("introdb", "season_audio"),
        )

    def test_the_previous_seasons_hint_is_credited_beside_this_seasons_audio(self):
        x = replace(ctx(order=SOURCE_ORDER), opening_plays_later=True)
        cands = [intro(S.SEASON_AUDIO_PREVIOUS, 1_999, 13_999), intro(S.SEASON_AUDIO, 0, 18_000)]
        marker = the_marker(decide(cands, x, {})[T.INTRO])
        assert set(marker.decided_by) == {"season_audio", "season_audio_previous"}


class TestALoneSkipDbAnswerNeverDecides:
    """SkipDB's duration match proves the file's cut, not the
    segment's edges. Westworld S04E01/E07/E08 each had a lone SkipDB intro covering 20 s of a 97 s title sequence,
    Outlander S08 (online set) four lone SkipDB intros ending 5-11 s late, Mr. Robot S04E01 (held-out) one marking
    another 24 s. A lone SkipDB answer now waits for a check against the file, as IntroDB's does."""

    WW_S04E01 = 3_249_600

    def test_westworld_s04e08_a_short_skipdb_intro_waits_beside_a_failing_chapter_and_a_stale_marker(self):
        chapter = Candidate(T.INTRO, 223_000, 3_454_000, S.CHAPTERS, origin="Intro")  # runs to the credits: too long
        skipdb = intro(S.SKIPDB, 214_500, 237_100)
        stale = Candidate(T.INTRO, 216_402, 315_037, S.SERVER_MARKERS, origin="plex", stale=True)
        d = decide([chapter, skipdb, stale], ctx(duration=3_525_600, types=(T.INTRO,)), {})[T.INTRO]
        assert (d.status, the_marker(d), d.reason) == (
            DecisionStatus.NO_EVIDENCE,
            None,
            "only SkipDB has the intro; an online answer needs a check against the file",
        )
        assert d.proposed == Marker(T.INTRO, 214_500, 237_100, ("skipdb",))

    def test_season_audio_that_ends_the_title_sequence_later_disagrees_with_a_short_skipdb_intro(self):
        # Westworld S04E08 once season audio has read the season: 217.8-315.9 s, the frame-checked title sequence.
        # The two share 19.3 s, under the 20 s the shared part needs.
        cands = [intro(S.SKIPDB, 214_500, 237_100), Candidate(T.INTRO, 217_834, 315_915, S.SEASON_AUDIO, 1.0, "1/1")]
        for order in (cands, cands[::-1]):
            d = decide(order, ctx(duration=3_525_600, types=(T.INTRO,)), {})[T.INTRO]
            assert (d.status, d.reason) == (DecisionStatus.NO_EVIDENCE, "sources disagree: season audio, SkipDB")
            assert (the_marker(d), d.proposed) == (None, Marker(T.INTRO, 214_500, 237_100, ("skipdb",)))

    def test_skipdb_agreeing_with_season_audio_decides(self):
        # Somebody Somewhere S03E06: SkipDB 66.3-76.7 s, season audio 66.1-76.9 s.
        cands = [intro(S.SKIPDB, 66_300, 76_700), Candidate(T.INTRO, 66_130, 76_904, S.SEASON_AUDIO, 1.0, "3/6")]
        for order in (cands, cands[::-1]):
            d = decide(order, ctx(duration=1_721_472, types=(T.INTRO,)), {})[T.INTRO]
            assert (d.status, d.reason) == (DecisionStatus.DECIDED, "sources agree: skipdb, season_audio")
            assert the_marker(d) == Marker(T.INTRO, 66_300, 76_700, ("skipdb", "season_audio"))


def test_only_intros_count_as_openings():
    assert openings([Candidate(T.RECAP, 0, 15_000, S.INTRODB)], DUR) == []


def test_a_listing_running_past_season_audio_never_confirms_an_opening_too_long_to_be_a_short_one():
    cands = [intro(S.SEASON_AUDIO, 0, 25_000), intro(S.INTRODB, 0, 32_000)]
    assert decide_short_opening(cands, ctx(order=SOURCE_ORDER)) is None


@pytest.mark.parametrize(
    ("start", "past_ms", "holds"),
    [(0, 5_000, False), (0, 5_001, True), (5_000, -5_000, True), (0, 15_000, True), (0, 15_001, False)],
)
def test_how_far_past_a_short_opening_a_listing_holds_it(start, past_ms, holds):
    listing = intro(S.INTRODB, start, 20_000 + past_ms)
    assert _holds_the_opening(listing, 20_000, DUR) is holds


class TestWhichSharedPart:
    AUDIO = intro(S.SEASON_AUDIO, 100_000, 200_000)

    def _shared(self, *others):
        return _part_both_have(T.INTRO, [self.AUDIO, *others], ctx(order=SOURCE_ORDER))

    def test_the_longest_is_used_not_the_latest(self):
        d = self._shared(intro(S.INTRODB, 90_000, 150_000), intro(S.SKIPDB, 170_000, 230_000))
        assert [(m.start_ms, m.end_ms) for m in d.markers] == [(100_000, 150_000)]

    def test_equally_long_parts_go_to_the_source_listed_first(self):
        d = self._shared(intro(S.SKIPDB, 50_000, 190_000), intro(S.INTRODB, 110_000, 250_000))
        first = min((S.SKIPDB, S.INTRODB), key=list(S).index)
        assert set(the_marker(d).decided_by) == {"season_audio", first.value}
