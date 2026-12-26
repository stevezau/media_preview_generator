"""What the decision made of each stored answer, for the file page (``decide.answer_outcomes``)."""

import pytest

from media_preview_generator.markers.decide import answer_outcomes, decide
from media_preview_generator.markers.decide_model import DecisionContext
from media_preview_generator.markers.decision_rules import RowState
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
