"""What Setup Health may write: only the settings each server type offers, and only true or false."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from media_preview_generator.servers import EmbyServer, JellyfinServer, PlexServer, ServerConfig, ServerType

CLIENTS = [
    pytest.param(JellyfinServer, ServerType.JELLYFIN, "EnableTrickplayImageExtraction", id="jellyfin"),
    pytest.param(EmbyServer, ServerType.EMBY, "EnableRealtimeMonitor", id="emby"),
    pytest.param(PlexServer, ServerType.PLEX, "FSEventLibraryUpdatesEnabled", id="plex"),
]


def _client(cls, server_type):
    return cls(
        ServerConfig(
            id="s1",
            type=server_type,
            name="S",
            enabled=True,
            url="http://server:1",
            auth={"token": "t", "api_key": "t"},
            libraries=[],
            output={},
        )
    )


def _writer(cls) -> str:
    return "_plex_http" if cls is PlexServer else "_request"


@pytest.mark.parametrize(("cls", "server_type", "flag"), CLIENTS)
@pytest.mark.parametrize("value", ["false", "true", 0, 1, None, []], ids=repr)
def test_a_value_that_is_not_true_or_false_writes_nothing(cls, server_type, flag, value):
    client = _client(cls, server_type)
    with patch.object(cls, _writer(cls)) as request:
        results = client.apply_flag_values([{"flag": flag, "value": value, "library_ids": None}])
    request.assert_not_called()
    assert results == {f":{flag}": "error: the value must be true or false"}


@pytest.mark.parametrize(("cls", "server_type", "flag"), CLIENTS)
def test_a_setting_this_app_does_not_offer_writes_nothing(cls, server_type, flag):
    client = _client(cls, server_type)
    with patch.object(cls, _writer(cls)) as request:
        results = client.apply_flag_values([{"flag": "PreferredMetadataLanguage", "value": False}])
    request.assert_not_called()
    assert results == {":PreferredMetadataLanguage": "error: this app doesn't change that setting"}
