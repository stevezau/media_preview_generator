"""The global retry policy shared by webhook preview jobs and Intro & Credits retries."""

from unittest.mock import MagicMock

import pytest

from media_preview_generator.processing.retry_queue import (
    BACKOFF_SCHEDULE,
    DEFAULT_RETRY_COUNT,
    publisher_needs_retry,
    publisher_retry_count,
    retry_policy,
    scaled_backoff_delay,
)


@pytest.mark.parametrize(
    "status,flag,expected",
    [
        ("published_pending_chapters", None, True),
        ("published_pending_chapters", True, True),
        ("published_pending_chapters", False, False),
        ("published_chapters_failed", None, False),
        ("published_chapters_failed", True, True),
        ("published_chapters_failed", False, False),
        ("published", True, False),
        ("skipped_output_exists", True, False),
        ("published_pending_registration", False, True),
        ("skipped_not_indexed", None, True),
    ],
)
def test_chapter_retry_flag_overrides_legacy_policy_without_changing_other_publishers(status, flag, expected):
    row = {"status": status, "artifacts": {"chapters": {}}}
    if flag is not None:
        row["artifacts"]["chapters"]["retryable"] = flag
    assert publisher_needs_retry(row) is expected


def test_aggregate_retry_count_substitutes_flags_without_double_counting_waiting():
    publisher = {
        "counts": {"published_pending_chapters": 5, "published_chapters_failed": 8, "skipped_not_indexed": 2},
        "retryable_counts": {"published_pending_chapters": 3, "published_chapters_failed": 4},
    }
    assert publisher_retry_count(publisher) == 9
    assert publisher_retry_count({"counts": publisher["counts"]}) == 7


def _settings(values: dict) -> MagicMock:
    sm = MagicMock()
    sm.get.side_effect = lambda key, default=None: values.get(key, default)
    return sm


class TestRetryPolicy:
    @pytest.mark.parametrize(
        ("values", "expected"),
        [
            ({}, (5, 30)),
            ({"webhook_retry_count": 5, "webhook_retry_delay": 120}, (5, 120)),
            ({"webhook_retry_count": "7", "webhook_retry_delay": "45"}, (7, 45)),
            ({"webhook_retry_count": 11, "webhook_retry_delay": 301}, (10, 300)),
            ({"webhook_retry_count": -1, "webhook_retry_delay": 9}, (0, 10)),
            ({"webhook_retry_count": 0, "webhook_retry_delay": 10}, (0, 10)),
            ({"webhook_retry_count": "lots", "webhook_retry_delay": None}, (5, 30)),
            ({"webhook_retry_count": [1], "webhook_retry_delay": "soon"}, (5, 30)),
            ({"webhook_retry_count": 3, "webhook_retry_delay": 30}, (3, 30)),
            ({"webhook_retry_count": True, "webhook_retry_delay": float("inf")}, (5, 30)),
        ],
        ids=[
            "defaults",
            "in-range",
            "numeric-strings",
            "above-max",
            "below-min",
            "at-min",
            "garbage",
            "wrong-types",
            "stored-3-kept",
            "boolean-and-infinity",
        ],
    )
    def test_count_and_delay_are_clamped_and_bad_values_fall_back_to_defaults(self, values, expected):
        assert retry_policy(_settings(values)) == expected


class TestRetryWindow:
    """How long a chain keeps retrying: the delay setting scales every step of the schedule by delay / 30."""

    def test_default_count_walks_the_whole_schedule(self):
        assert DEFAULT_RETRY_COUNT == 5 == len(BACKOFF_SCHEDULE)

    @pytest.mark.parametrize(
        ("delay_setting", "waits", "total_minutes"),
        [
            (30, [60, 120, 300, 900, 3600], 83),
            (60, [120, 240, 600, 1800, 7200], 166),
            (90, [180, 360, 900, 2700, 10800], 249),
            (300, [600, 1200, 3000, 9000, 36000], 830),
        ],
        ids=["default-delay", "delay-60", "delay-90", "delay-300"],
    )
    def test_waits_and_total_window(self, delay_setting, waits, total_minutes):
        delays = [scaled_backoff_delay(attempt, delay_setting) for attempt in range(1, len(BACKOFF_SCHEDULE) + 1)]

        assert delays == waits
        assert sum(delays) // 60 == total_minutes

    @pytest.mark.parametrize("delay_setting", [15, 10, 5, 0])
    def test_the_scale_is_never_below_half(self, delay_setting):
        assert scaled_backoff_delay(1, delay_setting) == BACKOFF_SCHEDULE[0] // 2

    @pytest.mark.parametrize("attempt", [len(BACKOFF_SCHEDULE) + 1, 10])
    def test_the_last_step_repeats_past_the_schedule(self, attempt):
        assert scaled_backoff_delay(attempt, 30) == BACKOFF_SCHEDULE[-1]
