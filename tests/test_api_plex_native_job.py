"""Setup Health's fixes for Plex's own loudness analysis and voice activity jobs: two POST routes per kind.

``.../plex-<job>`` sets Plex's server-wide job to Never; ``.../plex-<job>-library-...`` turns it off library by library.
"""

# The shared route harness exports pytest fixtures with these names.
# ruff: noqa: F811

from __future__ import annotations

from dataclasses import dataclass
from types import ModuleType
from unittest.mock import MagicMock

import pytest
from loguru import logger

from media_preview_generator.loudness import guard as loudness_guard
from media_preview_generator.markers.publishers.base import Capability, CapabilityReport
from media_preview_generator.voice import guard as voice_guard
from media_preview_generator.web.settings_manager import get_settings_manager
from tests.markers.conftest import app, client, plex_connection, seed_servers  # noqa: F401 - fixtures
from tests.markers.fakes import JELLYFIN_ENTRY, plex_server_entry
from tests.test_worker_group_policy import cpu_group, window

SHARED_FLASK_APP = "signed_in"


@dataclass(frozen=True)
class Kind:
    """What differs between the loudness routes and the voice activity routes."""

    key: str
    url: str
    library_url: str
    pref: str
    library_setter: str
    guard: ModuleType
    capability: str
    off_error: str
    name: str


KINDS = [
    Kind(
        key="loudness",
        url="/api/servers/plex-1/plex-loudness-analysis",
        library_url="/api/servers/plex-1/plex-loudness-library-analysis",
        pref="LoudnessAnalysisBehavior",
        library_setter="set_library_loudness_analysis_off",
        guard=loudness_guard,
        capability="loudness_capability",
        off_error="Loudness is off for this server",
        name="loudness analysis",
    ),
    Kind(
        key="voice",
        url="/api/servers/plex-1/plex-voice-activity",
        library_url="/api/servers/plex-1/plex-voice-library-activity",
        pref="GenerateVADBehavior",
        library_setter="set_library_voice_activity_off",
        guard=voice_guard,
        capability="voice_capability",
        off_error="Voice activity is off for this server.",
        name="voice activity",
    ),
]
_REAL_CAPABILITY = {kind.key: getattr(kind.guard, kind.capability) for kind in KINDS}


@pytest.fixture(params=KINDS, ids=lambda kind: kind.key)
def kind(request) -> Kind:
    return request.param


@pytest.fixture(autouse=True)
def ready_writer(monkeypatch, kind):
    probe = MagicMock(return_value=CapabilityReport(Capability.READY, "Ready"))
    monkeypatch.setattr(kind.guard, kind.capability, probe)
    return probe


@pytest.fixture
def live(monkeypatch, kind):
    """The client the per-library route writes through."""
    from media_preview_generator.web.routes import api_servers

    server = MagicMock()
    getattr(server, kind.library_setter).return_value = None
    monkeypatch.setattr(api_servers, "_instantiate_for_probe", lambda cfg: server)
    return server


@pytest.fixture
def library_off(live, kind):
    return getattr(live, kind.library_setter)


def _server(kind: Kind, enabled: bool = True, library_ids: list[str] | None = None) -> dict:
    return {**plex_server_entry(enabled=False), kind.key: {"enabled": enabled, "library_ids": library_ids}}


def _url(kind: Kind, scope: str) -> str:
    return {"server": kind.url, "library": kind.library_url}[scope]


SCOPES = pytest.mark.parametrize("scope", ["server", "library"])


@SCOPES
def test_needs_authentication(app, seed_servers, plex_connection, library_off, kind, scope):
    seed_servers(_server(kind))

    response = app.test_client().post(_url(kind, scope), json={"library_ids": ["1"]})

    assert response.status_code == 401
    plex_connection.put.assert_not_called()
    library_off.assert_not_called()


@SCOPES
def test_no_cpu_capacity_refuses(client, seed_servers, plex_connection, library_off, kind, scope):
    seed_servers(_server(kind))
    get_settings_manager().update_worker_groups([])

    response = client.post(_url(kind, scope), json={"library_ids": ["1"]})

    assert response.status_code == 409
    assert "CPU worker group" in response.get_json()["error"]
    plex_connection.put.assert_not_called()
    library_off.assert_not_called()


def test_cpu_hours_fully_blocked_by_the_pause_schedule_refuse(client, seed_servers, plex_connection, kind):
    seed_servers(_server(kind))
    settings = get_settings_manager()
    settings.update_worker_groups([cpu_group(availability=window([0]))])
    settings.set(
        "quiet_hours",
        {"enabled": True, "day_basis": "start", "windows": [{"days": ["mon"], "start": "23:00", "end": "07:00"}]},
    )

    assert client.post(kind.url).status_code == 409
    plex_connection.put.assert_not_called()


@pytest.mark.parametrize(
    "library_ids", [None, ["1"], ["1", "2"]], ids=["default-libraries", "partial-selection", "all-video"]
)
def test_sets_only_this_jobs_pref_to_never(client, seed_servers, plex_connection, ready_writer, kind, library_ids):
    seed_servers(_server(kind, library_ids=library_ids))

    assert client.post(kind.url).get_json() == {"ok": True, "error": ""}

    plex_connection.put.assert_called_once_with(f"/:/prefs?{kind.pref}=never")
    ready_writer.assert_called_once()
    live_server, cfg = ready_writer.call_args.args
    assert live_server.id == cfg.id == "plex-1"
    assert getattr(cfg, kind.key)["library_ids"] == library_ids


@pytest.mark.parametrize("case", ["not-plex", "disabled-server", "job-off", "unknown-server"])
def test_refuses_a_server_the_row_could_not_show_for(client, seed_servers, plex_connection, kind, case):
    server, url, status, error = {
        "not-plex": (JELLYFIN_ENTRY, kind.url, 400, "This server isn't Plex."),
        "disabled-server": ({**_server(kind), "enabled": False}, kind.url, 409, "is disabled"),
        "job-off": (_server(kind, enabled=False), kind.url, 400, kind.off_error),
        "unknown-server": (_server(kind), kind.url.replace("plex-1", "nope"), 404, "not found"),
    }[case]
    seed_servers(server)

    response = client.post(url)

    assert response.status_code == status
    assert error in response.get_json()["error"]
    plex_connection.put.assert_not_called()


@pytest.mark.parametrize("library_ids", [[], ["missing"]])
def test_no_chosen_library_refuses_without_probing_or_writing(
    client, seed_servers, plex_connection, ready_writer, kind, library_ids
):
    seed_servers(_server(kind, library_ids=library_ids))

    response = client.post(kind.url)

    assert response.status_code == 409
    assert response.get_json() == {
        "ok": False,
        "error": f"Choose at least one movie or TV library for {kind.name} first.",
    }
    ready_writer.assert_not_called()
    plex_connection.put.assert_not_called()


def test_plexs_refusal_is_reported_not_raised(client, seed_servers, plex_connection, kind):
    seed_servers(_server(kind))
    plex_connection.put.side_effect = RuntimeError("(401) unauthorized")

    assert client.post(kind.url).get_json() == {"ok": False, "error": "(401) unauthorized"}


def test_plex_error_masks_credentials_in_response_and_log(client, seed_servers, plex_connection, kind):
    seed_servers(_server(kind))
    plex_connection.put.side_effect = RuntimeError("Failed /:/prefs?X-Plex-Token=private-review-token")
    messages: list[str] = []
    sink = logger.add(lambda message: messages.append(message.record["message"]))
    try:
        response = client.post(kind.url)
    finally:
        logger.remove(sink)

    assert response.status_code == 200
    assert response.get_json() == {"ok": False, "error": "Failed /:/prefs?X-Plex-Token=****"}
    assert "private-review-token" not in "\n".join(messages)


@pytest.mark.parametrize("state", [state for state in Capability if state is not Capability.READY])
def test_the_writer_must_still_be_ready_when_the_action_runs(
    client, seed_servers, plex_connection, ready_writer, kind, state
):
    seed_servers(_server(kind))
    ready_writer.return_value = CapabilityReport(state, "Writer is unavailable now")

    response = client.post(kind.url)

    assert response.status_code == 409
    assert response.get_json() == {"ok": False, "error": "Writer is unavailable now"}
    plex_connection.put.assert_not_called()


def test_a_missing_local_database_refuses(client, seed_servers, plex_connection, monkeypatch, kind):
    seed_servers({**_server(kind), "output": {}})
    monkeypatch.setattr(kind.guard, kind.capability, _REAL_CAPABILITY[kind.key])

    response = client.post(kind.url)

    assert response.status_code == 409
    assert response.get_json()["ok"] is False
    assert "local Plex config folder" in response.get_json()["error"]
    plex_connection.put.assert_not_called()


def test_a_failed_probe_refuses_without_leaking_connection_details(
    client, seed_servers, plex_connection, ready_writer, kind
):
    seed_servers(_server(kind))
    ready_writer.side_effect = RuntimeError("unavailable ?X-Plex-Token=test-private-token")

    response = client.post(kind.url)

    assert response.status_code == 409
    assert response.get_json() == {
        "ok": False,
        "error": f"Couldn't check {kind.name}. Check the Plex connection, then check Setup Health again.",
    }
    plex_connection.put.assert_not_called()


def test_library_off_turns_off_the_chosen_libraries(client, seed_servers, library_off, kind):
    seed_servers(_server(kind))

    assert client.post(kind.library_url, json={"library_ids": ["1"]}).get_json() == {"ok": True, "error": ""}
    library_off.assert_called_once_with(["1"])


@pytest.mark.parametrize("body", [{}, {"library_ids": []}, {"library_ids": "1"}, {"library_ids": [1]}])
def test_library_off_needs_a_nonempty_list_of_ids(client, seed_servers, library_off, kind, body):
    seed_servers(_server(kind))

    assert client.post(kind.library_url, json=body).status_code == 400
    library_off.assert_not_called()


def test_library_off_refuses_ids_outside_the_selection(client, seed_servers, library_off, kind):
    seed_servers(_server(kind, library_ids=["1"]))

    assert client.post(kind.library_url, json={"library_ids": ["1", "2"]}).status_code == 400
    library_off.assert_not_called()


def test_library_off_refuses_when_the_job_is_off(client, seed_servers, library_off, kind):
    seed_servers(_server(kind, enabled=False))

    response = client.post(kind.library_url, json={"library_ids": ["1"]})

    assert response.status_code == 400
    assert response.get_json()["error"] == kind.off_error
    library_off.assert_not_called()


def test_library_off_reports_plexs_refusal(client, seed_servers, library_off, kind):
    seed_servers(_server(kind))
    library_off.return_value = "Filmer: (401) unauthorized"

    assert client.post(kind.library_url, json={"library_ids": ["1"]}).get_json() == {
        "ok": False,
        "error": "Filmer: (401) unauthorized",
    }


def test_library_off_needs_a_ready_writer(client, seed_servers, library_off, ready_writer, kind):
    seed_servers(_server(kind))
    ready_writer.return_value = CapabilityReport(Capability.DISABLED, "Not ready")

    assert client.post(kind.library_url, json={"library_ids": ["1"]}).status_code == 409
    library_off.assert_not_called()


@pytest.mark.parametrize("case", ["emby", "jellyfin", "unknown-id"])
def test_library_off_refuses_non_plex_and_unknown_servers(client, seed_servers, library_off, kind, case):
    server, url, status = {
        "emby": ({**JELLYFIN_ENTRY, "type": "emby"}, kind.library_url, 400),
        "jellyfin": (JELLYFIN_ENTRY, kind.library_url, 400),
        "unknown-id": (_server(kind), kind.library_url.replace("plex-1", "nope"), 404),
    }[case]
    seed_servers(server)

    assert client.post(url, json={"library_ids": ["1"]}).status_code == status
    library_off.assert_not_called()
