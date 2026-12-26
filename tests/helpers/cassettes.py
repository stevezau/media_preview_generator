"""Make a cassette test fail when what the client sends is not what was recorded.

The server clients catch ``Exception`` around their requests, and vcrpy reports a request its cassette doesn't hold
as one, so by itself a wrong or extra request ends in the same ``None`` as a true miss.
"""

from __future__ import annotations

import pytest
import vcr.stubs

# The default match leaves the body out, so a write with a renamed field would replay.
VCR_MATCHING_BODIES = pytest.mark.vcr(match_on=["method", "path", "query", "body"])


class CassetteMiss(BaseException):
    """A request the cassette doesn't hold. Not an ``Exception``, so the code under test can't swallow it."""

    def __init__(self, *args: object, **kwargs: object) -> None:
        super().__init__(f"request not in the cassette: {kwargs.get('failed_request')}")


@pytest.fixture
def fatal_cassette_miss(monkeypatch):
    """Fail the test on any request its cassette doesn't hold."""
    monkeypatch.setattr(vcr.stubs, "CannotOverwriteExistingCassetteException", CassetteMiss)


@pytest.fixture
def every_recorded_request_sent(request, vcr, fatal_cassette_miss):
    """Also fail the test when a recorded request was never sent."""
    yield
    # A recording run counts nothing as played.
    if request.config.getoption("--record-mode") in (None, "none"):
        assert vcr.all_played, f"{len(vcr) - vcr.play_count} recorded request(s) were never sent"
