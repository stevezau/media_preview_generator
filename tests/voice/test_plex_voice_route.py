"""Setup Health's fixes for Plex's own voice activity job: the two POST routes."""

from __future__ import annotations

# The shared route harness exports pytest fixtures with these names.
# ruff: noqa: F811
from unittest.mock import MagicMock

import pytest

from media_preview_generator.markers.publishers.base import Capability, CapabilityReport
from media_preview_generator.voice import guard

from ..markers.test_plex_detection_route import JELLYFIN, _plex, conn, seed  # noqa: F401 - fixtures

URL = "/api/servers/plex-1/plex-voice-activity"
LIB_URL = "/api/servers/plex-1/plex-voice-library-activity"


SHARED_FLASK_APP = "signed_in"


@pytest.fixture(autouse=True)
def ready_writer(monkeypatch):
    probe = MagicMock(return_value=CapabilityReport(Capability.READY, "Ready"))
    monkeypatch.setattr(guard, "voice_capability", probe)
    return probe


def _voice_plex(enabled: bool = True, library_ids=None) -> dict:
    return {**_plex(enabled=False), "voice": {"enabled": enabled, "library_ids": library_ids}}


@pytest.fixture
def live(monkeypatch):
    from media_preview_generator.web.routes import api_servers

    server = MagicMock()
    server.set_voice_activity_never.return_value = None
    server.set_library_voice_activity_off.return_value = None
    monkeypatch.setattr(api_servers, "_instantiate_for_probe", lambda cfg: server)
    return server


def test_needs_authentication(app, seed, conn):  # noqa: F811
    seed(_voice_plex())
    assert app.test_client().post(URL).status_code == 401
    assert app.test_client().post(LIB_URL, json={"library_ids": ["1"]}).status_code == 401


def test_sets_only_the_voice_pref_to_never(client, seed, conn, ready_writer):  # noqa: F811
    seed(_voice_plex())
    assert client.post(URL).get_json() == {"ok": True, "error": ""}
    conn.query.assert_called_once_with("/:/prefs?GenerateVADBehavior=never", method=conn._session.put)
    live_server, cfg = ready_writer.call_args.args
    assert live_server.id == cfg.id == "plex-1"


def test_never_reports_plexs_refusal(client, seed, conn):  # noqa: F811
    seed(_voice_plex())
    conn.query.side_effect = RuntimeError("(401) unauthorized")
    assert client.post(URL).get_json() == {"ok": False, "error": "(401) unauthorized"}


@pytest.mark.parametrize(
    ("server", "url", "status"),
    [
        (JELLYFIN, URL, 400),
        ({**_voice_plex(), "enabled": False}, URL, 409),
        (_voice_plex(enabled=False), URL, 400),
        (_voice_plex(), "/api/servers/nope/plex-voice-activity", 404),
    ],
    ids=["not-plex", "disabled-server", "voice-off", "unknown-server"],
)
def test_never_refuses_a_server_the_row_could_not_show_for(client, seed, conn, server, url, status):  # noqa: F811
    seed(server)
    assert client.post(url).status_code == status
    conn.query.assert_not_called()


def test_never_needs_a_chosen_library(client, seed, conn, ready_writer):  # noqa: F811
    seed(_voice_plex(library_ids=[]))
    response = client.post(URL)
    assert response.status_code == 409
    assert response.get_json()["error"] == "Choose at least one movie or TV library for voice activity first."
    conn.query.assert_not_called()


def test_never_needs_cpu_capacity(client, seed, conn):  # noqa: F811
    from media_preview_generator.web.settings_manager import get_settings_manager

    seed(_voice_plex())
    get_settings_manager().update_worker_groups([])
    response = client.post(URL)
    assert response.status_code == 409
    assert "CPU worker group" in response.get_json()["error"]
    conn.query.assert_not_called()


@pytest.mark.parametrize("state", [state for state in Capability if state is not Capability.READY])
def test_never_needs_a_ready_writer(client, seed, conn, ready_writer, state):  # noqa: F811
    seed(_voice_plex())
    ready_writer.return_value = CapabilityReport(state, "Writer is unavailable now")
    response = client.post(URL)
    assert response.status_code == 409
    assert response.get_json() == {"ok": False, "error": "Writer is unavailable now"}
    conn.query.assert_not_called()


def test_never_probe_failure_does_not_leak_details(client, seed, conn, ready_writer):  # noqa: F811
    seed(_voice_plex())
    ready_writer.side_effect = RuntimeError("?X-Plex-Token=private")
    response = client.post(URL)
    assert response.status_code == 409
    assert response.get_json() == {
        "ok": False,
        "error": "Couldn't check voice activity. Check the Plex connection, then check Setup Health again.",
    }


def test_library_off_turns_off_the_chosen_libraries(client, seed, live):  # noqa: F811
    seed(_voice_plex())
    assert client.post(LIB_URL, json={"library_ids": ["1"]}).get_json() == {"ok": True, "error": ""}
    live.set_library_voice_activity_off.assert_called_once_with(["1"])


@pytest.mark.parametrize("body", [{}, {"library_ids": []}, {"library_ids": "1"}, {"library_ids": [1]}])
def test_library_off_needs_a_nonempty_list_of_ids(client, seed, live, body):  # noqa: F811
    seed(_voice_plex())
    assert client.post(LIB_URL, json=body).status_code == 400
    live.set_library_voice_activity_off.assert_not_called()


def test_library_off_refuses_ids_outside_the_selection(client, seed, live):  # noqa: F811
    seed(_voice_plex(library_ids=["1"]))
    resp = client.post(LIB_URL, json={"library_ids": ["1", "2"]})
    assert resp.status_code == 400
    live.set_library_voice_activity_off.assert_not_called()


def test_library_off_refuses_when_voice_is_off(client, seed, live):  # noqa: F811
    seed(_voice_plex(enabled=False))
    resp = client.post(LIB_URL, json={"library_ids": ["1"]})
    assert resp.status_code == 400 and "Voice activity is off" in resp.get_json()["error"]


def test_library_off_needs_cpu_capacity(client, seed, live):  # noqa: F811
    from media_preview_generator.web.settings_manager import get_settings_manager

    seed(_voice_plex())
    get_settings_manager().update_worker_groups([])
    assert client.post(LIB_URL, json={"library_ids": ["1"]}).status_code == 409
    live.set_library_voice_activity_off.assert_not_called()


def test_library_off_reports_plexs_refusal(client, seed, live):  # noqa: F811
    seed(_voice_plex())
    live.set_library_voice_activity_off.return_value = "Filmer: (401) unauthorized"
    assert client.post(LIB_URL, json={"library_ids": ["1"]}).get_json() == {
        "ok": False,
        "error": "Filmer: (401) unauthorized",
    }


def test_library_off_needs_a_ready_writer(client, seed, live, ready_writer):  # noqa: F811
    seed(_voice_plex())
    ready_writer.return_value = CapabilityReport(next(c for c in Capability if c is not Capability.READY), "Not ready")
    assert client.post(LIB_URL, json={"library_ids": ["1"]}).status_code == 409
    live.set_library_voice_activity_off.assert_not_called()


@pytest.mark.parametrize("server", [JELLYFIN, {**JELLYFIN, "type": "emby"}], ids=["jellyfin", "emby"])
def test_library_off_refuses_non_plex_servers(client, seed, live, server):  # noqa: F811
    seed(server)
    assert client.post(LIB_URL, json={"library_ids": ["1"]}).status_code == 400
    live.set_library_voice_activity_off.assert_not_called()
