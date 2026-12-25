"""The Emby publisher's handling of an item read that failed."""

from unittest.mock import MagicMock

import pytest

from media_preview_generator.markers.models import Marker, MarkerType
from media_preview_generator.markers.publishers.base import Capability, PublishError
from media_preview_generator.markers.publishers.emby import (
    CREDENTIALS_REJECTED,
    CREDITS_END_FEATURE,
    EmbyMarkerPublisher,
)
from media_preview_generator.markers.settings import load_server
from media_preview_generator.servers.base import ServerConfig, ServerType
from media_preview_generator.servers.emby import EmbyServer

INTRO = Marker(MarkerType.INTRO, 1_000, 30_000, ("user",))
PING = {"installed": True, "version": "1.2.0.0", "features": ["markers", CREDITS_END_FEATURE]}


def _emby() -> tuple[EmbyMarkerPublisher, MagicMock]:
    server = MagicMock(spec=EmbyServer)
    config = ServerConfig(id="e", type=ServerType.EMBY, name="Emby", enabled=True, url="http://emby", auth={})
    return EmbyMarkerPublisher(server, config, load_server({"enabled": True}, "emby")), server


@pytest.mark.parametrize(
    ("access", "state", "message"),
    [
        ("unauthorized", Capability.MISCONFIGURED, CREDENTIALS_REJECTED),
        ("forbidden", Capability.MISCONFIGURED, "administrator rights"),
        ("ok", None, "Couldn't read this Emby item"),
        ("unreachable", None, "Couldn't read this Emby item"),
    ],
)
def test_an_unreadable_item_says_when_the_credentials_were_refused(access, state, message):
    publisher, server = _emby()
    server.get_bridge_info_cached.return_value = PING
    server.get_chapters_and_versions.return_value = None
    server.get_bridge_markers_access.return_value = access

    with pytest.raises(PublishError, match=message) as caught:
        publisher.write("5", [INTRO], previous=None, duration_ms=60_000, canonical_path="/media/x.mkv")

    assert caught.value.state is state
    server.put_emby_markers.assert_not_called()
