"""The order of the rules: locks and turned-off types, intro against recap, stale server markers, published markers."""

from dataclasses import replace

import pytest

from media_preview_generator.marker_types import Candidate, Marker
from media_preview_generator.markers import decide as decide_module
from media_preview_generator.markers import decide_model
from media_preview_generator.markers.decide import (
    answer_outcomes,
    decide,
)
from media_preview_generator.markers.decide_model import (
    DecisionContext,
    DecisionStatus,
    TypeDecision,
    sanity_problem,
)
from media_preview_generator.markers.decision_rules import Rule
from tests.markers.decision_helpers import DUR, S, T, credits, ctx, intro, the_marker
from tests.markers.pipeline_helpers import SOURCE_ORDER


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
        assert d.status is DecisionStatus.DISABLED and the_marker(d) is None

    def test_locked_value_of_wrong_type_is_ignored_not_treated_as_a_lock(self):
        # A corrupt/legacy value under the key must not crash or silently "decide" with garbage --
        # fall through to the normal candidate-based decision as if nothing were locked.
        locked = {T.INTRO: "not-a-marker"}
        d = decide([intro(S.CHAPTERS, 11000, 37000)], ctx(), locked)[T.INTRO]
        assert d.status is DecisionStatus.DECIDED
        assert the_marker(d).decided_by == ("chapters",)
        assert the_marker(d).start_ms == 11000

    def test_locked_value_with_mismatched_type_for_its_key_is_ignored(self):
        # The value under T.INTRO is itself a real Marker, just the wrong type -- must not be
        # treated as an intro lock either.
        locked = {T.INTRO: (Marker(T.CREDITS, 1000, 30000, ("user",), locked=True),)}
        d = decide([intro(S.CHAPTERS, 11_000, 37_000)], ctx(), locked)[T.INTRO]
        assert d.status is DecisionStatus.DECIDED
        assert the_marker(d).decided_by == ("chapters",)

    def test_all_four_types_always_present_in_result(self):
        assert set(decide([], ctx(), {})) == set(T)

    def test_a_decision_from_the_files_own_answers_isnt_marked_as_told_by_others(self):
        d = decide([intro(S.CHAPTERS, 60_000, 90_000)], ctx(), {})[T.INTRO]
        assert d.told_by_others is False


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
            assert (the_marker(out[T.INTRO]), the_marker(out[T.RECAP])) == (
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

    @pytest.mark.parametrize(
        ("intro_sources", "intro_status"),
        [
            ((S.SEASON_AUDIO, S.INTRODB), DecisionStatus.DECIDED),
            ((S.INTRODB, S.SKIPDB), DecisionStatus.NO_EVIDENCE),
        ],
        ids=["season-audio-and-a-database", "databases-only"],
    )
    def test_a_recap_chapter_gives_way_to_an_intro_heard_here_without_any_intro_chapter(
        self, intro_sources, intro_status
    ):
        first, second = intro_sources
        cands = [
            intro(first, 10_500, 89_200, "8/9" if first is S.SEASON_AUDIO else ""),
            intro(second, 10_500, 90_400),
            Candidate(T.RECAP, 12_900, 111_400, S.CHAPTERS),
        ]
        out = decide(cands, ctx(types=(T.INTRO, T.RECAP)), {})
        assert out[T.INTRO].status is intro_status
        assert out[T.RECAP].status is DecisionStatus.NO_EVIDENCE

    def test_locked_marker_is_never_demoted_by_overlap(self):
        locked = {T.INTRO: (Marker(T.INTRO, 0, 40_000, ("user",), locked=True),)}
        cands = [Candidate(T.RECAP, 30_000, 70_000, S.CHAPTERS)]
        out = decide(cands, ctx(types=(T.INTRO, T.RECAP)), locked)
        assert out[T.INTRO].status is DecisionStatus.DECIDED and the_marker(out[T.INTRO]).locked is True
        assert out[T.RECAP].status is DecisionStatus.NO_EVIDENCE  # the unlocked side is still demoted
        assert out[T.RECAP].proposed == Marker(T.RECAP, 30_000, 70_000, ("chapters",))

    def test_lock_forces_locked_true_even_if_the_caller_forgot(self):
        # A caller-supplied lock must never be demoted by the overlap checks just because they
        # forgot to also set Marker.locked=True on the value itself.
        locked = {T.INTRO: (Marker(T.INTRO, 0, 40_000, ("user",)),)}  # locked=False, the dataclass default
        cands = [Candidate(T.RECAP, 30_000, 70_000, S.CHAPTERS)]
        out = decide(cands, ctx(types=(T.INTRO, T.RECAP)), locked)
        assert out[T.INTRO].status is DecisionStatus.DECIDED and the_marker(out[T.INTRO]).locked is True
        assert out[T.RECAP].status is DecisionStatus.NO_EVIDENCE  # the unlocked side is still demoted

    def test_locked_recap_overlapping_a_decided_intro_is_never_demoted(self):
        locked = {T.RECAP: (Marker(T.RECAP, 30_000, 70_000, ("user",), locked=True),)}
        cands = [intro(S.CHAPTERS, 0, 40_000)]
        out = decide(cands, ctx(types=(T.INTRO, T.RECAP)), locked)
        assert out[T.RECAP].status is DecisionStatus.DECIDED and the_marker(out[T.RECAP]).locked is True
        assert out[T.INTRO].status is DecisionStatus.NO_EVIDENCE
        assert out[T.INTRO].proposed == Marker(T.INTRO, 0, 40_000, ("chapters",))

    def test_a_recap_chapter_stays_only_beside_an_intro_two_sources_back(self):
        # Season audio alone is one source: the recap it overlaps doesn't give way, so both are left out.
        x = ctx(types=(T.INTRO, T.RECAP))
        out = decide([Candidate(T.RECAP, 0, 60_000, S.CHAPTERS), intro(S.SEASON_AUDIO, 30_000, 70_000)], x, {})
        assert (out[T.INTRO].rule, out[T.RECAP].rule) == (Rule.INTRO_RECAP_OVERLAP,) * 2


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
        # A lone SkipDB intro, once "Needs review", now decides nothing; the marker it published before stays while
        # SkipDB's answer still agrees with it and nothing newer disagrees.
        skipdb = Candidate(T.INTRO, 60_000, 90_000, S.SKIPDB)
        today = decide([skipdb], ctx(), {})[T.INTRO]
        assert (today.status, the_marker(today)) == (DecisionStatus.NO_EVIDENCE, None)
        assert today.reason == "only SkipDB has the intro; an online answer needs a check against the file"
        kept = self._keep(today, self.INTRO, [skipdb])
        assert kept.status is DecisionStatus.DECIDED
        assert (the_marker(kept).start_ms, the_marker(kept).end_ms, the_marker(kept).decided_by) == (
            60_000,
            90_000,
            ("skipdb",),
        )
        assert kept.proposed is None
        assert kept.reason.startswith(decide_model.KEPT_BEFORE_RULE_CHANGE)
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


def test_a_marker_every_never_alone_source_decided_together_still_needs_the_files_check():
    sources = (S.SERVER_MARKERS, S.SERVER_MARKERS_IMPORTED, S.INTRODB, S.THEINTRODB, S.SKIPDB)
    sources += (S.SEASON_AUDIO_PREVIOUS,)
    published = Marker(T.INTRO, 60_000, 90_000, tuple(s.value for s in sources))
    undecided = TypeDecision(T.INTRO, DecisionStatus.NO_EVIDENCE, (), None, "why")
    out = decide_module.keep_published(
        undecided,
        published,
        candidates=[intro(S.SKIPDB, 60_000, 90_000)],
        changed=(),
        duration_ms=DUR,
        read_by=(S.SEASON_AUDIO,),
    )
    assert out is undecided


@pytest.mark.parametrize(
    "lock",
    [[Marker(T.INTRO, 1_000, 30_000, ("user",))], (), (Marker(T.INTRO, 1_000, 30_000, ("user",)), "junk")],
    ids=["a-list", "empty", "holds-a-non-marker"],
)
def test_a_lock_that_isnt_a_non_empty_tuple_of_markers_is_ignored(lock):
    assert decide([], ctx(), {T.INTRO: lock})[T.INTRO].status is DecisionStatus.NO_EVIDENCE


class TestAnswerOutcomes:
    """``answer_outcomes``: what the file page says each stored answer did."""

    FILM = 24000 / 1001

    @staticmethod
    def _outcomes(cands, context, mtype):
        return answer_outcomes(cands, context, decide(cands, context, {}))[mtype]

    def _early(self, online, order=SOURCE_ORDER):
        context = DecisionContext(DUR, False, frozenset({T.CREDITS}), order, credits_scan_window_ms=600_000)
        text = credits(S.CREDITS_TEXT, 900_000)
        # The decision sees the sources turned on; the file page is told about every stored answer.
        decisions = decide([c for c in (text, online) if c.source.value in order], context, {})
        return context, text, answer_outcomes([text, online], context, decisions)[T.CREDITS][0]

    def test_early_credits_two_sources_confirm_show_as_used(self):
        assert self._early(credits(S.SKIPDB, 901_000))[2]["kind"] == "used"

    def test_confirmed_early_credits_were_read_even_where_nothing_was_decided(self):
        context = DecisionContext(DUR, False, frozenset({T.CREDITS}), SOURCE_ORDER, credits_scan_window_ms=600_000)
        cands = [credits(S.CREDITS_TEXT, 900_000), credits(S.SKIPDB, 901_000)]
        stored = {T.CREDITS: TypeDecision(T.CREDITS, DecisionStatus.NO_EVIDENCE, (), None, "stored reason")}
        records = answer_outcomes(cands, context, stored)[T.CREDITS]
        # Weighed and undecided, not failing the position rule.
        assert [r["why"] for r in records] == ["stored reason"] * 2

    @pytest.mark.parametrize("why_left_out", ["stale", "turned-off"])
    def test_an_answer_left_out_of_the_decision_confirms_nothing_on_the_file_page(self, why_left_out):
        online = replace(credits(S.SKIPDB, 901_000), stale=why_left_out == "stale")
        order = tuple(s for s in SOURCE_ORDER if why_left_out == "stale" or s != "skipdb")
        context, text, record = self._early(online, order)
        assert (record["kind"], record["why"]) == ("set_aside", sanity_problem(text, context))

    def test_an_answer_read_at_the_other_speed_is_judged_at_the_times_it_was_read_at(self):
        context = DecisionContext(2_700_000, False, frozenset({T.INTRO}), SOURCE_ORDER, frame_rate=25.0)
        cands = [intro(S.THEINTRODB, 362_000, 455_000), intro(S.SERVER_MARKERS, 341_000, 432_000)]
        record = self._outcomes(cands, context, T.INTRO)[0]
        assert record["kind"] == "used"
        assert "start" in record["edges"]
        assert record["gap_ms"] <= 5_000

    @pytest.mark.parametrize(
        ("unreadable", "read_at_the_other_speed"),
        [(S.SKIPDB, True), (S.SKIPDB, False), (S.THEINTRODB, False)],
        ids=["another-source-beside-a-moved-answer", "another-source", "its-own-source"],
    )
    def test_an_answer_that_fails_the_checks_borrows_no_other_answers_times(self, unreadable, read_at_the_other_speed):
        frame_rate = self.FILM if read_at_the_other_speed else None
        context = DecisionContext(2_700_000, False, frozenset({T.INTRO}), SOURCE_ORDER, frame_rate=frame_rate)
        # Within 5 s as they are; at the other speed the ends may be further apart.
        server_end = 136_000 if read_at_the_other_speed else 133_000
        cands = [intro(S.THEINTRODB, 20_000, 130_000), intro(S.SERVER_MARKERS, 19_000, server_end)]
        cands.append(intro(unreadable, 50_000, 51_000))
        assert self._outcomes(cands, context, T.INTRO)[-1]["kind"] == "set_aside"

    def test_an_answer_that_fails_the_checks_doesnt_show_the_same_sources_moved_times(self):
        context = DecisionContext(2_700_000, False, frozenset({T.INTRO}), SOURCE_ORDER, frame_rate=25.0)
        moved, too_short = intro(S.THEINTRODB, 362_000, 455_000), intro(S.THEINTRODB, 50_000, 51_000)
        cands = [moved, intro(S.SERVER_MARKERS, 341_000, 432_000), too_short]
        first, _server, last = self._outcomes(cands, context, T.INTRO)
        assert first["kind"] == "used"
        assert (last["kind"], last.get("why")) == ("set_aside", sanity_problem(too_short, context))

    def test_an_answer_timed_on_another_release_says_why_it_was_set_aside(self):
        context = ctx(order=SOURCE_ORDER)
        cands = [intro(S.INTRODB, 60_000, 120_000), intro(S.SEASON_AUDIO, 100_000, 160_000)]
        record = self._outcomes(cands, context, T.INTRO)[0]
        assert record["kind"] == "set_aside"
        assert record["why"]
