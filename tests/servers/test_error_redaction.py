"""An error text an Emby or Jellyfin call returns never shows the password of a ``http://user:password@host`` URL."""

from unittest.mock import MagicMock, patch

import pytest
import requests
from loguru import logger

from media_preview_generator import plex_client
from media_preview_generator.servers import jellyfin_auth
from media_preview_generator.servers.base import ServerConfig, ServerType
from media_preview_generator.servers.connection_messages import (
    ssl_failed_message,
    timed_out_message,
    unreachable_message,
)
from media_preview_generator.servers.jellyfin import JellyfinServer

URL = "http://admin:hunter2@jellyfin:8096"
# Long enough that cutting to 200 characters first would drop the "@" the mask looks for.
BODY = "x" * 169 + " " + URL
FAILURE = requests.ConnectionError(f"refused for {URL}")


def _server() -> JellyfinServer:
    return JellyfinServer(
        ServerConfig(id="j", type=ServerType.JELLYFIN, name="J", enabled=True, url=URL, auth={"api_key": "k"})
    )


def _answer(status: int) -> MagicMock:
    response = MagicMock(status_code=status, text=BODY)
    response.raise_for_status.side_effect = requests.HTTPError(f"{status} for url: {URL}/x")
    return response


@pytest.mark.parametrize("answer", [FAILURE, _answer(500)], ids=["no-answer", "http-error"])
@pytest.mark.parametrize(
    "call",
    [
        lambda s: s.get_scheduled_trickplay_state(),
        lambda s: s.set_scheduled_trickplay_triggers(enabled=False),
        lambda s: s.test_connection(),
        lambda s: s.set_vendor_extraction(scan_extraction=False),
        lambda s: s._vendor_extraction_state(s._read_libraries()),
    ],
    ids=["scheduled-state", "set-triggers", "connection-test", "set-extraction", "extraction-status"],
)
def test_no_server_call_returns_or_logs_the_password(call, answer):
    server = _server()
    logged: list[str] = []
    sink = logger.add(logged.append, level="DEBUG")
    try:
        with patch.object(JellyfinServer, "_request", side_effect=[answer] * 5):
            result = call(server)
    finally:
        logger.remove(sink)

    assert "hunter2" not in repr(result) + "".join(logged)
    assert "admin:hun" not in repr(result)


@pytest.mark.parametrize(
    "message",
    [
        ssl_failed_message(FAILURE),
        unreachable_message("Jellyfin", URL, FAILURE),
        timed_out_message("Jellyfin", URL, 5),
    ],
    ids=["ssl", "unreachable", "timed-out"],
)
def test_a_connection_message_masks_the_password(message):
    assert "hunter2" not in message
    assert "admin:****@jellyfin" in message


@pytest.mark.parametrize(
    "answer",
    [FAILURE, requests.RequestException(URL), _answer(500)],
    ids=["no-answer", "request-error", "http-error"],
)
def test_quick_connect_returns_no_password(answer):
    with patch.object(jellyfin_auth.requests, "post", side_effect=[answer]):
        result = jellyfin_auth.initiate_quick_connect(base_url=URL)

    assert "hunter2" not in repr(result)
    assert "admin:hun" not in repr(result)


@pytest.mark.real_plex_server
def test_a_failed_plex_connection_raises_without_the_saved_password():
    config = MagicMock(plex_url="http://admin:hunter2@plex:32400", plex_token="t", plex_verify_ssl=True)
    config.plex_timeout = 5
    with patch("plexapi.server.PlexServer", side_effect=requests.ConnectionError(f"refused for {URL}")):
        with pytest.raises(ConnectionError) as raised:
            plex_client.plex_server(config.plex_url, config.plex_token, verify_ssl=True, timeout=config.plex_timeout)

    assert "hunter2" not in str(raised.value)
    assert "plex:32400" in str(raised.value)
