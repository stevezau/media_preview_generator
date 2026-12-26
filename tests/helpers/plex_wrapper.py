"""``PlexServer`` fixtures and Plex answers shared by the Plex server tests."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from media_preview_generator.servers import (
    PlexServer,
)
from tests.conftest import plex_server_config
from tests.helpers.plex_puts import record_pref_writes


@pytest.fixture
def plex_wrapper(mock_config):
    """Construct a :class:`PlexServer` from the standard ``mock_config``."""
    return PlexServer(plex_server_config(mock_config))


@pytest.fixture
def plex_server_under_test(mock_config, monkeypatch):
    """A :class:`PlexServer` whose ``connect`` is a ``MagicMock``.

    ``retry_plex_call`` is patched to call straight through so tests can
    drive ``conn.query`` directly without exercising the real retry/backoff
    loop (which only matters for ``ParseError``/connection-error handling,
    already covered elsewhere).
    """
    server = PlexServer(plex_server_config(mock_config))
    server.connect = MagicMock()
    server.connect.return_value.put = record_pref_writes(monkeypatch)
    with patch(
        "media_preview_generator.servers.plex_client.retry_plex_call", side_effect=lambda f, *a, **k: f(*a, **k)
    ):
        yield server
