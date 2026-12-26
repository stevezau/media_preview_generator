"""The order of the intro rules: the passes over a file's stored answers, and ``decide``'s stages."""

from __future__ import annotations

from types import SimpleNamespace

import pytest

from media_preview_generator.markers import decide, intro_passes
from media_preview_generator.markers.decide_model import (
    DecisionContext,
    DecisionStatus,
    TypeDecision,
)
from media_preview_generator.markers.decision_rules import Rule
from media_preview_generator.markers.models import Candidate, MarkerType, Source
from tests.markers.said_helpers import said

INTRO, CREDITS, RECAP = MarkerType.INTRO, MarkerType.CREDITS, MarkerType.RECAP
DECIDED, NONE, OFF = DecisionStatus.DECIDED, DecisionStatus.NO_EVIDENCE, DecisionStatus.DISABLED


def _answer(status, **other):
    return {INTRO: SimpleNamespace(status=status), **other}


class Passes:
    """Every step the passes take, stubbed: which were asked, in order, and what each answers."""

    def __init__(self, monkeypatch, *, name_told: bool = True, heard_to=(1,), answers=()):
        self.calls: list = []
        self.answers = dict(answers)
        self.stored = [SimpleNamespace(told=False), SimpleNamespace(told=name_told)]
        self.ctx = SimpleNamespace(store=SimpleNamespace(get_evidence=lambda _id: list(self.stored)))
        self.rec = SimpleNamespace(id=1)
        stubs = {
            "_decide_by": self._decide_by,
            "_decide_by_other_episodes": lambda *_a: self._ask("other episodes", None),
            "_decide_over_other_listings": lambda *_a: self._ask("other listings", None),
        }
        for name, stub in stubs.items():
            monkeypatch.setattr(intro_passes, name, stub)
        in_order = tuple(stubs.get(step.__name__, step) for step in intro_passes._INTRO_PASSES)
        monkeypatch.setattr(intro_passes, "_INTRO_PASSES", in_order)
        monkeypatch.setattr(intro_passes, "late_titles_named", lambda *_a, **_k: None)
        monkeypatch.setattr(intro_passes, "_told_by_the_name", lambda c, _rec: c.told)
        monkeypatch.setattr(intro_passes, "_ends_heard_first", lambda *_a: heard_to)
        monkeypatch.setattr(intro_passes, "_with_a_late_intro", self._late)

    def _ask(self, step, default):
        self.calls.append(step)
        return self.answers.get(step, default)

    def _decide_by(self, _ctx, _rec, _types, evidence, _limit, *, heard_to_ms=None, settle_intro=False):
        which = "others" if len(evidence) < len(self.stored) else "all"
        step = f"{which}, heard to {heard_to_ms}" if heard_to_ms is not None else which
        return self._ask(f"{step}, settled" if settle_intro else step, _answer(NONE))

    def _late(self, _ctx, _rec, _types, decisions, _limit):
        self.calls.append("late")
        return decisions

    def decide(self, types=frozenset({INTRO, CREDITS})):
        return intro_passes.decide_from_stored(self.ctx, self.rec, types)


class TestIntroPasses:
    def test_pass_order(self, monkeypatch):
        passes = Passes(monkeypatch)
        passes.decide()
        assert passes.calls == [
            "others, heard to (1,)",
            "all",
            "others",
            "other episodes",
            "other listings",
            "all, settled",
            "late",
        ]

    @pytest.mark.parametrize(
        ("step", "asked"),
        [
            ("others, heard to (1,)", 1),
            ("all", 2),
            ("others", 3),
            ("other episodes", 4),
            ("other listings", 5),
        ],
    )
    def test_the_first_pass_with_an_intro_gives_every_type(self, monkeypatch, step, asked):
        winner = _answer(DECIDED, credits="from the same call")
        passes = Passes(monkeypatch, answers={step: winner})
        assert passes.decide() is winner
        assert len(passes.calls) == asked + 1 and passes.calls[-2:] == [step, "late"]

    def test_the_last_pass_answers_without_an_intro(self, monkeypatch):
        last = _answer(NONE)
        passes = Passes(monkeypatch, answers={"all, settled": last})
        assert passes.decide() is last

    def test_without_titles_told_by_the_name_no_pass_leaves_them_out(self, monkeypatch):
        passes = Passes(monkeypatch, name_told=False)
        passes.decide()
        assert passes.calls == ["all", "other episodes", "other listings", "all, settled", "late"]

    def test_an_intro_turned_off_is_answered_by_the_first_pass(self, monkeypatch):
        others = _answer(OFF)
        passes = Passes(monkeypatch, answers={"others, heard to (1,)": others})
        assert passes.decide(frozenset({CREDITS})) is others
        assert passes.calls == ["others, heard to (1,)"]

    def test_with_the_intro_not_enabled_nothing_after_all_answers_is_asked(self, monkeypatch):
        passes = Passes(monkeypatch, name_told=False, answers={"all": {}})
        assert passes.decide(frozenset({CREDITS})) == {}
        assert passes.calls == ["all"]

    def test_an_empty_heard_to_is_an_answer(self, monkeypatch):
        passes = Passes(monkeypatch, heard_to=())
        passes.decide()
        assert passes.calls[:3] == ["others, heard to ()", "all", "others"]

    def test_without_a_heard_to_the_others_are_not_asked_twice(self, monkeypatch):
        passes = Passes(monkeypatch, heard_to=None)
        passes.decide()
        assert passes.calls[:3] == ["others", "all", "other episodes"]


def _intro(status, reason="", **kwargs):
    return said(INTRO, status, (), None, reason, **kwargs)


def _recap(status):
    return TypeDecision(RECAP, status, (), None, "")


class Stages:
    """``decide``'s steps stubbed: what was asked, in order, and what each answers."""

    def __init__(self, monkeypatch, *, usual=NONE, reason="", opening=None, with_opening=None, settled=None):
        self.calls: list[str] = []
        self.usual = {INTRO: _intro(usual, reason), RECAP: _recap(NONE)}
        self.settled = settled or self.usual
        self.opening, self.with_opening = opening, with_opening
        self.contexts: list[DecisionContext] = []
        monkeypatch.setattr(decide, "_decide_types", self._decide_types)
        monkeypatch.setattr(decide, "decide_short_opening", self._short)

    def _decide_types(self, _candidates, ctx, _locked, intro=None, *, settle_intro=False):
        self.contexts.append(ctx)
        if intro is not None:
            self.calls.append("with the short opening")
            return self.with_opening
        self.calls.append("settled" if settle_intro else "usual")
        return dict(self.settled if settle_intro else self.usual)

    def _short(self, _candidates, _ctx):
        self.calls.append("short opening")
        return self.opening

    def decide(self, *, candidates=(), settle_intro=True, **ctx):
        context = DecisionContext(1_000_000, False, frozenset({INTRO, RECAP}), ("season_audio",), **ctx)
        return decide.decide(list(candidates), context, {}, settle_intro=settle_intro)


class TestDecideStages:
    def test_stage_order(self, monkeypatch):
        stages = Stages(monkeypatch, opening=_intro(DECIDED), with_opening={INTRO: _intro(NONE), RECAP: _recap(NONE)})
        stages.decide()
        assert stages.calls == ["usual", "short opening", "with the short opening", "settled"]

    @pytest.mark.parametrize("status", [DECIDED, OFF])
    def test_an_intro_the_usual_rules_answer_stops_there(self, monkeypatch, status):
        stages = Stages(monkeypatch, usual=status)
        assert stages.decide(copied_opening_unheard=True) == stages.usual
        assert stages.calls == ["usual"]

    def test_a_confirmed_short_opening_that_is_decided_stops_there(self, monkeypatch):
        with_opening = {INTRO: _intro(DECIDED), RECAP: _recap(NONE)}
        stages = Stages(monkeypatch, opening=_intro(DECIDED), with_opening=with_opening)
        assert stages.decide() is with_opening
        assert stages.calls == ["usual", "short opening", "with the short opening"]

    def test_a_short_opening_takes_no_recaps_place(self, monkeypatch):
        with_opening = {INTRO: _intro(DECIDED), RECAP: _recap(DECIDED)}
        stages = Stages(monkeypatch, opening=_intro(DECIDED), with_opening=with_opening)
        assert stages.decide()[INTRO].status is NONE
        assert stages.calls[-1] == "settled"

    def test_a_copied_unheard_opening_is_not_settled(self, monkeypatch):
        stages = Stages(monkeypatch, reason=Rule.NO_EVIDENCE.phrase)
        out = stages.decide(copied_opening_unheard=True)
        assert out[INTRO].reason == decide.COPIED_OPENING_REASON
        assert stages.calls == ["usual", "short opening"]

    def test_without_settle_intro_nothing_is_settled(self, monkeypatch):
        stages = Stages(monkeypatch)
        stages.decide(settle_intro=False)
        assert stages.calls == ["usual", "short opening"]

    @pytest.mark.parametrize("settle_intro", [True, False])
    def test_a_short_opening_nothing_confirms_says_so(self, monkeypatch, settle_intro):
        stages = Stages(monkeypatch, reason=Rule.NO_EVIDENCE.phrase)
        heard = Candidate(INTRO, 0, 15_000, Source.SEASON_AUDIO)
        out = stages.decide(candidates=[heard], settle_intro=settle_intro)
        assert out[INTRO].reason == decide.UNCONFIRMED_OPENING_REASON
        # The usual rules leave that opening out, so none of them waits for season audio's answer.
        assert all(Source.SEASON_AUDIO in ctx.answered_sources for ctx in stages.contexts)

    def test_what_settling_says_is_kept(self, monkeypatch):
        settled = {INTRO: _intro(NONE, "sources contradict"), RECAP: _recap(NONE)}
        stages = Stages(monkeypatch, reason=Rule.NO_EVIDENCE.phrase, settled=settled)
        heard = Candidate(INTRO, 0, 15_000, Source.SEASON_AUDIO)
        assert stages.decide(candidates=[heard])[INTRO].reason == "sources contradict"
