"""The one HH:MM rule for times being saved, and the lenient read of times already saved."""

import pytest

from media_preview_generator.time_of_day import pad_hhmm, parse_hhmm


class TestParseHhmm:
    @pytest.mark.parametrize(("value", "parsed"), [("02:15", (2, 15)), ("00:00", (0, 0)), ("23:59", (23, 59))])
    def test_splits_hour_and_minute(self, value, parsed):
        assert parse_hhmm(value) == parsed

    @pytest.mark.parametrize(
        "value",
        [
            "2:15",
            "0:05",
            "3:5",
            "+3:0_5",
            "03:0",
            "-1:00",
            "1:2:3",
            "24:00",
            "12:60",
            "12",
            "ab:cd",
            "",
            None,
            215,
            "03:00\n",
            " 03:00",
            "0\u0663:00",
        ],
    )
    def test_rejects_anything_but_zero_padded_hh_mm(self, value):
        with pytest.raises(ValueError, match="^time must be HH:MM, for example 03:00$"):
            parse_hhmm(value)

    def test_names_the_field_it_is_told(self):
        with pytest.raises(ValueError, match="^stop_time must be HH:MM"):
            parse_hhmm("late", field="stop_time")


@pytest.mark.parametrize(
    ("saved", "read"),
    [
        ("06:00", "06:00"),
        ("6:0", "06:00"),
        ("3:5", "03:05"),
        (" 6:00 ", "06:00"),
        ("24:00", None),
        ("six", None),
        (None, None),
    ],
)
def test_a_saved_time_is_padded_or_dropped(saved, read):
    assert pad_hhmm(saved) == read
