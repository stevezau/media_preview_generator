"""Reading a decision's answer in the tests of the decision rules."""

from __future__ import annotations

from media_preview_generator.markers.decide_model import TypeDecision
from media_preview_generator.markers.models import Marker


def the_marker(decision: TypeDecision) -> Marker | None:
    """The decision's only marker, or None. A second span fails the test: reading the first alone would hide it."""
    assert len(decision.markers) <= 1, decision.markers
    return next(iter(decision.markers), None)


def spans(decision: TypeDecision) -> list[tuple[int, int]]:
    """Every span of the decision's answer as (start_ms, end_ms)."""
    return [(m.start_ms, m.end_ms) for m in decision.markers]
