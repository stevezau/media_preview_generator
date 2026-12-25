"""The rules a marker type puts on its sections."""

import re
from pathlib import Path

import media_preview_generator
from media_preview_generator.markers.models import (
    MAX_CREDITS_SPANS,
    Marker,
    MarkerType,
    ordered_spans,
    spans_problem,
)


def _m(mtype: MarkerType, start_s: int, end_s: int) -> Marker:
    return Marker(mtype, start_s * 1000, end_s * 1000, ("chapters",))


class TestSpanRules:
    def test_credits_allow_eight_spans_and_intro_one(self):
        assert MarkerType.CREDITS.max_spans == MAX_CREDITS_SPANS == 8
        assert MarkerType.INTRO.max_spans == 1
        eight = [_m(MarkerType.CREDITS, i * 20, i * 20 + 10) for i in range(8)]
        assert spans_problem(MarkerType.CREDITS, eight) is None
        nine = [*eight, _m(MarkerType.CREDITS, 500, 510)]
        assert spans_problem(MarkerType.CREDITS, nine) == "credits can have at most 8 sections"

    def test_the_inspector_stops_adding_credits_sections_at_the_same_cap(self):
        # The page holds its own copy, to disable the button before a save the server would refuse.
        script = Path(media_preview_generator.__file__).parent / "web" / "static" / "js" / "inspector.js"
        found = re.search(r"const MAX_CREDITS_SECTIONS = (\d+);", script.read_text(encoding="utf-8"))
        assert found is not None
        assert int(found.group(1)) == MAX_CREDITS_SPANS

    def test_overlap_is_a_problem(self):
        spans = [_m(MarkerType.CREDITS, 0, 10), _m(MarkerType.CREDITS, 5, 20)]
        assert spans_problem(MarkerType.CREDITS, spans) == "credits sections overlap"

    def test_touching_spans_are_fine(self):
        spans = [_m(MarkerType.CREDITS, 0, 10), _m(MarkerType.CREDITS, 10, 20)]
        assert spans_problem(MarkerType.CREDITS, spans) is None

    def test_two_intros_are_a_problem(self):
        spans = [_m(MarkerType.INTRO, 0, 10), _m(MarkerType.INTRO, 20, 30)]
        assert spans_problem(MarkerType.INTRO, spans) == "intro can have only one section"

    def test_a_span_of_another_type_is_a_problem(self):
        assert (
            spans_problem(MarkerType.CREDITS, [_m(MarkerType.INTRO, 0, 10)])
            == "a section of another type is among the credits sections"
        )

    def test_a_span_ending_before_it_starts_is_a_problem(self):
        assert (
            spans_problem(MarkerType.CREDITS, [_m(MarkerType.CREDITS, 10, 5)])
            == "a credits section ends before it starts"
        )

    def test_a_span_with_no_length_is_a_problem(self):
        assert (
            spans_problem(MarkerType.CREDITS, [_m(MarkerType.CREDITS, 10, 10)])
            == "a credits section ends before it starts"
        )

    def test_spans_given_latest_first_are_not_an_overlap(self):
        spans = [_m(MarkerType.CREDITS, 50, 60), _m(MarkerType.CREDITS, 10, 20)]
        assert spans_problem(MarkerType.CREDITS, spans) is None

    def test_ordered_spans_sorts_by_start(self):
        late, early = _m(MarkerType.CREDITS, 50, 60), _m(MarkerType.CREDITS, 10, 20)
        assert ordered_spans([late, early]) == (early, late)
