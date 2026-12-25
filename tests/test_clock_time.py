"""Times of day: strict where a new one is saved, padded where one is already on disk."""

import pytest

from media_preview_generator.clock_time import normalise_hhmm, parse_hhmm


@pytest.mark.parametrize(("value", "parsed"), [("00:00", (0, 0)), ("06:05", (6, 5)), ("23:59", (23, 59))])
def test_a_zero_padded_time_parses(value, parsed):
    assert parse_hhmm(value) == parsed


@pytest.mark.parametrize(
    "value", ["6:00", "3:5", "+3:0_5", "24:00", "12:60", "03:00\n", " 03:00", "0\u0663:00", "", None, 215]
)
def test_anything_else_is_refused_without_naming_a_field(value):
    with pytest.raises(ValueError, match="^must be HH:MM"):
        parse_hhmm(value)


@pytest.mark.parametrize(
    ("saved", "padded"),
    [("6:00", "06:00"), ("3:5", "03:05"), ("23:59", "23:59"), ("24:00", None), ("late", None), (None, None)],
)
def test_a_saved_time_is_padded_or_dropped(saved, padded):
    assert normalise_hhmm(saved) == padded
