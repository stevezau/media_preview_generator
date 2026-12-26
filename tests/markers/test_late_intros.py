"""Intros that start after 35% of the file (#630): accepted on two separate proofs, ending before the credits."""

from __future__ import annotations

from dataclasses import replace

import pytest

from media_preview_generator.markers.decide import (
    END_TITLE_BEFORE_CREDITS_MS,
    LATE_SOURCES_REASON,
    decide,
    late_intro,
    rests_on_an_intro_chapter,
    with_late_intro,
)
from media_preview_generator.markers.decide_chapters import (
    chapter_over_story,
)
from media_preview_generator.markers.decide_model import (
    DecisionContext,
    DecisionStatus,
    TypeDecision,
)
from media_preview_generator.markers.decide_sources import (
    LATE_NEEDS_PROOF_REASON,
)
from media_preview_generator.markers.decision_rules import Rule
from media_preview_generator.markers.models import Candidate, Marker, MarkerType, Source
from tests.markers.pipeline_helpers import SOURCE_ORDER

T = MarkerType
S = Source
DUR = 3_600_000


def ctx(*, types=(T.INTRO, T.CREDITS, T.RECAP), order=SOURCE_ORDER, duration=DUR):
    return DecisionContext(duration, False, frozenset(types), order)


def intro(src, start, end, **kwargs):
    return Candidate(T.INTRO, start, end, src, **kwargs)


def credits(src, start, end=None, **kwargs):
    return Candidate(T.CREDITS, start, end, src, **kwargs)


def recap(src, start, end):
    return Candidate(T.RECAP, start, end, src)


def at(percent: float, length_ms: int = 60_000) -> tuple[int, int]:
    start = int(DUR * percent / 100)
    return start, start + length_ms


def late(cands, context=None, locked=None, heard=None, named=None):
    context = context or ctx()
    decisions = decide(cands, context, locked or {})
    return late_intro(cands, context, decisions, heard, named)


PAIRS = [
    (S.INTRODB, S.SKIPDB),
    (S.THEINTRODB, S.CHAPTERS),
    (S.SKIPDB, S.CHAPTERS),
    (S.INTRODB, S.SERVER_MARKERS),
    (S.SKIPDB, S.SERVER_MARKERS),
    (S.CHAPTERS, S.SERVER_MARKERS),
]


class TestTwoProofs:
    # One position for every pair, and one far into the file: past 35%, where it lies changes nothing.
    @pytest.mark.parametrize(
        ("first", "second", "percent"),
        [*((*pair, 55) for pair in PAIRS), (*PAIRS[0], 85)],
        ids=lambda value: getattr(value, "value", value),
    )
    def test_two_separate_sources_are_accepted_wherever_they_are(self, first, second, percent):
        start, end = at(percent)
        found = late([intro(first, start, end), intro(second, start + 500, end + 500)])
        assert found is not None and found.status is DecisionStatus.DECIDED
        marker = found.markers[0]
        assert (marker.start_ms, marker.end_ms) == pytest.approx((start, end), abs=600)
        assert set(marker.decided_by) == {first.value, second.value}
        assert found.reason == LATE_SOURCES_REASON + ", ".join(marker.decided_by)

    @pytest.mark.parametrize("source", [S.INTRODB, S.THEINTRODB, S.SKIPDB, S.CHAPTERS, S.SERVER_MARKERS])
    def test_one_proof_is_refused(self, source):
        cands = [intro(source, *at(55))]
        assert late(cands) is None
        decision = decide(cands, ctx(), {})[T.INTRO]
        assert (decision.status, decision.reason) == (DecisionStatus.NO_EVIDENCE, LATE_NEEDS_PROOF_REASON)

    def test_introdb_and_theintrodb_are_one_proof(self):
        start, end = at(55)
        assert late([intro(S.INTRODB, start, end), intro(S.THEINTRODB, start + 700, end + 700)]) is None

    @pytest.mark.parametrize("apart", [0, 16, 49, 60])
    def test_copies_are_one_proof(self, apart):
        start, end = at(55)
        cands = [intro(S.INTRODB, start, end), intro(S.SKIPDB, start + apart, end + apart)]
        cands.append(intro(S.SERVER_MARKERS, start, end + apart))
        assert late(cands) is None

    def test_times_a_little_apart_are_two_proofs(self):
        start, end = at(55)
        assert late([intro(S.INTRODB, start, end), intro(S.SKIPDB, start + 200, end + 200)]) is not None

    def test_a_third_independent_source_beside_two_copies_counts(self):
        start, end = at(55)
        cands = [intro(S.INTRODB, start, end), intro(S.SKIPDB, start, end), intro(S.CHAPTERS, start + 900, end + 900)]
        assert late(cands) is not None

    def test_two_conflicting_pairs_decide_nothing(self):
        (a, b), (c, d) = at(45), at(70)
        cands = [intro(S.INTRODB, a, b), intro(S.SKIPDB, a + 300, b + 300)]
        cands += [intro(S.CHAPTERS, c, d), intro(S.SERVER_MARKERS, c + 300, d + 300)]
        assert late(cands) is None

    @pytest.mark.parametrize(
        "bad",
        [
            (2_000_000, 2_001_000),  # too short
            (2_000_000, 2_400_000),  # too long
            (3_500_000, DUR),  # runs to the end of the file
        ],
    )
    def test_the_other_sanity_checks_stay(self, bad):
        assert late([intro(S.INTRODB, *bad), intro(S.SKIPDB, bad[0] + 300, bad[1])]) is None

    def test_season_audios_stored_answers_take_no_part(self):
        start, end = at(55)
        assert late([intro(S.INTRODB, start, end), intro(S.SEASON_AUDIO, start + 300, end + 300)]) is None

    def test_off_types_stay_off(self):
        start, end = at(55)
        cands = [intro(S.INTRODB, start, end), intro(S.SKIPDB, start + 300, end + 300)]
        assert late(cands, ctx(types=(T.CREDITS,))) is None

    def test_a_user_lock_stays(self):
        start, end = at(55)
        cands = [intro(S.INTRODB, start, end), intro(S.SKIPDB, start + 300, end + 300)]
        locked = {T.INTRO: (Marker(T.INTRO, 1000, 30_000, ("user",), locked=True),)}
        assert late(cands, locked=locked) is None


class TestCredits:
    START, END = at(55)
    PAIR = [intro(S.INTRODB, START, END), intro(S.SKIPDB, START + 300, END + 300)]

    def _with(self, *extra, context=None, locked=None):
        return late([*self.PAIR, *extra], context, locked)

    def test_ends_before_the_credits(self):
        assert self._with(credits(S.CHAPTERS, 3_400_000)) is not None

    def test_touches_the_credits_within_five_seconds(self):
        locked = {T.CREDITS: (Marker(T.CREDITS, self.END - 4_000, DUR, ("user",), locked=True),)}
        assert self._with(locked=locked) is not None

    def test_runs_into_the_decided_credits(self):
        locked = {T.CREDITS: (Marker(T.CREDITS, self.END - 6_000, DUR, ("user",), locked=True),)}
        assert self._with(locked=locked) is None

    def test_undecided_credits_with_a_sane_start_after_the_intro_count(self):
        # A lone online credits answer is undecided and ends before the intro does.
        assert self._with(credits(S.INTRODB, self.END - 20_000), context=ctx()) is not None
        short = ctx(duration=self.END + 100_000)
        assert late([*self.PAIR, credits(S.INTRODB, self.END - 20_000)], short) is None

    def test_no_credits_answer(self):
        assert self._with() is not None


class TestARecapTheEarlyIntroTookDown:
    """An Intro and a Recap chapter that overlap drop each other; a late intro then takes the Intro chapter's place."""

    EARLY = [intro(S.CHAPTERS, 0, 40_000), recap(S.CHAPTERS, 30_000, 70_000)]
    PAIR = [intro(S.INTRODB, *at(55)), intro(S.SKIPDB, at(55)[0] + 300, at(55)[1] + 300)]

    def test_it_comes_back(self):
        decisions = decide([*self.EARLY, *self.PAIR], ctx(), {})
        assert decisions[T.RECAP].status is DecisionStatus.NO_EVIDENCE
        found = late_intro([*self.EARLY, *self.PAIR], ctx(), decisions, None)
        after = with_late_intro(decisions, found)
        assert after[T.INTRO] == found
        assert after[T.RECAP].status is DecisionStatus.DECIDED
        assert [(m.start_ms, m.end_ms) for m in after[T.RECAP].markers] == [(30_000, 70_000)]

    def test_a_recap_over_the_late_intro_stays_dropped(self):
        start, end = at(55)
        cands = [intro(S.CHAPTERS, 0, 40_000), recap(S.CHAPTERS, 30_000, end), *self.PAIR]
        decisions = decide(cands, ctx(), {})
        found = late_intro(cands, ctx(), decisions, None)
        assert with_late_intro(decisions, found)[T.RECAP] == decisions[T.RECAP]


class TestEarlyAnswers:
    PAIR = [intro(S.INTRODB, *at(55)), intro(S.SKIPDB, at(55)[0] + 300, at(55)[1] + 300)]

    def test_two_early_sources_stay(self):
        cands = [*self.PAIR, intro(S.THEINTRODB, 100_000, 160_000), intro(S.SKIPDB, 100_300, 160_300)]
        assert late(cands) is None

    def test_season_audios_long_titles_stay(self):
        assert late([*self.PAIR, intro(S.SEASON_AUDIO, 100_000, 160_000)]) is None

    def test_a_chapter_alone_gives_way(self):
        found = late([*self.PAIR, intro(S.CHAPTERS, 100_000, 160_000)])
        assert found is not None and found.markers[0].start_ms > DUR * 0.35

    @pytest.mark.parametrize(
        ("agreeing", "stays"),
        [((S.SEASON_AUDIO, S.SERVER_MARKERS, S.INTRODB), True), ((S.INTRODB,), True), ((S.SERVER_MARKERS,), False)],
        ids=["everything-agrees", "one-database", "a-servers-marker"],
    )
    def test_a_chapter_the_others_agree_with_at_its_own_times_stays(self, agreeing, stays):
        # Nothing moves an edge, so the marker is credited to the chapters alone; the agreement still confirms it.
        cands = [intro(S.CHAPTERS, 100_000, 160_000), *(intro(src, 100_000, 160_000) for src in agreeing)]
        heard = intro(S.SEASON_AUDIO, *at(55))
        cands.append(intro(S.SKIPDB, *at(55)))
        before = decide(cands, ctx(), {})[T.INTRO]
        assert before.markers[0].decided_by == ("chapters",)
        assert (late(cands, heard=heard) is None) is stays

    def test_a_short_opening_season_audio_alone_found_gives_way(self):
        cands = [*self.PAIR, intro(S.SEASON_AUDIO, 0, 12_000, shows_name=True)]
        before = decide(cands, ctx(), {})[T.INTRO]
        assert before.markers and before.markers[0].decided_by == ("season_audio",)
        assert late(cands) is not None

    def test_a_recap_is_never_accepted_late(self):
        start, end = at(55)
        cands = [recap(S.INTRODB, start, end), recap(S.SKIPDB, start + 300, end + 300)]
        assert late(cands) is None
        assert decide(cands, ctx(), {})[T.RECAP].status is DecisionStatus.NO_EVIDENCE

    @pytest.mark.parametrize(("overlap_ms", "accepted"), [(5_000, True), (5_001, False)])
    def test_a_recap_over_the_late_intro_refuses_it_past_five_seconds(self, overlap_ms, accepted):
        start = late(self.PAIR).markers[0].start_ms
        locked = {T.RECAP: (Marker(T.RECAP, start - 10_000, start + overlap_ms, ("user",), locked=True),)}
        assert (late(self.PAIR, locked=locked) is not None) is accepted


class TestHeard:
    LISTED = at(55)

    @pytest.mark.parametrize("source", [S.INTRODB, S.THEINTRODB, S.SKIPDB, S.CHAPTERS])
    def test_the_sound_and_one_listing_are_two_proofs(self, source):
        start, end = self.LISTED
        heard = intro(S.SEASON_AUDIO, start + 3_000, end + 14_000)
        found = late([intro(source, start, end)], heard=heard)
        marker = found.markers[0]
        assert (marker.start_ms, marker.end_ms) == (start + 3_000, end + 14_000)
        assert set(marker.decided_by) == {source.value, "season_audio"}
        reason = Rule.LISTED_CHAPTER.phrase if source is S.CHAPTERS else Rule.LISTED_TITLES.phrase
        assert found.reason.startswith(reason)

    def test_the_sound_wins_over_a_pair(self):
        start, end = self.LISTED
        cands = [intro(S.INTRODB, start, end), intro(S.SKIPDB, start + 300, end + 300)]
        heard = intro(S.SEASON_AUDIO, start + 5_000, end + 5_000)
        assert late(cands, heard=heard).markers[0].start_ms == start + 5_000

    def test_starts_no_earlier_than_a_listing_that_ends_with_the_sound(self):
        start, end = at(50)
        heard = intro(S.SEASON_AUDIO, start - 3_000, end - 1_000)
        marker = late([intro(S.THEINTRODB, start, end)], heard=heard).markers[0]
        assert (marker.start_ms, marker.end_ms) == (start, end - 1_000)

    def test_starts_where_it_is_heard_when_the_listing_ends_elsewhere(self):
        start, end = at(50)
        heard = intro(S.SEASON_AUDIO, start - 20_000, end - 20_000)
        marker = late([intro(S.THEINTRODB, start, end)], heard=heard).markers[0]
        assert (marker.start_ms, marker.end_ms) == (start - 20_000, end - 20_000)

    @pytest.mark.parametrize("before_ms", [800, 25_000])
    def test_sound_that_starts_before_35_percent_is_whole(self, before_ms):
        # The Good Fight S04E02: heard from 0.8 s before the line, listed from 5 s after it.
        line = DUR * 35 // 100
        heard = intro(S.SEASON_AUDIO, line - before_ms, line + 90_000)
        found = late([intro(S.INTRODB, line + 5_000, line + 101_000)], heard=heard)
        assert (found.markers[0].start_ms, found.markers[0].end_ms) == (line - before_ms, line + 90_000)

    def test_a_heard_stretch_beside_the_listing_isnt_it(self):
        start, end = self.LISTED
        heard = intro(S.SEASON_AUDIO, 100_000, 160_000)
        assert late([intro(S.INTRODB, start, end)], heard=heard) is None

    def test_a_heard_stretch_longer_than_an_intro_is_refused(self):
        start, end = self.LISTED
        heard = intro(S.SEASON_AUDIO, start, start + 301_000)
        assert late([intro(S.INTRODB, start, end)], heard=heard) is None

    def test_credits_nobody_could_decide_dont_refuse_the_sound(self):
        # Demon Slayer S05E01: the opening song plays over the end, and the names on it read as credits.
        start, end = at(90)
        cands = [intro(S.THEINTRODB, start, end), credits(S.THEINTRODB, start + 5_000)]
        context = ctx()
        decisions = decide(cands, context, {})
        assert decisions[T.CREDITS].status is not DecisionStatus.DECIDED
        assert late_intro(cands, context, decisions, None) is None
        found = late_intro(cands, context, decisions, intro(S.SEASON_AUDIO, start, end))
        assert (found.markers[0].start_ms, found.markers[0].end_ms) == (start, end)

    def test_a_heard_stretch_running_into_the_credits_is_refused(self):
        start, end = self.LISTED
        locked = {T.CREDITS: (Marker(T.CREDITS, end, DUR, ("user",), locked=True),)}
        heard = intro(S.SEASON_AUDIO, start, end + 20_000)
        assert late([intro(S.INTRODB, start, end)], locked=locked, heard=heard) is None


def test_the_reason_for_one_late_answer_beside_an_early_one_is_unchanged():
    cands = [intro(S.INTRODB, *at(55)), intro(S.SKIPDB, 100_000, 160_000)]
    decision = decide(cands, ctx(), {})[T.INTRO]
    assert decision.status is DecisionStatus.NO_EVIDENCE
    assert decision.reason.startswith("only SkipDB has the intro"), decision.reason


def test_the_order_of_the_answers_doesnt_matter():
    start, end = at(55)
    cands = [intro(S.INTRODB, start, end), intro(S.SKIPDB, start + 300, end + 300)]
    cands.append(intro(S.CHAPTERS, start + 900, end + 900))
    found = late(cands)
    assert found is not None
    assert (found.markers[0].start_ms, found.markers[0].end_ms) == (start + 900, end + 900)
    assert late(list(reversed(cands))) == found


def test_a_stale_server_marker_is_no_second_proof_for_a_late_intro():
    start, end = at(55)
    stale = intro(S.SERVER_MARKERS, start, end, stale=True)
    assert late([intro(S.INTRODB, start + 500, end + 500), stale]) is None
    assert late([intro(S.INTRODB, start + 500, end + 500), replace(stale, stale=False)]) is not None


@pytest.mark.parametrize("dropped", ["stale", "story"])
def test_a_credits_answer_the_rules_drop_doesnt_refuse_a_late_intro(dropped):
    # The credits are undecided, so the earliest sane credits answer would say where they start. One the rules drop
    # says nothing: a server's marker made for an earlier file, or a chapter people talk over until it ends.
    start, end = at(85)
    if dropped == "stale":
        extra = [credits(S.SERVER_MARKERS, start + 9_000, stale=True)]
    else:
        extra = [credits(S.CHAPTERS, start + 9_000), chapter_over_story(start + 9_000, DUR)]
    pair = [intro(S.INTRODB, start, end), intro(S.SKIPDB, start + 500, end + 500)]
    card = Candidate(T.INTRO, start + 1_000, end - 1_000, S.SEASON_AUDIO, shows_name=True)
    assert late([*pair, *extra]) is not None
    assert late([intro(S.THEINTRODB, start, end), *extra], named=card) is not None


@pytest.mark.parametrize(
    ("by", "locked", "alone"),
    [((S.CHAPTERS,), False, True), ((S.CHAPTERS,), True, False), ((S.CHAPTERS, S.SERVER_MARKERS), False, False)],
    ids=["the chapter alone", "locked", "confirmed by a server"],
)
def test_what_rests_on_an_intro_chapter_alone(by, locked, alone):
    marker = Marker(T.INTRO, 5_000, 90_000, tuple(source.value for source in by), locked)
    decision = TypeDecision(T.INTRO, DecisionStatus.DECIDED, (marker,), None, "chapters")
    assert rests_on_an_intro_chapter(decision) is alone


class TestTheShowsNameOnScreen:
    """Scorpion S04E03: one listing, music no other episode has, and the title card in it."""

    START, END = at(40, 10_000)
    CARD = Candidate(T.INTRO, START + 2_000, END - 1_000, S.SEASON_AUDIO, shows_name=True)

    @pytest.mark.parametrize("source", [S.THEINTRODB, S.SKIPDB, S.CHAPTERS])
    def test_the_card_and_one_listing_are_two_proofs(self, source):
        found = late([intro(source, self.START, self.END)], named=self.CARD)
        assert found.rule is Rule.LATE_NAME
        assert (found.markers[0].start_ms, found.markers[0].end_ms) == (self.CARD.start_ms, self.CARD.end_ms)
        assert set(found.markers[0].decided_by) == {source.value, "season_audio"}

    def test_a_card_nothing_lists_any_more_is_no_proof(self):
        assert late([intro(S.THEINTRODB, *at(60))], named=self.CARD) is None

    def test_the_whole_titles_two_sources_list_come_before_the_card(self):
        both = [intro(S.THEINTRODB, *at(40)), intro(S.SKIPDB, at(40)[0] + 500, at(40)[1])]
        assert late(both, named=self.CARD).reason.startswith(LATE_SOURCES_REASON)

    @pytest.mark.parametrize(
        ("gap_ms", "decided"), [(0, False), (-1, False), (35_000, False), (END_TITLE_BEFORE_CREDITS_MS, True)]
    )
    def test_the_end_title_isnt_an_intro(self, gap_ms, decided):
        start, end = at(90, 10_000)
        card = Candidate(T.INTRO, start, end, S.SEASON_AUDIO, shows_name=True)
        cands = [intro(S.CHAPTERS, start, end), credits(S.CHAPTERS, end + gap_ms, DUR)]
        assert (late(cands, named=card) is not None) is decided


class TestTheRecapBesideALateIntro:
    """A late intro from 2000 to 2060 s; a recap may share up to 5 s with it."""

    def _answer(self, mtype, start_s, end_s):
        marker = Marker(mtype, start_s * 1000, end_s * 1000, ("chapters",))
        return TypeDecision(mtype, DecisionStatus.DECIDED, (marker,), None, "given")

    def _recap_after(self, recap):
        late_answer = self._answer(T.INTRO, 2000, 2060)
        out = with_late_intro({T.INTRO: self._answer(T.INTRO, 10, 40), T.RECAP: recap}, late_answer)
        assert out[T.INTRO] is late_answer
        return out[T.RECAP]

    @pytest.mark.parametrize(("end", "stays"), [(2005, True), (2006, False)], ids=["5s", "over"])
    def test_a_decided_recap_stays_up_to_5s_of_overlap(self, end, stays):
        recap = self._answer(T.RECAP, 1960, end)
        after = self._recap_after(recap)
        assert (after is recap) is stays
        assert stays or after.rule is Rule.INTRO_RECAP_OVERLAP

    @pytest.mark.parametrize(("end", "back"), [(2005, True), (2006, False)], ids=["5s", "over"])
    def test_a_recap_dropped_for_the_early_intro_comes_back_up_to_5s_of_overlap(self, end, back):
        proposed = Marker(T.RECAP, 1_960_000, end * 1000, ("chapters",))
        dropped = TypeDecision(
            T.RECAP, DecisionStatus.NO_EVIDENCE, (), proposed, "given", rule=Rule.INTRO_RECAP_OVERLAP
        )
        after = self._recap_after(dropped)
        assert (after.status is DecisionStatus.DECIDED) is back
        assert not back or (after.rule, after.markers) == (Rule.RECAP_BACK, (proposed,))

    def test_a_recap_undecided_for_another_reason_is_left(self):
        undecided = TypeDecision(T.RECAP, DecisionStatus.NO_EVIDENCE, (), None, "given", rule=Rule.NO_EVIDENCE)
        assert self._recap_after(undecided) is undecided


def _credits_from(start_ms):
    return {T.CREDITS: (Marker(T.CREDITS, start_ms, DUR, ("user",), locked=True),)}


@pytest.mark.parametrize(("before_ms", "accepted"), [(120_000, True), (119_999, False)])
def test_a_card_told_by_its_name_must_end_two_minutes_before_the_credits(before_ms, accepted):
    start, end = at(55)
    named = intro(S.SEASON_AUDIO, start, end)
    found = late([intro(S.INTRODB, start, end)], locked=_credits_from(end + before_ms), named=named)
    assert (found is not None) is accepted


@pytest.mark.parametrize(("into_ms", "accepted"), [(5_000, True), (5_001, False)])
def test_a_late_intro_may_run_five_seconds_into_the_credits_and_no_more(into_ms, accepted):
    start, end = at(55)
    heard = intro(S.SEASON_AUDIO, start, end)
    found = late([intro(S.INTRODB, start, end)], locked=_credits_from(end - into_ms), heard=heard)
    assert (found is not None) is accepted


def test_only_an_intro_listing_is_the_second_proof_beside_the_sound():
    start, end = at(85)
    assert late([credits(S.INTRODB, start, end)], heard=intro(S.SEASON_AUDIO, start, end)) is None


def test_a_listing_that_starts_before_35_percent_is_no_proof_of_a_late_intro():
    line = DUR * 35 // 100
    heard = intro(S.SEASON_AUDIO, line + 1_000, line + 90_000)
    assert late([intro(S.INTRODB, line - 20_000, line + 90_000)], heard=heard) is None


@pytest.mark.parametrize(
    "listed",
    [(-100_000, -40_000), (-60_000, 0), (60_000, 120_000)],
    ids=["wholly-before", "ends-where-the-sound-starts", "starts-where-the-sound-ends"],
)
def test_a_listing_that_doesnt_overlap_the_sound_isnt_it(listed):
    start, end = at(55)
    listing = intro(S.INTRODB, start + listed[0], start + listed[1])
    assert late([listing], heard=intro(S.SEASON_AUDIO, start, end)) is None


def test_two_sources_that_agree_before_35_percent_are_no_late_intro_beside_one_late_answer():
    cands = [intro(S.INTRODB, 100_000, 160_000), intro(S.SKIPDB, 100_300, 160_300), intro(S.CHAPTERS, *at(55))]
    assert late_intro(cands, ctx(), decide([], ctx(), {}), None) is None


def test_two_servers_markers_and_a_database_with_the_same_times_are_one_proof():
    start, end = at(55)
    cands = [intro(S.SERVER_MARKERS, start + apart, end + apart, origin=str(apart)) for apart in (-50, 50)]
    assert late([*cands, intro(S.INTRODB, start, end)]) is None


@pytest.mark.parametrize(
    ("credits_at", "accepted"),
    [((-20_000, 100_000), False), ((-100_000,), True), ((300,), True)],
    ids=["the-earliest-after-the-intro-counts", "before-the-intro", "where-the-intro-starts"],
)
def test_undecided_credits_start_at_the_earliest_answer_after_the_intro_starts(credits_at, accepted):
    start, end = at(80)
    # ``credits_at`` is from the intro's end for the two answers, from its start for a lone one.
    base = end if len(credits_at) == 2 else start
    answers = [credits(src, base + off) for src, off in zip((S.INTRODB, S.SKIPDB), credits_at, strict=False)]
    cands = [intro(S.INTRODB, start, end), intro(S.SKIPDB, start + 300, end + 300), *answers]
    assert decide(cands, ctx(), {})[T.CREDITS].status is not DecisionStatus.DECIDED
    assert (late(cands) is not None) is accepted


def test_a_recap_chapter_gives_way_to_a_late_intro_the_sound_and_a_listing_back():
    line = DUR * 35 // 100
    heard = intro(S.SEASON_AUDIO, line - 60_000, line + 60_000)
    cands = [intro(S.INTRODB, line + 5_000, line + 90_000), recap(S.CHAPTERS, line - 120_000, line - 20_000)]
    decisions = decide(cands, ctx(), {})
    found = late_intro(cands, ctx(), decisions, heard)
    assert found is not None
    assert with_late_intro(decisions, found)[T.RECAP].rule is Rule.INTRO_RECAP_OVERLAP


@pytest.mark.parametrize(
    "decision",
    [
        decide([recap(S.CHAPTERS, 10_000, 60_000)], ctx(), {})[T.RECAP],
        decide([], ctx(), {})[T.INTRO],
    ],
    ids=["a-recap-chapter", "an-undecided-intro"],
)
def test_only_a_decided_intro_rests_on_an_intro_chapter(decision):
    assert not rests_on_an_intro_chapter(decision)


def test_a_locked_short_opening_of_season_audios_doesnt_give_way():
    locked = {T.INTRO: (Marker(T.INTRO, 0, 15_000, ("season_audio",), locked=True),)}
    assert late([intro(S.INTRODB, *at(55)), intro(S.SKIPDB, at(55)[0] + 300, at(55)[1] + 300)], locked=locked) is None


def test_a_short_opening_a_second_source_confirmed_doesnt_give_way():
    start, end = at(55)
    cands = [intro(S.INTRODB, 0, 16_000), intro(S.SEASON_AUDIO, 0, 17_000)]
    cands += [intro(S.THEINTRODB, start, end), intro(S.SKIPDB, start + 300, end + 300)]
    assert decide(cands, ctx(), {})[T.INTRO].status is DecisionStatus.DECIDED
    assert late(cands) is None
