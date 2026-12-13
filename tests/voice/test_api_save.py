"""The voice block on the servers PUT route mirrors the loudness save."""

from __future__ import annotations

from media_preview_generator.web.settings_manager import get_settings_manager
from tests.loudness.test_api import _add_plex
from tests.markers.conftest import api_headers

SHARED_FLASK_APP = "signed_in"


def _saved():
    return get_settings_manager().get("media_servers")[0].get("voice")


def test_save_enables_voice_and_keeps_the_library_choice(client):
    sid = _add_plex()
    get_settings_manager().set(
        "media_servers",
        [{**get_settings_manager().get("media_servers")[0], "voice": {"enabled": False, "library_ids": ["4"]}}],
    )
    resp = client.put(f"/api/servers/{sid}", headers=api_headers(), json={"voice": {"enabled": True}})
    assert resp.status_code == 200, resp.get_json()
    assert _saved() == {"enabled": True, "library_ids": ["4"]}


def test_save_rejects_non_boolean_enable(client):
    sid = _add_plex()
    resp = client.put(f"/api/servers/{sid}", headers=api_headers(), json={"voice": {"enabled": "true"}})
    assert resp.status_code == 400
    assert resp.get_json()["error"] == "voice.enabled must be a boolean"


def test_save_without_voice_key_defaults_to_off_and_leaves_loudness_alone(client):
    sid = _add_plex(loudness={"enabled": True, "library_ids": None})
    resp = client.put(f"/api/servers/{sid}", headers=api_headers(), json={"name": "renamed"})
    assert resp.status_code == 200, resp.get_json()
    assert _saved() == {"enabled": False, "library_ids": None}
    assert get_settings_manager().get("media_servers")[0]["loudness"]["enabled"] is True
