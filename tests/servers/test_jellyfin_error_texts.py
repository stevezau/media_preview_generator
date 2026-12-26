"""Error texts the Jellyfin client returns to the UI never show a password typed into the server URL."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
import requests

from media_preview_generator.servers import JellyfinServer, ServerConfig, ServerType

FAILURE = requests.ConnectionError("Max retries exceeded with url: http://bob:hunter2@jellyfin:8096/System")


def _jellyfin() -> JellyfinServer:
    return JellyfinServer(
        ServerConfig(
            id="j",
            type=ServerType.JELLYFIN,
            name="J",
            enabled=True,
            url="http://bob:hunter2@jellyfin:8096",
            auth={"method": "api_key", "api_key": "k"},
            libraries=[],
            output={},
        )
    )


@pytest.mark.parametrize("call", ["install_plugin", "uninstall_plugin", "sync_trickplay_options"])
def test_a_request_that_fails_is_reported_with_the_password_masked(call):
    with patch.object(JellyfinServer, "_request", side_effect=FAILURE):
        result = getattr(_jellyfin(), call)()

    assert result["ok"] is False
    assert "bob:" in result["error"]
    assert "hunter2" not in str(result)


def test_a_refusal_body_is_masked_before_it_is_cut():
    """Cutting first can drop the ``@`` and leave the password unmasked."""
    body = "x" * 180 + " http://bob:hunter2@jellyfin:8096/Plugins"
    with patch.object(JellyfinServer, "_request", return_value=MagicMock(status_code=500, text=body)):
        result = _jellyfin().uninstall_plugin()

    assert result["ok"] is False
    assert "hunter2" not in str(result)
