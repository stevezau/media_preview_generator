"""A scan of an Emby or Jellyfin home video library says why it finds nothing, and so do the pickers."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from media_preview_generator.processing.emby import EmbyProcessor
from media_preview_generator.processing.jellyfin import JellyfinProcessor
from media_preview_generator.servers import Library, ServerConfig, ServerType
from media_preview_generator.servers.base import scan_unsupported_note

SHARED_FLASK_APP = "signed_in"

HOME_VIDEOS = Library(id="7", name="Family", remote_paths=("/family",), enabled=True, kind="homevideos")
JELLYFIN_NOTE = "Jellyfin home video libraries aren't supported yet, so a scan finds nothing in this one."


@pytest.mark.parametrize(
    ("server_type", "kind", "label"),
    [
        (ServerType.JELLYFIN, "homevideos", "Jellyfin home video"),
        (ServerType.EMBY, "homevideos", "Emby home video"),
        (ServerType.EMBY, "musicvideos", "Emby music video"),
        (ServerType.JELLYFIN, "photos", "Jellyfin photo"),
        (ServerType.JELLYFIN, "movies", None),
        (ServerType.JELLYFIN, "tvshows", None),
        (ServerType.JELLYFIN, None, None),
        (ServerType.PLEX, "photo", None),
        (ServerType.PLEX, "movie", None),
    ],
)
def test_the_note_names_only_the_libraries_a_scan_cannot_list(server_type, kind, label):
    expected = f"{label} libraries aren't supported yet, so a scan finds nothing in this one." if label else ""

    assert scan_unsupported_note(server_type, kind) == expected


def _config(server_type: ServerType) -> ServerConfig:
    return ServerConfig(
        id="s1", type=server_type, name="S", enabled=True, url="http://test", auth={}, libraries=[HOME_VIDEOS]
    )


@pytest.mark.parametrize(
    ("processor", "server_type"),
    [(JellyfinProcessor, ServerType.JELLYFIN), (EmbyProcessor, ServerType.EMBY)],
)
@pytest.mark.parametrize("scan", ["full", "recently_added"])
def test_a_scan_logs_why_a_home_video_library_is_empty(processor, server_type, scan, loguru_caplog):
    client = MagicMock()
    client.list_libraries.return_value = [HOME_VIDEOS]
    client.list_items.return_value = iter([])
    client.iter_items.return_value = iter([])
    runner = processor()

    with patch.object(runner, "_make_client", return_value=client):
        if scan == "full":
            assert list(runner.list_canonical_paths(_config(server_type))) == []
        else:
            assert list(runner.scan_recently_added(_config(server_type), lookback_hours=24)) == []

    warnings = [r.getMessage() for r in loguru_caplog.records if r.levelname == "WARNING"]
    assert warnings == [f"'Family': {scan_unsupported_note(server_type, 'homevideos')}"]


def test_the_server_and_the_job_pickers_carry_the_note(client, auth_headers):
    from media_preview_generator.web.settings_manager import get_settings_manager

    get_settings_manager().set(
        "media_servers",
        [
            {
                "id": "j1",
                "type": "jellyfin",
                "name": "J",
                "enabled": True,
                "url": "http://test",
                "auth": {"api_key": "k"},
                "libraries": [
                    {"id": "7", "name": "Family", "remote_paths": [], "enabled": True, "kind": "homevideos"},
                    {"id": "8", "name": "Films", "remote_paths": [], "enabled": True, "kind": "movies"},
                ],
            }
        ],
    )

    server = client.get("/api/servers/j1", headers=auth_headers).get_json()
    listed = client.get("/api/servers", headers=auth_headers).get_json()["servers"][0]
    registry = MagicMock()
    registry.get.return_value.type = ServerType.JELLYFIN
    registry.get.return_value.list_libraries.return_value = [
        HOME_VIDEOS,
        Library(id="8", name="Films", remote_paths=(), enabled=True, kind="movies"),
    ]
    with patch("media_preview_generator.servers.ServerRegistry.from_settings", return_value=registry):
        picker = client.get("/api/libraries", headers=auth_headers).get_json()["libraries"]

    assert server["library_notes"] == listed["library_notes"] == {"7": JELLYFIN_NOTE}
    assert {row["id"]: row["scan_note"] for row in picker} == {"7": JELLYFIN_NOTE, "8": ""}
