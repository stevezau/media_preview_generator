"""The retry delay setting scales the backoff schedule the job runner uses.

The "Initial retry delay" slider once claimed the first wait equalled the
slider value and that each later wait doubled.  The job runner actually
walks ``BACKOFF_SCHEDULE`` (1 min, 2 min, 5 min, 15 min, 1 h) and scales
every step by ``slider ÷ 30``.  These tests pin the scaling rule.
"""

from __future__ import annotations

import pytest

from media_preview_generator.processing.retry_queue import (
    BACKOFF_SCHEDULE,
    scaled_backoff_delay,
)


class TestScaledBackoffDelay:
    def test_default_setting_walks_the_schedule_when_delay_is_30(self) -> None:
        delays = [scaled_backoff_delay(attempt, 30) for attempt in range(1, len(BACKOFF_SCHEDULE) + 1)]
        assert delays == list(BACKOFF_SCHEDULE)

    @pytest.mark.parametrize(("retry_delay", "factor"), [(60, 2), (90, 3), (300, 10)])
    def test_every_step_scales_when_delay_is_above_30(self, retry_delay: int, factor: int) -> None:
        delays = [scaled_backoff_delay(attempt, retry_delay) for attempt in range(1, len(BACKOFF_SCHEDULE) + 1)]
        assert delays == [step * factor for step in BACKOFF_SCHEDULE]

    def test_steps_halve_when_delay_is_15(self) -> None:
        assert scaled_backoff_delay(1, 15) == BACKOFF_SCHEDULE[0] // 2

    @pytest.mark.parametrize("retry_delay", [10, 5, 0])
    def test_scale_is_floored_at_half_when_delay_is_below_15(self, retry_delay: int) -> None:
        assert scaled_backoff_delay(1, retry_delay) == scaled_backoff_delay(1, 15)

    @pytest.mark.parametrize("attempt", [len(BACKOFF_SCHEDULE) + 1, 10])
    def test_last_step_repeats_when_attempt_is_past_the_schedule(self, attempt: int) -> None:
        assert scaled_backoff_delay(attempt, 30) == BACKOFF_SCHEDULE[-1]
