"""What the decision made of each stored answer, for the file page (``decide.answer_outcomes``)."""

import pytest

from media_preview_generator.markers.decide import answer_outcomes, decide
from media_preview_generator.markers.decide_chapters import chapter_over_story
from media_preview_generator.markers.decide_model import DecisionContext, DecisionStatus, TypeDecision
from media_preview_generator.markers.decide_sources import CHAPTER_OVER_STORY_REASON
from media_preview_generator.markers.decision_rules import Note, RowState, Rule
from media_preview_generator.markers.models import (
    Candidate,
    Marker,
    MarkerType,
    Source,
)

T, S = MarkerType, Source
DUR = 1_320_000
ORDER = tuple(s.value for s in Source)


def ctx(order=ORDER, types=(T.INTRO, T.CREDITS)):
    return DecisionContext(DUR, False, frozenset(types), order)


def outcomes(candidates, context=None, locked=None, **over):
    context = context or ctx()
    enabled = [c for c in candidates if c.source.value in context.source_order]
    decisions = decide(enabled, context, locked or {})
    return decisions, {
        (a["source"], a["start_ms"]): a
        for answers in answer_outcomes(candidates, context, decisions, **over).values()
        for a in answers
    }


def intro(source, start, end, **over):
    return Candidate(T.INTRO, start, end, source, **over)


def test_an_intro_is_judged_on_its_end_and_a_set_aside_answer_says_why():
    _, found = outcomes(
        [
            intro(S.CHAPTERS, 10_000, 70_000),
            intro(S.SKIPDB, 30_000, 71_000),
            intro(S.INTRODB, 11_000, 100_000),
            intro(S.THEINTRODB, 1_200_000, 1_260_000),
        ]
    )

    assert found["chapters", 10_000] == {
        "source": "chapters",
        "origin": "",
        "start_ms": 10_000,
        "end_ms": 70_000,
        "kind": "used",
        "gap_ms": 0,
        "section": 0,
        "edges": ["start", "end"],
    }
    assert found["skipdb", 30_000]["kind"] == "agrees"
    assert (found["introdb", 11_000]["kind"], found["introdb", 11_000]["gap_ms"]) == ("differs", 30_000)
    assert found["theintrodb", 1_200_000]["why"] == "intro starts after 35% of the file"


def test_an_undecided_type_gives_its_own_reason_for_each_answer():
    decisions, found = outcomes([intro(S.INTRODB, 10_000, 70_000)])

    assert found["introdb", 10_000]["kind"] == "set_aside"
    assert found["introdb", 10_000]["why"] == decisions[T.INTRO].reason


@pytest.mark.parametrize(
    ("answer", "context", "over", "why"),
    [
        (intro(S.SERVER_MARKERS, 10_000, 70_000, stale=True), ctx(), {}, RowState.MADE_FOR_EARLIER_FILE.phrase),
        (intro(S.SKIPDB, 10_000, 70_000), ctx(order=("chapters",)), {}, "this source is turned off"),
        (intro(S.SKIPDB, 10_000, 70_000), ctx(types=(T.CREDITS,)), {}, "detection off"),
        (
            intro(S.SEASON_AUDIO, 10_000, 70_000),
            ctx(),
            {"unavailable": frozenset({"season_audio"})},
            "this job couldn't run this check again, so its stored answer doesn't count",
        ),
        (
            intro(S.SKIPDB, 10_000, 70_000),
            ctx(),
            {"readable_end_ms": 5_000},
            "it starts past where the file can be read",
        ),
    ],
)
def test_an_answer_the_decision_never_weighed_says_why(answer, context, over, why):
    _, found = outcomes([answer], context, **over)

    assert found[answer.source.value, 10_000] == {
        "source": answer.source.value,
        "origin": "",
        "start_ms": 10_000,
        "end_ms": 70_000,
        "kind": "set_aside",
        "why": why,
    }


def test_a_locked_type_says_the_user_set_it():
    locked = {T.INTRO: (Marker(T.INTRO, 1_000, 30_000, ("user",), locked=True),)}

    _, found = outcomes([intro(S.CHAPTERS, 1_000, 30_000)], locked=locked)

    assert found["chapters", 1_000]["why"] == "you set the intro yourself"


def test_credits_name_the_edges_the_answer_shares_with_the_marker():
    answers = [
        Candidate(T.CREDITS, 1_200_000, None, S.CHAPTERS),
        Candidate(T.CREDITS, 1_205_000, 1_250_000, S.SKIPDB),
    ]

    decisions, found = outcomes(answers)

    assert decisions[T.CREDITS].markers[0].start_ms == 1_200_000
    assert found["chapters", 1_200_000]["edges"] == ["start", "end"]
    assert found["skipdb", 1_205_000]["kind"] == "agrees"


def _given(mtype, *spans, by=("chapters",), **over):
    """A hand-made decided answer: the outcomes are read off a decision, however the rules reached it."""
    markers = tuple(Marker(mtype, start, end, by) for start, end in spans)
    return TypeDecision(mtype, DecisionStatus.DECIDED, markers, None, "given", **over)


def _read(answer, decision, *others, context=None, **over):
    """The record of ``answer`` under ``decision``."""
    records = answer_outcomes([answer, *others], context or ctx(), {decision.type: decision}, **over)[decision.type]
    return records[0]


class TestWhichSpanAndEdgesAnAnswerIsUsedFor:
    @pytest.mark.parametrize(
        ("gap", "edges"),
        [(0, ["start", "end"]), (2_000, ["start", "end"]), (2_001, ["end"])],
        ids=["same", "2s", "over"],
    )
    def test_an_edge_is_shared_within_2s(self, gap, edges):
        found = _read(intro(S.CHAPTERS, 60_000 + gap, 90_000), _given(T.INTRO, (60_000, 90_000)))
        assert (found["kind"], found["edges"]) == ("used", edges)

    def test_an_answer_is_compared_with_the_nearest_section(self):
        answer = Candidate(T.CREDITS, 1_200_000, 1_230_000, S.SKIPDB)
        decision = _given(T.CREDITS, (1_000_000, 1_030_000), (1_200_000, 1_230_000))
        found = _read(answer, decision)
        assert (found["kind"], found["section"], found["gap_ms"]) == ("agrees", 1, 0)

    @pytest.mark.parametrize(("others", "kind"), [(0, "used"), (1, "differs")], ids=["only answer", "one of two"])
    def test_a_sources_answer_that_differs_counts_as_used_only_when_it_is_its_only_one(self, others, kind):
        answer = intro(S.CHAPTERS, 200_000, 230_000)
        second = [intro(S.CHAPTERS, 60_000, 90_000)] * others
        assert _read(answer, _given(T.INTRO, (60_000, 90_000)), *second)["kind"] == kind

    def test_an_agreeing_answer_of_a_contributing_source_is_used_when_it_has_two(self):
        answer = intro(S.CHAPTERS, 60_000, 90_000)
        found = _read(answer, _given(T.INTRO, (60_000, 90_000)), intro(S.CHAPTERS, 200_000, 230_000))
        assert found["kind"] == "used"


class TestAServersMarkerThatMovedTheStart:
    def _decision(self):
        return _given(T.CREDITS, (1_200_000, DUR), notes=frozenset({Note.SHORTENED}), shortening_servers=("plex",))

    def test_it_is_used_for_the_start(self):
        found = _read(Candidate(T.CREDITS, 1_100_000, None, S.SERVER_MARKERS, origin="plex"), self._decision())
        assert (found["kind"], found["gap_ms"], found["section"], found["edges"]) == ("used", 0, 0, ["start"])

    @pytest.mark.parametrize(
        ("source", "origin"), [(S.SERVER_MARKERS, "jellyfin"), (S.SKIPDB, "plex")], ids=["other server", "not a marker"]
    )
    def test_no_other_answer_is(self, source, origin):
        found = _read(Candidate(T.CREDITS, 1_100_000, None, source, origin=origin), self._decision())
        assert found["kind"] == "differs"


class TestAnswersSetAside:
    def test_a_disabled_type_says_so_even_where_the_file_cant_be_read(self):
        decision = TypeDecision(T.INTRO, DecisionStatus.DISABLED, (), None, "detection off")
        found = _read(intro(S.SKIPDB, 10_000, 70_000), decision, readable_end_ms=5_000)
        assert found["why"] == "detection off"

    def test_an_undecided_type_still_weighed_a_source_that_is_unavailable_now(self):
        decision = TypeDecision(T.INTRO, DecisionStatus.NO_EVIDENCE, (), None, "given")
        found = _read(intro(S.SEASON_AUDIO, 10_000, 70_000), decision, unavailable=frozenset({"season_audio"}))
        assert found["why"] == "given"

    def test_a_chapter_on_the_story_says_people_talk_over_it(self):
        chapter = Candidate(T.CREDITS, 1_000_000, DUR, S.CHAPTERS)
        text = chapter_over_story(1_000_000, DUR)
        decision = _given(T.CREDITS, (1_200_000, DUR), by=("skipdb",))
        records = answer_outcomes([chapter, text], ctx(), {T.CREDITS: decision})
        assert records[T.CREDITS][0]["why"] == CHAPTER_OVER_STORY_REASON
        # Only the chapter is: an online answer with the same start differs.
        online = Candidate(T.CREDITS, 1_000_000, DUR, S.THEINTRODB)
        assert _read(online, decision, text)["kind"] == "differs"

    @pytest.mark.parametrize(
        ("source", "kind"), [(S.THEINTRODB, "set_aside"), (S.CHAPTERS, "differs")], ids=["online", "file's own"]
    )
    def test_only_an_online_time_is_set_aside_by_the_titles_heard_over_it(self, source, kind):
        decision = _given(T.INTRO, (300_000, 330_000), by=("season_audio",), rule=Rule.HEARD_OVER_LISTED)
        assert _read(intro(source, 60_000, 90_000), decision)["kind"] == kind
