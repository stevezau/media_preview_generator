"""Worker ETA (from ffmpeg) as formatted for the page by ``_format_eta``."""

import pytest

from media_preview_generator.web.routes.job_runner import _format_eta


@pytest.mark.parametrize(
    ("seconds", "text"),
    [(45, "45s"), (125, "2m 5s"), (3700, "1h 1m"), (0, "0s")],
    ids=["seconds_only", "minutes_and_seconds", "hours_and_minutes", "zero"],
)
def test_eta_is_shown_as_the_two_largest_units(seconds, text):
    assert _format_eta(seconds) == text
