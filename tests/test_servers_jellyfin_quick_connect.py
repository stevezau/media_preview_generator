"""Every Quick Connect step reports a failed request the same way."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
import requests

from media_preview_generator.servers.jellyfin_auth import (
    exchange_quick_connect,
    initiate_quick_connect,
    poll_quick_connect,
)

_URL = "http://jellyfin:8096"


def _start() -> str:
    return initiate_quick_connect(base_url=_URL)[1]


def _poll() -> str:
    return poll_quick_connect(base_url=_URL, secret="s")[1]


def _exchange() -> str:
    return exchange_quick_connect(base_url=_URL, secret="s").message


_STEPS = [pytest.param(_start, id="start"), pytest.param(_poll, id="poll"), pytest.param(_exchange, id="exchange")]


def _answer(status: int = 200, *, body: object = None, text: str = "") -> MagicMock:
    response = MagicMock(status_code=status, text=text)
    response.json.return_value = body
    return response


@pytest.mark.parametrize("step", _STEPS)
@pytest.mark.parametrize(
    ("failure", "expected"),
    [
        pytest.param(
            requests.exceptions.ReadTimeout("read timed out"),
            f"Connection to Jellyfin at {_URL} timed out after 30s.",
            id="timeout",
        ),
        pytest.param(
            requests.exceptions.ConnectionError("refused"),
            f"Couldn't connect to Jellyfin at {_URL}: refused.",
            id="refused",
        ),
        pytest.param(requests.exceptions.SSLError("wrong version"), "Couldn't connect over HTTPS:", id="ssl"),
        pytest.param(requests.exceptions.TooManyRedirects("loop"), "Couldn't contact Jellyfin: loop", id="other"),
    ],
)
def test_a_request_that_fails_says_what_happened(step, failure, expected):
    with patch.object(requests.Session, "request", side_effect=failure):
        assert step().startswith(expected)


@pytest.mark.parametrize("step", _STEPS)
@pytest.mark.parametrize("body", [["not", "an", "object"], "text", None], ids=["list", "string", "null"])
def test_an_answer_that_is_not_a_json_object_is_reported(step, body):
    with patch.object(requests.Session, "request", return_value=_answer(body=body)):
        assert step() == "Jellyfin's Quick Connect answer was not a JSON object"


@pytest.mark.parametrize("step", _STEPS)
def test_an_answer_that_is_not_json_is_reported(step):
    response = _answer()
    response.json.side_effect = ValueError("no json")
    with patch.object(requests.Session, "request", return_value=response):
        assert step() == "Jellyfin's Quick Connect answer was not valid JSON"


@pytest.mark.parametrize("step", _STEPS)
def test_an_error_status_carries_the_status_and_the_answer(step):
    with patch.object(requests.Session, "request", return_value=_answer(500, text="boom")):
        assert step() == "Jellyfin returned HTTP 500: boom"
