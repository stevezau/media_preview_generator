"""Which sources agree or contradict each other, and the marker agreeing sources give (rules 4, 5, 8, 13)."""

import itertools
import math
from dataclasses import replace

import pytest

from media_preview_generator.markers.decide import (
    decide,
)
from media_preview_generator.markers.decide_agreement import (
    edge_pool,
    marker_agreement,
    sort_key,
)
from media_preview_generator.markers.decide_model import (
    DecisionContext,
    DecisionStatus,
)
from media_preview_generator.markers.decide_sources import (
    SHARED_PART_REASON,
)
from media_preview_generator.markers.decision_rules import Rule
from media_preview_generator.markers.models import (
    Candidate,
    Marker,
    MarkerType,
)
from tests.markers.decision_helpers import DUR, ORDER, S, T, credits, ctx, intro, the_marker
from tests.markers.pipeline_helpers import SOURCE_ORDER


@pytest.mark.parametrize(
    ("answer", "span", "expected"),
    [
        (intro(S.SKIPDB, 10_000, 45_000), Marker(T.INTRO, 10_000, 40_000, ("x",)), (True, 5_000)),
        (intro(S.SKIPDB, 10_000, 45_001), Marker(T.INTRO, 10_000, 40_000, ("x",)), (False, 5_001)),
        (intro(S.SKIPDB, 90_000, None), Marker(T.INTRO, 10_000, DUR, ("x",)), (True, 0)),
        (credits(S.SKIPDB, 1_210_000), Marker(T.CREDITS, 1_200_000, DUR, ("x",)), (True, 10_000)),
        (credits(S.SKIPDB, 1_189_999, 1_250_000), Marker(T.CREDITS, 1_200_000, DUR, ("x",)), (False, 10_001)),
    ],
)
def test_marker_agreement_judges_the_edge_the_decision_checks(answer, span, expected):
    assert marker_agreement(answer, span, DUR) == expected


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
            assert (the_marker(d).start_ms, the_marker(d).end_ms) == detail
            assert set(the_marker(d).decided_by) == {a.value, b.value}
            assert d.proposed is None
        else:
            assert the_marker(d) is None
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
        assert the_marker(d).decided_by == ("theintrodb", "introdb", "season_audio")

    def test_two_server_markers_from_different_servers_are_one_source(self):
        cands = [
            intro(S.SERVER_MARKERS, 127_000, 157_000, "plex-1"),
            intro(S.SERVER_MARKERS, 127_500, 157_200, "emby-1"),
        ]
        d = decide(cands, ctx(), {})[T.INTRO]
        assert d.status is DecisionStatus.NO_EVIDENCE
        assert the_marker(d) is None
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
            assert (the_marker(d).start_ms, the_marker(d).end_ms) == (127_000, 157_000)
            assert the_marker(d).decided_by == ("theintrodb", "skipdb")
        else:
            assert the_marker(d) is None
            assert d.proposed == Marker(T.INTRO, 127_000, 157_000, ("theintrodb",))
            assert d.reason == "sources disagree: IntroDB/TheIntroDB, SkipDB"

    @pytest.mark.parametrize(
        ("start_b", "expected"), [(1_305_000, DecisionStatus.DECIDED), (1_305_001, DecisionStatus.NO_EVIDENCE)]
    )
    def test_credits_start_tolerance_is_10s(self, start_b, expected):
        cands = [credits(S.THEINTRODB, 1_295_000), credits(S.SKIPDB, start_b, 1_320_000)]
        d = decide(cands, ctx(), {})[T.CREDITS]
        assert d.status is expected
        if expected is DecisionStatus.DECIDED:
            assert (the_marker(d).start_ms, the_marker(d).end_ms) == (1_295_000, DUR)
            assert the_marker(d).decided_by == ("theintrodb", "skipdb")
        else:
            assert the_marker(d) is None
            assert d.proposed == Marker(T.CREDITS, 1_295_000, DUR, ("theintrodb",))
            assert d.reason == "sources disagree: IntroDB/TheIntroDB, SkipDB"

    def test_checked_edge_comes_from_highest_precedence_confirming_source(self):
        cands = [intro(S.SKIPDB, 129_000, 157_800), intro(S.THEINTRODB, 127_894, 156_824)]
        d = decide(cands, ctx(), {})[T.INTRO]
        # end (checked) is TheIntroDB's own -- it wins on precedence; start (unchecked) is the
        # later/safer of the two starts, which happens to be SkipDB's.
        assert (the_marker(d).start_ms, the_marker(d).end_ms) == (129_000, 156_824)
        assert the_marker(d).decided_by == ("theintrodb", "skipdb")

    def test_user_source_order_changes_precedence(self):
        order = ("skipdb", "theintrodb", "introdb", "chapters", "season_audio", "credits_text", "server_markers")
        cands = [intro(S.SKIPDB, 129_000, 157_800), intro(S.THEINTRODB, 127_894, 156_824)]
        d = decide(cands, ctx(order=order), {})[T.INTRO]
        assert the_marker(d).end_ms == 157_800  # skipdb now outranks theintrodb, so its own end wins

    def test_source_missing_from_user_order_falls_back_to_lowest_precedence(self):
        # season_audio is intentionally left out of the order below; it must still be usable,
        # just sorted after every source the user did rank.
        order = ("theintrodb", "skipdb")
        cands = [intro(S.THEINTRODB, 127_000, 157_000), intro(S.SEASON_AUDIO, 126_000, 158_000)]
        d = decide(cands, ctx(order=order), {})[T.INTRO]
        assert d.status is DecisionStatus.DECIDED
        assert the_marker(d).decided_by == ("theintrodb", "season_audio")

    @pytest.mark.parametrize(
        ("audio", "listing", "span"),
        [
            ((60_000, 100_000), (96_000, 105_000), (60_000, 100_000)),  # 4 s left of 40 s titles
            ((76_900, 99_600), (92_250, 99_100), (76_900, 99_600)),  # Skeleton Crew S01E04
            ((60_000, 100_000), (70_000, 101_000), (70_000, 100_000)),  # what is left is 20 s or more
            ((60_000, 78_000), (68_000, 78_000), (68_000, 78_000)),  # season audio's titles are short themselves
            ((81_000, 100_000), (87_000, 105_000), (87_000, 100_000)),  # a title card both give as short
        ],
        ids=["remnant", "skeleton-crew", "long-enough", "both-short", "under-20s-titles"],
    )
    def test_a_remnant_of_titles_season_audio_hears_whole_isnt_published(self, audio, listing, span):
        d = decide([intro(S.SEASON_AUDIO, *audio), intro(S.INTRODB, *listing)], ctx(types=(T.INTRO,)), {})[T.INTRO]
        assert (the_marker(d).start_ms, the_marker(d).end_ms) == span

    def test_agreeing_clusters_compose_checked_and_safer_edges(self):
        # start (unchecked) comes from SkipDB, the later of the two starts; end (checked)
        # comes from TheIntroDB, the source-order winner.
        cands = [intro(S.THEINTRODB, 0, 157_000), intro(S.SKIPDB, 120_000, 158_000)]
        d = decide(cands, ctx(), {})[T.INTRO]
        assert d.status is DecisionStatus.DECIDED
        assert (the_marker(d).start_ms, the_marker(d).end_ms) == (120_000, 157_000)
        assert the_marker(d).decided_by == ("theintrodb", "skipdb")
        assert d.proposed is None
        assert "sources agree" in d.reason

    def test_agreeing_clusters_compose_checked_and_safer_edges_for_credits(self):
        # start (checked) from TheIntroDB; end (unchecked) is the earlier of the two ends,
        # which is SkipDB's -- TheIntroDB's own end is None (runs to EOF).
        cands = [credits(S.THEINTRODB, 1_295_000), credits(S.SKIPDB, 1_296_000, 1_310_000)]
        d = decide(cands, ctx(), {})[T.CREDITS]
        assert d.status is DecisionStatus.DECIDED
        assert (the_marker(d).start_ms, the_marker(d).end_ms) == (1_295_000, 1_310_000)
        assert the_marker(d).decided_by == ("theintrodb", "skipdb")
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
        assert (the_marker(d).start_ms, the_marker(d).end_ms) == (1_257_000, 1_269_000)
        assert the_marker(d).decided_by == ("introdb", "server_markers")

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
        assert (the_marker(d).start_ms, the_marker(d).end_ms) == (120_000, 153_000)
        assert the_marker(d).decided_by == ("introdb", "server_markers")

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
        assert (the_marker(d).start_ms, the_marker(d).end_ms) == (30_000, 40_000)
        assert the_marker(d).decided_by == ("theintrodb", "skipdb", "server_markers")

    def test_unchecked_credits_end_comes_from_every_confirming_candidate_and_credits_its_supplier(self):
        # TheIntroDB wins the start; the importer plugin's copy (16s later, so not agreeing with TheIntroDB
        # directly) is confirmed through SkipDB and supplies the earliest end.
        cands = [
            credits(S.THEINTRODB, 1_000_000),
            credits(S.SKIPDB, 1_008_000, 1_300_000),
            credits(S.SERVER_MARKERS_IMPORTED, 1_016_000, 1_280_000, "jellyfin-1"),
        ]
        d = decide(cands, ctx(), {})[T.CREDITS]
        assert d.status is DecisionStatus.DECIDED
        assert the_marker(d) == Marker(
            T.CREDITS, 1_000_000, 1_280_000, ("theintrodb", "skipdb", "server_markers_imported")
        )
        assert d.proposed is None
        assert d.reason == "sources agree: theintrodb, skipdb, server_markers_imported"

    # Season audio with a server's own markers alone doesn't decide : TestSeasonAudioSources.
    @pytest.mark.parametrize(("first", "partner"), [(S.THEINTRODB, S.SEASON_AUDIO), (S.SKIPDB, S.SERVER_MARKERS)])
    def test_agreeing_pair_without_a_bridge_decides(self, first, partner):
        cands = [intro(first, 60_000, 100_000), intro(partner, 60_000, 100_000, "plex-1")]
        d = decide(cands, ctx(), {})[T.INTRO]
        assert d.status is DecisionStatus.DECIDED
        assert the_marker(d) == Marker(T.INTRO, 60_000, 100_000, (first.value, partner.value))
        assert d.proposed is None
        assert d.reason == f"sources agree: {first.value}, {partner.value}"

    def test_season_audio_ends_an_intro_whose_result_it_only_gave_the_start_of(self):
        # TheIntroDB (104s) agrees with both SkipDB (108s) and the pair (100s), so SkipDB wins the merged cluster.
        # Season audio is credited there for the start alone; its own end is 8 s from the result's. The pair undoes that
        # result, and the answers season audio agrees with decide.
        cands = [
            intro(S.SEASON_AUDIO, 60_000, 100_000),
            intro(S.SERVER_MARKERS, 60_000, 100_000, "plex-1"),
            intro(S.THEINTRODB, 60_000, 104_000),
            intro(S.SKIPDB, 60_000, 108_000),
        ]
        d = decide(cands, ctx(), {})[T.INTRO]
        assert d.markers == (Marker(T.INTRO, 60_000, 100_000, ("theintrodb", "season_audio", "server_markers")),)
        assert d.reason == (
            "sources agree: theintrodb, season_audio, server_markers; agreeing sources contradict the result: "
            "season audio, a server's own marker, the side season audio agrees with is used"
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
            assert (the_marker(d), d.proposed) == (marker, None)
            assert d.reason == "sources agree: skipdb, theintrodb, introdb, server_markers"
        else:
            assert (the_marker(d), d.proposed) == (None, marker)
            assert d.reason == "agreeing sources contradict the result: IntroDB/TheIntroDB, a server's own marker"

    @pytest.mark.parametrize("partner", [S.INTRODB, S.SERVER_MARKERS])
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
        assert the_marker(d) is None
        assert d.proposed == Marker(T.INTRO, 10_000, 50_000, ("theintrodb",))  # the winner's own edges
        assert d.reason == "agreeing sources disagree on the other edge"

    @pytest.mark.parametrize("source", [S.SEASON_AUDIO, S.SEASON_AUDIO_PREVIOUS], ids=["season-audio", "hint"])
    def test_composed_intro_marker_failing_sanity_decides_nothing_whatever_audio_read_the_file(self, source):
        # The audio source ranks first and wins the end (50 s); with SkipDB's later start (49 s) the composed marker
        # is 1 s long. Season audio's own 10-50 s is sane, but the two share only that 1 s: the winner's own
        # marker is proposed.
        order = (source.value, *(o for o in ORDER if o != source.value))
        own = Marker(T.INTRO, 10_000, 50_000, (source.value,))
        cands = [intro(source, 10_000, 50_000), intro(S.SKIPDB, 49_000, 52_000)]
        for given in (cands, cands[::-1]):
            d = decide(given, ctx(order=order), {})[T.INTRO]
            assert (d.status, the_marker(d), d.proposed) == (DecisionStatus.NO_EVIDENCE, None, own)
            assert d.reason == "agreeing sources disagree on the other edge"

    def test_composed_credits_marker_failing_sanity_gives_way_to_credit_texts_own_edges(self):
        # Credit text's start (1290 s, over 5 s from SkipDB's, so it supplies the start) with SkipDB's earlier end
        # (1292 s) is a 2 s marker. Credit text's own 1290 s to the end is sane: it decides with its own edges.
        own = Marker(T.CREDITS, 1_290_000, DUR, ("credits_text",))
        cands = [credits(S.CREDITS_TEXT, 1_290_000), credits(S.SKIPDB, 1_284_000, 1_292_000)]
        for given in (cands, cands[::-1]):
            d = decide(given, ctx(), {})[T.CREDITS]
            assert (d.status, the_marker(d), d.proposed) == (DecisionStatus.DECIDED, own, None)
            assert d.reason == "single source (credits_text); agreeing sources disagree on the other edge"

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
        assert (the_marker(d), d.proposed) == (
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
        assert the_marker(d).start_ms == 1_249_000
        assert "the side credit text agrees with is used" in d.reason

    def test_duplicate_candidates_from_one_source_alone_do_not_fake_independence(self):
        cands = [intro(S.THEINTRODB, 127_000, 157_000), intro(S.THEINTRODB, 127_500, 157_500)]
        d = decide(cands, ctx(), {})[T.INTRO]
        assert d.status is DecisionStatus.NO_EVIDENCE and the_marker(d) is None

    def test_duplicate_candidates_from_one_source_count_as_one_vote(self):
        cands = [
            intro(S.THEINTRODB, 127_000, 157_000),
            intro(S.THEINTRODB, 127_500, 157_500),
            intro(S.SKIPDB, 127_800, 157_800),
        ]
        d = decide(cands, ctx(), {})[T.INTRO]
        assert d.status is DecisionStatus.DECIDED
        assert the_marker(d).decided_by == ("theintrodb", "skipdb")  # the duplicate is counted once

    def test_confidence_breaks_tie_among_same_precedence_candidates(self):
        # Two candidates from the same source (tied precedence and tied Source-enum order) but
        # different confidence, plus a corroborating independent source so the cluster decides.
        # Confidence is the only thing that picks between the tied pair.
        low_confidence = Candidate(T.INTRO, 127_000, 157_000, S.THEINTRODB, confidence=0.5)
        high_confidence = Candidate(T.INTRO, 127_500, 157_500, S.THEINTRODB, confidence=0.9)
        corroborating = intro(S.SKIPDB, 127_800, 157_800)
        d = decide([low_confidence, high_confidence, corroborating], ctx(), {})[T.INTRO]
        assert d.status is DecisionStatus.DECIDED
        assert the_marker(d).end_ms == 157_500  # the higher-confidence candidate wins the tie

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
            assert the_marker(d) == Marker(T.INTRO, 60_000, 100_000, ("skipdb", "season_audio"))

    def test_source_precedence_tie_breaks_by_enum_order_before_confidence(self):
        # introdb and skipdb are both absent from this order -> tied fallback precedence. introdb comes first in the
        # Source enum, so it must win the tie even though it has far lower confidence.
        order = ("theintrodb",)
        introdb = Candidate(T.INTRO, 10_000, 40_000, S.INTRODB, confidence=0.1)
        skipdb = Candidate(T.INTRO, 10_500, 40_500, S.SKIPDB, confidence=0.99)
        d = decide([skipdb, introdb], ctx(order=order), {})[T.INTRO]
        assert d.status is DecisionStatus.DECIDED
        assert the_marker(d).end_ms == 40_000  # introdb's own end, not skipdb's
        assert the_marker(d).decided_by == ("introdb", "skipdb")

    def test_transitive_agreement_does_not_credit_a_member_that_supplies_no_edge_and_never_agrees_with_the_winner(self):
        # A agrees with B, B agrees with C, but A does not agree with C. C must not be credited
        # in decided_by just because it reached the merged evidence pool via B -- unless it also
        # happens to supply the published (unchecked) edge, which is a separate rule and not
        # the case here: C's own end (1_320_000) is later than the winner's (1_310_000), so it
        # does not supply the earliest-end edge either.
        a = Candidate(T.CREDITS, 1_000_000, 1_310_000, S.THEINTRODB)
        b = Candidate(T.CREDITS, 1_008_000, 1_312_000, S.SKIPDB)
        c = Candidate(T.CREDITS, 1_016_000, 1_320_000, S.SERVER_MARKERS_IMPORTED)
        d = decide([a, b, c], ctx(), {})[T.CREDITS]
        assert d.status is DecisionStatus.DECIDED
        assert (the_marker(d).start_ms, the_marker(d).end_ms) == (1_000_000, 1_310_000)
        assert the_marker(d).decided_by == ("theintrodb", "skipdb")  # the server's copy excluded

    def test_server_marker_ranked_first_never_supplies_the_time(self):
        # Even when the user's own order ranks server markers first, they still can't supply a
        # time -- only confirm one.
        order = ("server_markers", "theintrodb", "introdb", "skipdb", "season_audio", "credits_text", "chapters")
        cands = [intro(S.SERVER_MARKERS, 127_000, 157_000, "plex-1"), intro(S.THEINTRODB, 127_500, 157_500)]
        d = decide(cands, ctx(order=order), {})[T.INTRO]
        assert d.status is DecisionStatus.DECIDED
        assert (the_marker(d).start_ms, the_marker(d).end_ms) == (127_500, 157_500)  # theintrodb's own edges
        assert the_marker(d).decided_by == ("server_markers", "theintrodb")  # decided_by still follows the order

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
        assert (the_marker(d), d.proposed) == (marker, None)

    @pytest.mark.parametrize("reverse", [False, True])
    def test_an_agreeing_server_marker_gives_a_crowd_intro_over_a_cold_open_a_later_start(self, reverse):
        cands = [intro(S.INTRODB, 0, 95_000), intro(S.SERVER_MARKERS, 62_000, 94_500, "plex-1")]
        d = decide(cands[:: -1 if reverse else 1], ctx(), {})[T.INTRO]
        assert the_marker(d) == Marker(T.INTRO, 62_000, 95_000, ("introdb", "server_markers"))

    def test_server_markers_alone_never_supply_both_edges(self):
        # Plex and an imported copy agree, but neither is a source that may publish: nothing is decided, with no crash
        # on a cluster that has no non-server member.
        cands = [
            intro(S.SERVER_MARKERS, 62_000, 95_000, "plex-1"),
            intro(S.SERVER_MARKERS_IMPORTED, 62_000, 95_500, "jellyfin-1"),
        ]
        d = decide(cands, ctx(), {})[T.INTRO]
        assert d.status is DecisionStatus.NO_EVIDENCE
        assert the_marker(d) is None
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
        assert the_marker(d) == Marker(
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
        assert (d.status, the_marker(d)) == (DecisionStatus.NO_EVIDENCE, None)
        assert d.proposed == Marker(T.INTRO, 105_272, 194_986, ("chapters",))
        assert d.reason == reason

    def test_starts_exactly_5s_apart_back_each_other(self):
        # A start only one source has (80 s) gives way to the later of two 5 s apart.
        cands = [intro(S.SKIPDB, 60_000, 90_000), intro(S.INTRODB, 65_000, 90_000), intro(S.THEINTRODB, 80_000, 90_000)]
        assert the_marker(decide(cands, ctx(), {})[T.INTRO]).start_ms == 65_000

    def test_an_imported_copy_of_another_database_backs_a_start(self):
        copy = replace(intro(S.SERVER_MARKERS_IMPORTED, 60_000, 90_000, "jf-1"), copied_from="skipdb")
        cands = [copy, intro(S.THEINTRODB, 61_000, 90_000), intro(S.SEASON_AUDIO, 80_000, 90_000)]
        assert the_marker(decide(cands, ctx(), {})[T.INTRO]).start_ms == 61_000

    @pytest.mark.parametrize(
        ("listed_start", "audio", "start"),
        [
            (47_500, (7_500, 67_500), 47_500),  # 20 s are left: enough to be the titles
            (47_501, (7_500, 67_500), 7_500),  # under 20 s left: season audio's start
            (46_000, (41_000, 64_000), 46_000),  # season audio only 5 s earlier
            (46_000, (40_999, 64_000), 40_999),  # more than 5 s earlier
            (46_000, (26_000, 46_000), 46_000),  # doesn't agree on the end
        ],
        ids=["20s-left", "under-20s-left", "5s-earlier", "over-5s-earlier", "other-end"],
    )
    def test_an_agreed_intro_left_under_20s_takes_season_audios_earlier_start(self, listed_start, audio, start):
        end = 67_500 if listed_start > 47_000 else 64_000
        cands = [intro(S.THEINTRODB, listed_start, end), intro(S.SEASON_AUDIO, *audio)]
        d = decide(cands, ctx(), {})[T.INTRO]
        assert (the_marker(d).start_ms if d.markers else start) == start

    def test_season_audio_heard_for_exactly_20s_gives_the_start_back(self):
        cands = [intro(S.THEINTRODB, 10_000, 20_001), intro(S.SEASON_AUDIO, 1_999, 21_999)]
        assert the_marker(decide(cands, ctx(), {})[T.INTRO]).start_ms == 1_999

    def test_clusters_whose_ends_are_exactly_5s_apart_dont_conflict(self):
        # Two agreeing pairs share the middle answer; their winners end at 95 s and 100 s.
        cands = [intro(S.THEINTRODB, 60_000, 95_000), intro(S.SKIPDB, 60_000, 100_000)]
        d = decide([*cands, intro(S.SERVER_MARKERS, 60_000, 105_000, "plex")], ctx(), {})[T.INTRO]
        assert (d.status, the_marker(d).end_ms) == (DecisionStatus.DECIDED, 95_000)

    def test_the_more_confident_of_two_credit_text_answers_gives_its_own_edges(self):
        # The composed marker fails: IntroDB's start is after credit text's end.
        cands = [
            Candidate(T.CREDITS, 1_140_000, DUR, S.INTRODB),
            Candidate(T.CREDITS, 1_142_500, 1_147_500, S.CREDITS_TEXT, confidence=0.5),
            Candidate(T.CREDITS, 1_137_500, 1_142_500, S.CREDITS_TEXT),
        ]
        d = decide(cands, ctx(), {})[T.CREDITS]
        assert [(m.start_ms, m.end_ms) for m in d.markers] == [(1_137_500, 1_142_500)]

    def test_of_two_credit_text_starts_agreeing_answers_take_the_later(self):
        cands = [credits(S.CREDITS_TEXT, 1_026_000), credits(S.SERVER_MARKERS, 1_027_000, origin="plex-1")]
        cands += [credits(S.CREDITS_TEXT, 1_055_000), credits(S.SKIPDB, 1_056_000)]
        assert the_marker(decide(cands, ctx(), {})[T.CREDITS]).start_ms == 1_055_000

    def test_a_season_audio_answer_doesnt_shield_an_intro_no_chapter_gave(self):
        cands = [intro(S.INTRODB, 60_000, 100_000), intro(S.SEASON_AUDIO, 60_000, 100_000)]
        cands += [intro(S.SERVER_MARKERS, 60_000, 150_000, "plex"), intro(S.SEASON_AUDIO_PREVIOUS, 60_000, 150_000)]
        d = decide(cands, ctx(order=SOURCE_ORDER), {}, settle_intro=False)[T.INTRO]
        assert (d.status, d.rule) == (DecisionStatus.NO_EVIDENCE, Rule.RESULT_CONTRADICTED)

    def test_a_lone_answers_proposal_is_the_latest_credits_start(self):
        # The two ends differ too: the start decides which is the shorter skip.
        cands = [credits(S.SKIPDB, 1_100_000, 1_200_000), credits(S.SKIPDB, 1_250_000)]
        d = decide(cands, ctx(), {})[T.CREDITS]
        assert (d.status, d.proposed.start_ms) == (DecisionStatus.NO_EVIDENCE, 1_250_000)

    def test_an_agreeing_pair_that_leaves_no_marker_is_no_contradiction_to_settle(self):
        cands = [Candidate(T.CREDITS, 1_042_500, 1_047_500, S.SERVER_MARKERS_IMPORTED, copied_from="aniskip")]
        d = decide([*cands, credits(S.SKIPDB, 1_045_000, 1_075_000)], ctx(), {})[T.CREDITS]
        assert (d.status, d.rule) == (DecisionStatus.NO_EVIDENCE, Rule.AGREEING_OTHER_EDGE_DISAGREES)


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
        # The conflict is settled by what the agreeing answers have in common (IntroDB's 111 agrees with no other
        # source).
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
        assert the_marker(d) is None
        assert d.proposed == Marker(T.INTRO, 60_000, 100_000, ("chapters",))
        assert d.reason == "chapters contradicted by agreeing sources: SkipDB, a server's own marker"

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
        assert (d.status, the_marker(d)) == (DecisionStatus.NO_EVIDENCE, None)
        assert d.proposed == Marker(T.INTRO, 121_000, 150_000, ("theintrodb", "server_markers"))
        assert d.reason == "agreeing sources conflict: IntroDB/TheIntroDB vs SkipDB"

    def test_permutation_invariance_of_overlapping_windows(self):
        # Two overlapping windows (sharing the server marker and one SkipDB candidate) that
        # agree with each other -- must merge into the same single decision regardless of the
        # order the 4 candidates are given in (24 = 4! permutations).
        base = [
            intro(S.SKIPDB, 60_000, 105_000),
            intro(S.SKIPDB, 60_000, 109_000),
            intro(S.SERVER_MARKERS, 60_000, 107_000, "plex-1"),
            intro(S.SKIPDB, 60_000, 111_000),
        ]
        results = set()
        for perm in itertools.permutations(base):
            d = decide(list(perm), ctx(), {})[T.INTRO]
            results.add((d.status, the_marker(d), d.proposed, d.reason))
        assert len(results) == 1
        ((status, marker, proposed, _reason),) = results
        assert status is DecisionStatus.DECIDED
        assert proposed is None
        assert (marker.start_ms, marker.end_ms) == (60_000, 105_000)
        assert marker.decided_by == ("skipdb", "server_markers")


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
        d = decide(cands, ctx(), {})[T.INTRO]
        assert d.status is DecisionStatus.DECIDED
        assert (the_marker(d).start_ms, the_marker(d).end_ms) == (120, 33_600)
        assert set(the_marker(d).decided_by) == {online.value, "season_audio"}

    def test_agreeing_sources_that_dont_read_the_file_keep_the_online_end(self):
        # A server's own marker never supplies an edge (rule 7), and it doesn't read this file for us either.
        cands = [intro(S.INTRODB, 0, 30_000), intro(S.SERVER_MARKERS, 0, 33_000, origin="plex-1")]
        d = decide(cands, ctx(), {})[T.INTRO]
        assert (d.status, the_marker(d).end_ms) == (DecisionStatus.DECIDED, 30_000)

    def test_the_contradiction_check_reads_the_files_end_too(self):
        # Chapters say 0-35.5 s. IntroDB and season audio agree on the intro; composed with IntroDB's end (30.0) they
        # "contradicted" the chapter by 5.5 s, with season audio's (33.6) they don't.
        cands = [intro(S.CHAPTERS, 0, 35_500), *self.SOUTH_PARK]
        d = decide(cands, ctx(), {})[T.INTRO]
        assert d.status is DecisionStatus.DECIDED
        assert the_marker(d).end_ms == 35_500

    def test_credits_keep_the_online_start(self):
        # Credits' checked edge is the start: the rule leaves them to the source order (IntroDB above credit text), up
        # to the second credit text can tell apart.
        cands = [credits(S.INTRODB, 1_250_000), credits(S.CREDITS_TEXT, 1_251_000)]
        d = decide(cands, ctx(), {})[T.CREDITS]
        assert d.status is DecisionStatus.DECIDED
        assert the_marker(d).start_ms == 1_250_000


class TestAPartialSeasonMatchDoesntSetTheStart:
    """Rule 4 (Game of Thrones S03E04/E09: the season split over three disks, two episodes matched
    with each other alone at 63-112 s of a 5-112 s title sequence IntroDB had right)."""

    @pytest.mark.parametrize(
        ("label", "audio_start", "start"),
        [
            ("1/1", 63_406, 6_000),
            ("1/2", 63_406, 6_000),
            ("2/4", 63_406, 63_406),  # more episodes share it: the opening's start
            ("1/1", 21_000, 21_000),  # 15 s after: an ordinary disagreement on the start
            ("1/1", 21_001, 6_000),
        ],
        ids=["one-of-one", "one-of-two", "two-of-four", "15-s", "15.001-s"],
    )
    def test_season_audio_one_other_episode_supports_leaves_an_earlier_agreeing_start(self, label, audio_start, start):
        cands = [intro(S.INTRODB, 6_000, 113_000), intro(S.SEASON_AUDIO, audio_start, 112_075, label)]
        d = decide(cands, ctx(), {})[T.INTRO]
        assert d.status is DecisionStatus.DECIDED
        assert the_marker(d) == Marker(T.INTRO, start, 112_075, ("introdb", "season_audio"))

    def test_a_servers_marker_starting_earlier_never_moves_it(self):
        cands = [
            intro(S.SKIPDB, 60_000, 113_000),
            intro(S.SEASON_AUDIO, 63_406, 112_075, "1/1"),
            intro(S.SERVER_MARKERS, 6_000, 112_500, "plex-1"),
        ]
        d = decide(cands, ctx(), {})[T.INTRO]
        assert the_marker(d).start_ms == 63_406  # SkipDB starts only 3.4 s earlier; the server's marker never counts


class TestAChapterThatAgreesDoesntLoosenTheStart:
    """The chapter is one of the answers the start is picked from, under the same two rules (rule 4)."""

    CHAPTER = {(64_000, 160_000): (60_000, 160_000), (5_000, 112_000): (5_000, 112_000)}

    @pytest.mark.parametrize(
        ("cands", "span"),
        [
            (
                [
                    intro(S.INTRODB, 93_000, 161_000),
                    intro(S.SKIPDB, 60_000, 160_000),
                    intro(S.SEASON_AUDIO, 64_000, 159_000, "8/9"),
                ],
                (64_000, 160_000),
            ),
            ([intro(S.INTRODB, 5_000, 112_000), intro(S.SEASON_AUDIO, 63_000, 112_000, "1/2")], (5_000, 112_000)),
        ],
        ids=["a-start-one-source-has", "a-part-two-episodes-share"],
    )
    def test_an_agreeing_chapter_never_makes_the_start_later(self, cands, span):
        chapter = intro(S.CHAPTERS, *self.CHAPTER[span])
        d = decide([chapter, *cands], ctx(), {})[T.INTRO]
        assert d.status is DecisionStatus.DECIDED
        assert (the_marker(d).start_ms, the_marker(d).end_ms) == span


class TestAgreedIntroStart:
    """Where an agreed intro starts: no later than the sources have it together."""

    DUR = 2_700_000
    FILM = 24000 / 1001

    def _intro(self, *found, frame_rate=None):
        c = [Candidate(MarkerType.INTRO, s * 1000, e * 1000, source) for source, s, e in found]
        ctx = DecisionContext(self.DUR, False, frozenset({MarkerType.INTRO}), SOURCE_ORDER, frame_rate=frame_rate)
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
        assert the_marker(decided).start_ms == start_s * 1000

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
        assert (the_marker(decided).start_ms, the_marker(decided).end_ms) == (span_s[0] * 1000, span_s[1] * 1000)

    def test_a_listed_start_that_fails_the_checks_is_not_kept(self):
        # Listed after 35 % of the file, where one source can't put an intro; at the file's own speed it is before that.
        found = [
            Candidate(MarkerType.INTRO, 351_000, 381_000, S.THEINTRODB),
            Candidate(MarkerType.INTRO, 349_000, 365_000, S.SKIPDB),
        ]
        x = DecisionContext(1_000_000, False, frozenset({MarkerType.INTRO}), SOURCE_ORDER, frame_rate=25.0)
        decided = decide(found, x, {})[MarkerType.INTRO]
        assert decided.status is DecisionStatus.DECIDED
        assert the_marker(decided).start_ms == 349_000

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
        assert the_marker(decided).start_ms == pytest.approx(start_s * 1000, abs=100)


@pytest.mark.parametrize(("second_start", "kept"), [(65_000, 2), (65_001, 3)], ids=["5-s-apart", "further"])
def test_an_intro_start_is_backed_by_another_source_within_5_s(second_start, kept):
    """With no start backed, every one stays in the running."""
    answers = [
        intro(S.INTRODB, 40_000, 90_000),
        intro(S.SKIPDB, 60_000, 90_000),
        intro(S.THEINTRODB, second_start, 90_000),
    ]
    assert edge_pool(T.INTRO, answers) == answers[-kept:]


def test_the_previous_seasons_audio_does_not_make_this_seasons_a_partial_match():
    """Both are one method, so an earlier start of last season's says nothing about this season's one-episode match."""
    this_season = intro(S.SEASON_AUDIO, 60_000, 90_000, "1/1")
    previous = intro(S.SEASON_AUDIO_PREVIOUS, 20_000, 90_000)
    assert this_season in edge_pool(T.INTRO, [this_season, previous])


def test_of_two_answers_alike_otherwise_the_one_without_an_end_ranks_first():
    """So the pick between two servers never depends on the order their answers arrived in."""
    open_ended = credits(S.SERVER_MARKERS, 1_200_000, None, "plex-a")
    stated = credits(S.SERVER_MARKERS, 1_200_000, DUR, "plex-b")
    for given in ([open_ended, stated], [stated, open_ended]):
        assert sorted(given, key=sort_key(ctx())) == [open_ended, stated]
