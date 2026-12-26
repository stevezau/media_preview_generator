"""What an online source's refusal or odd answer turns into: in the client, in the job's warnings and in the job log."""

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from media_preview_generator.markers import pipeline_lookups
from media_preview_generator.markers.models import MarkerType, MediaIds, Source
from media_preview_generator.markers.sources.online import LookupResult, Refusal
from media_preview_generator.markers.sources.ratelimit import get_limiter
from media_preview_generator.markers.sources.theintrodb import TheIntroDbClient

T = MarkerType
MOVIE = MediaIds(kind="movie", tmdb="603")


def _answer(status: int, body: dict) -> MagicMock:
    resp = MagicMock(status_code=status, headers={})
    resp.json.return_value = body
    return resp


def _lookup(body: dict, *, status: int = 200) -> LookupResult:
    session = MagicMock()
    session.get.return_value = _answer(status, body)
    client = TheIntroDbClient(session=session)
    return client.lookup(MOVIE, duration_ms=7_000_000, priority=1)


def test_an_episode_list_without_a_type_is_an_unexpected_response():
    result = _lookup({"episodes": []})

    assert (result.status, result.detail) == ("unavailable", "TheIntroDB returned an unexpected response")


@pytest.mark.parametrize(
    ("key", "mtype", "row"),
    [
        ("intro", T.INTRO, {"start_ms": None, "end_ms": 0}),
        ("recap", T.RECAP, {"start_ms": None, "end_ms": 0}),
        ("credits", T.CREDITS, {"start_ms": None, "end_ms": 900_000}),
        ("preview", T.PREVIEW, {"start_ms": None, "end_ms": 900_000}),
    ],
)
def test_a_null_start_that_amounts_to_no_segment_is_marked_none(key, mtype, row):
    result = _lookup({"type": "movie", "tmdb_id": 603, key: [row]})

    assert (result.present, result.marked_none, result.candidates) == ({mtype}, {mtype}, ())


def test_a_null_start_with_an_end_is_still_an_intro_from_the_start_of_the_file():
    result = _lookup({"type": "movie", "intro": [{"start_ms": None, "end_ms": 90_000}]})

    assert [(c.type, c.start_ms, c.end_ms) for c in result.candidates] == [(T.INTRO, 0, 90_000)]
    assert result.marked_none == frozenset()


def _ctx() -> MagicMock:
    ctx = MagicMock()
    ctx.priority.return_value = 1
    return ctx


@pytest.mark.parametrize(
    ("code", "counted", "detail"),
    [
        ("usage_limit_exceeded", True, "TheIntroDB budget_exhausted"),
        ("specific_media_usage_limit_exceeded", False, "TheIntroDB HTTP 429"),
        ("", False, "TheIntroDB HTTP 429"),
    ],
)
def test_the_file_that_draws_the_daily_limit_429_is_counted_as_checked_without_the_source(code, counted, detail):
    session = MagicMock()
    session.get.return_value = _answer(429, {"code": code})
    client, rec = TheIntroDbClient(session=session), MagicMock(duration_ms=7_000_000, canonical_path="/m/a.mkv")

    result = pipeline_lookups.lookup(client, Source.THEINTRODB, MOVIE, rec, _ctx(), None)

    assert result.detail == detail
    assert (pipeline_lookups.job_wide_refusal(result) is not None) is counted
    assert get_limiter("theintrodb").exhausted() is counted


@pytest.mark.parametrize(
    ("detail", "reason", "line"),
    [
        ("TheIntroDB blocked", Refusal.BLOCKED, "unavailable (no request allowed yet)"),
        ("TheIntroDB cancelled", Refusal.CANCELLED, "unavailable (the job was cancelled)"),
        ("TheIntroDB HTTP 503", None, "unavailable (HTTP 503)"),
    ],
)
def test_the_job_log_says_a_limiter_refusal_in_words(detail, reason, line):
    result = LookupResult("unavailable", detail=detail, reason=reason)

    assert pipeline_lookups.unstored_lookup(Source.THEINTRODB, result) == line
