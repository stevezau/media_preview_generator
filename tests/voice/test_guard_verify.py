"""What the voice activity read-back blames on Plex."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock
from xml.etree import ElementTree

import pytest
import requests
from plexapi.exceptions import BadRequest, Unauthorized

from media_preview_generator.markers.publishers.base import Capability, PublishError
from media_preview_generator.voice import guard

PART = SimpleNamespace(metadata_item_id=1, part_id=1, file="/m/x.mkv")


def _server(**query) -> MagicMock:
    server = MagicMock()
    server.connect.return_value.query = MagicMock(**query)
    return server


@pytest.mark.parametrize(
    "answer",
    [
        {"side_effect": requests.ConnectionError("token=secret")},
        {"side_effect": requests.Timeout("token=secret")},
        {"side_effect": BadRequest("token=secret")},
        {"side_effect": Unauthorized("token=secret")},
        {"side_effect": OSError("token=secret")},
        {"side_effect": ElementTree.ParseError("token=secret")},
    ],
    ids=["connection", "timeout", "bad-request", "unauthorized", "os", "html-page"],
)
def test_a_plex_that_gives_no_usable_answer_is_unreachable(answer):
    with pytest.raises(PublishError, match="Plex (didn't answer|sent an empty answer)") as caught:
        guard._verify_parts(_server(**answer), [PART])

    assert caught.value.state is Capability.UNREACHABLE
    assert "secret" not in str(caught.value)


def test_an_empty_answer_is_named():
    with pytest.raises(PublishError) as caught:
        guard._verify_parts(_server(return_value=None), [PART])

    assert caught.value.state is Capability.UNREACHABLE
    assert str(caught.value) == (
        "Couldn't confirm the voice activity in Plex: Plex sent an empty answer. It is checked again on the next job."
    )


@pytest.mark.parametrize("error", [AttributeError, KeyError, TypeError, RuntimeError])
def test_a_programming_error_is_not_blamed_on_plex(error):
    with pytest.raises(error):
        guard._verify_parts(_server(side_effect=error("boom")), [PART])


def test_an_answer_of_an_unexpected_shape_is_not_blamed_on_plex():
    with pytest.raises(AttributeError):
        guard._verify_parts(_server(return_value=object()), [PART])
