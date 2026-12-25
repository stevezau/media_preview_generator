"""The one ``HH:MM`` reader the pause schedule, stop times, built-in jobs and worker groups share."""

import pytest

from media_preview_generator.worker_groups import parse_hhmm


@pytest.mark.parametrize(("value", "expected"), [("06:00", (6, 0)), ("23:59", (23, 59)), ("0:5", (0, 5))])
def test_reads_a_time_of_day(value, expected):
    assert parse_hhmm(value) == expected


@pytest.mark.parametrize("value", ["24:00", "12:60", "-1:00", "12", "1:2:3", "noon", "", None])
def test_refuses_anything_else_naming_the_field(value):
    with pytest.raises(ValueError, match="^stop_time "):
        parse_hhmm(value, field="stop_time")


@pytest.mark.parametrize("value", ["0:05", "03:0", " 03:00", "03:00\n", "٠٣:٠٠", None])
def test_padded_takes_only_what_a_time_field_shows(value):
    with pytest.raises(ValueError, match="^time must be HH:MM"):
        parse_hhmm(value, padded=True)


def test_padded_reads_a_two_digit_time():
    assert parse_hhmm("03:00", padded=True) == (3, 0)
