"""What the online sources' limiters say in the log: the source's own name, what is paused, and for how long."""

from __future__ import annotations

import pytest

from media_preview_generator.markers.sources import ratelimit
from media_preview_generator.markers.sources.ratelimit import get_limiter
from media_preview_generator.web import jobs

FAILURES_TO_PAUSE = 5


@pytest.fixture
def usage(monkeypatch):
    """The usage each limiter stored; nothing was stored before."""
    saved: list[tuple] = []
    monkeypatch.setattr(ratelimit, "_stored_usage", lambda source_id, day: None)
    monkeypatch.setattr(ratelimit, "_persist_usage", lambda *row: saved.append(row))
    return saved


def _pause_lines(caplog) -> list[str]:
    return [r.getMessage() for r in caplog.records if "in a row" in r.getMessage()]


@pytest.mark.parametrize(
    ("limiter_id", "name", "paused"),
    [
        ("theintrodb", "TheIntroDB", "lookups"),
        ("introdb", "IntroDB", "lookups"),
        ("skipdb", "SkipDB", "lookups"),
        ("theintrodb_submit", "TheIntroDB", "sharing"),
        ("theintrodb_map", "TheIntroDB", "sharing"),
    ],
)
def test_a_pause_names_the_source_and_what_stops(usage, loguru_caplog, limiter_id, name, paused):
    limiter = get_limiter(limiter_id)
    for _ in range(FAILURES_TO_PAUSE):
        limiter.record(None, None)
    (line,) = _pause_lines(loguru_caplog)
    assert line.startswith(f"{name} ") and paused in line.lower() and "10 minutes" in line
    assert ({"lookups", "sharing"} - {paused}).pop() not in line.lower()
    # The stored rows keep the limiter's own id: the Settings page and a restart read them by it.
    assert {row[0] for row in usage} == {limiter_id}


@pytest.mark.parametrize(
    ("retry_after", "minutes"),
    [("60", 10), ("1800", 30), ("86400", 60)],
    ids=["shorter-than-the-pause", "longer", "past-the-longest-pause"],
)
def test_a_pause_is_as_long_as_the_source_asked_for(usage, loguru_caplog, retry_after, minutes):
    limiter = get_limiter("theintrodb")
    for _ in range(FAILURES_TO_PAUSE - 1):
        limiter.record(503, {})
    limiter.record(503, {"Retry-After": retry_after})
    (line,) = _pause_lines(loguru_caplog)
    assert f"for {minutes} minutes" in line
    assert limiter.usage()["blocked_until_s"] == pytest.approx(minutes * 60, abs=5)


def test_a_count_that_could_not_be_saved_names_the_source(monkeypatch, loguru_caplog):
    def read_only(*_row):
        raise OSError("read-only")

    monkeypatch.setattr(ratelimit, "_stored_usage", lambda source_id, day: None)
    monkeypatch.setattr(ratelimit, "_persist_usage", read_only)
    get_limiter("theintrodb_submit").record(200, {})
    assert "Couldn't save today's TheIntroDB request count: read-only" in loguru_caplog.text


def test_the_low_priority_is_the_one_jobs_have():
    # Two constants until both read one: a job priority the limiter doesn't know would spend the webhooks' reserve.
    assert ratelimit.PRIORITY_LOW == jobs.PRIORITY_LOW
