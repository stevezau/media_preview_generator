"""Reading a decision's answer in the tests of the decision rules."""

from __future__ import annotations

from media_preview_generator.markers.decide_model import (
    DecisionContext,
    TypeDecision,
)
from media_preview_generator.markers.models import (
    Candidate,
    Marker,
    MarkerType,
    Source,
)
from tests.markers.pipeline_helpers import SOURCE_ORDER


def the_marker(decision: TypeDecision) -> Marker | None:
    """The decision's only marker, or None. A second span fails the test: reading the first alone would hide it."""
    assert len(decision.markers) <= 1, decision.markers
    return next(iter(decision.markers), None)


def spans(decision: TypeDecision) -> list[tuple[int, int]]:
    """Every span of the decision's answer as (start_ms, end_ms)."""
    return [(m.start_ms, m.end_ms) for m in decision.markers]


T = MarkerType


S = Source


DUR = 1_320_000  # 22:00 episode


SHORT_DUR = 240_000  # 4:00 episode -- big enough for a real intro, small enough that "near the end" is reachable


MOVIE_DUR = 6_000_000  # 100:00 movie


# Without the previous season's audio; the classes below that read it use the full SOURCE_ORDER.
ORDER = tuple(o for o in SOURCE_ORDER if o != "season_audio_previous")


def ctx(is_movie=False, duration=DUR, types=(T.INTRO, T.CREDITS), order=ORDER):
    return DecisionContext(duration, is_movie, frozenset(types), order)


def intro(src, start, end, origin=""):
    return Candidate(T.INTRO, start, end, src, origin=origin)


def credits(src, start, end=None, origin=""):
    return Candidate(T.CREDITS, start, end, src, origin=origin)


# What these sources can answer at all: the frames are read for credits, and audio is compared for openings.
_ONLY_TYPE = {S.CREDITS_TEXT: T.CREDITS, S.SEASON_AUDIO: T.INTRO, S.SEASON_AUDIO_PREVIOUS: T.INTRO}


def _can_answer(source, mtype):
    return _ONLY_TYPE.get(source, mtype) is mtype
