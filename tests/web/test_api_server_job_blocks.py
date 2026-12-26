"""PUT /api/servers/<id> and the per-server blocks of the jobs Plex also has: ``loudness`` and ``voice``."""

from __future__ import annotations

import pytest

from media_preview_generator.web.settings_manager import get_settings_manager
from tests.markers.conftest import api_headers

SHARED_FLASK_APP = "signed_in"

OFF = {"enabled": False, "library_ids": None}


@pytest.fixture(params=["loudness", "voice"])
def key(request) -> str:
    return request.param


def _seed(server_type: str = "plex", **fields) -> str:
    entry = {
        "id": "s-1",
        "type": server_type,
        "name": "server",
        "enabled": True,
        "url": "http://x:1",
        "auth": {},
        "libraries": [],
        "path_mappings": [],
        "exclude_paths": [],
        "output": {"plex_config_folder": "/tmp"} if server_type == "plex" else {},
        **fields,
    }
    get_settings_manager().set("media_servers", [entry])
    return entry["id"]


def _library(library_id: str, kind: str) -> dict:
    return {"id": library_id, "name": library_id, "kind": kind, "enabled": True, "remote_paths": []}


def _saved_server() -> dict:
    return get_settings_manager().get("media_servers")[0]


def test_enabling_keeps_the_stored_library_choice(client, key):
    sid = _seed(**{key: {"enabled": False, "library_ids": ["4"]}})

    response = client.put(f"/api/servers/{sid}", headers=api_headers(), json={key: {"enabled": True}})

    assert response.status_code == 200, response.get_json()
    assert _saved_server()[key] == {"enabled": True, "library_ids": ["4"]}
    assert response.get_json()[key] == {"enabled": True, "library_ids": ["4"]}


@pytest.mark.parametrize("enabled", ["false", "true", "", 0, 1, {}, [], None])
def test_a_non_boolean_enable_is_refused_and_changes_nothing(client, key, enabled):
    sid = _seed(**{key: OFF})

    response = client.put(f"/api/servers/{sid}", headers=api_headers(), json={key: {"enabled": enabled}})

    assert response.status_code == 400
    assert response.get_json()["error"] == f"{key}.enabled must be a boolean"
    assert _saved_server()[key] == OFF


def test_a_save_without_the_block_carries_it_forward(client, key):
    """The Edit dialog's "copy to other servers" and API clients save one field at a time."""
    sid = _seed(**{key: {"enabled": True, "library_ids": ["2"]}})

    response = client.put(f"/api/servers/{sid}", headers=api_headers(), json={"name": "renamed"})

    assert response.status_code == 200, response.get_json()
    assert _saved_server()[key] == {"enabled": True, "library_ids": ["2"]}


def test_a_server_without_a_block_gets_it_switched_off_and_keeps_the_other_one(client, key):
    other = {"loudness": "voice", "voice": "loudness"}[key]
    sid = _seed(**{other: {"enabled": True, "library_ids": None}})

    response = client.put(f"/api/servers/{sid}", headers=api_headers(), json={"name": "renamed"})

    assert response.status_code == 200, response.get_json()
    assert _saved_server()[key] == OFF
    assert _saved_server()[other] == {"enabled": True, "library_ids": None}


@pytest.mark.parametrize("server_type", ["jellyfin", "emby"])
def test_only_plex_servers_keep_the_block(client, key, server_type):
    sid = _seed(server_type)

    response = client.put(f"/api/servers/{sid}", headers=api_headers(), json={"name": "renamed", key: {}})

    assert response.status_code == 200, response.get_json()
    assert key not in _saved_server()


def test_a_chosen_music_library_is_refused(client, key):
    sid = _seed(**{key: OFF})

    response = client.put(
        f"/api/servers/{sid}",
        headers=api_headers(),
        json={"libraries": [_library("music", "track")], key: {"enabled": True, "library_ids": ["music"]}},
    )

    assert response.status_code == 400
    assert "movie and TV" in response.get_json()["error"]
    assert _saved_server()[key] == OFF


def test_a_chosen_library_that_is_now_music_is_refused_when_only_libraries_are_saved(client, key):
    block = {"enabled": True, "library_ids": ["4"]}
    sid = _seed(libraries=[_library("4", "movie")], **{key: block})

    response = client.put(f"/api/servers/{sid}", headers=api_headers(), json={"libraries": [_library("4", "track")]})

    assert response.status_code == 400
    assert "movie and TV" in response.get_json()["error"]
    assert _saved_server()["libraries"] == [_library("4", "movie")]
