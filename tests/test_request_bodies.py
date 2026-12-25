"""Every route that reads a JSON body answers a body it can't use with a JSON 400 and changes nothing."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from media_preview_generator.web.jobs import PRIORITY_HIGH, get_job_manager
from media_preview_generator.web.settings_manager import get_settings_manager

SHARED_FLASK_APP = "signed_in"

_NODE = {
    "id": "n1",
    "name": "Garage",
    "url": "http://node.example:9191",
    "key": "k" * 32,
    "enabled": True,
    "path_mappings": [],
}

# A signed-in page posts each of these with an object, and the route can do nothing without it.
REQUIRED_BODY_ROUTES = [
    ("POST", "/api/auth/login"),
    ("POST", "/api/token/set"),
    ("POST", "/api/jobs"),
    ("POST", "/api/jobs/manual"),
    ("POST", "/api/jobs/any/priority"),
    ("POST", "/api/jobs/cancel-bulk"),
    ("POST", "/api/servers"),
    ("PUT", "/api/servers/jf"),
    ("PATCH", "/api/servers/jf"),
    ("POST", "/api/servers/test-connection"),
    ("PATCH", "/api/servers/jf/enabled"),
    ("POST", "/api/servers/jf/previews-readiness/dismiss"),
    ("POST", "/api/servers/jf/previews-readiness/undismiss"),
    ("POST", "/api/servers/jf/vendor-extraction"),
    ("POST", "/api/servers/jf/scheduled-trickplay"),
    ("POST", "/api/servers/plex/plex-library-markers"),
    ("POST", "/api/servers/plex/plex-marker-detection"),
    ("POST", "/api/servers/plex/plex-loudness-library-analysis"),
    ("POST", "/api/servers/plex/plex-voice-library-activity"),
    ("POST", "/api/plex/test"),
    ("POST", "/api/system/config-health/dismiss"),
    ("POST", "/api/nodes/probe"),
    ("POST", "/api/nodes"),
    ("PUT", "/api/nodes/n1"),
    ("POST", "/api/markers/item/redetect"),
    ("POST", "/api/markers/item/use-ours"),
    ("POST", "/api/markers/item/forget"),
    ("POST", "/api/markers/item/remove-server-markers"),
    ("POST", "/api/markers/item/markers"),
    ("DELETE", "/api/markers/item/markers"),
    ("POST", "/api/markers/season/publish"),
]

# Called with no body to mean "the defaults".
OPTIONAL_BODY_ROUTES = [
    ("POST", "/api/jobs/clear"),
    ("POST", "/api/workers/add"),
    ("POST", "/api/workers/remove"),
    ("POST", "/api/servers/jf/trickplay-fix-all"),
    ("POST", "/api/servers/jf/health-check/apply"),
    ("POST", "/api/nodes/n1/test-access"),
    ("POST", "/api/plex/libraries"),
    ("POST", "/api/markers/jobs"),
    ("POST", "/api/markers/reconcile"),
    ("POST", "/api/loudness/jobs"),
    ("POST", "/api/voice/jobs"),
]

UNUSABLE_BODIES = {
    "malformed": {"data": '{"name": "x",}', "content_type": "application/json"},
    "no-json-type": {"data": '{"name": "x"}'},
    "list": {"json": ["name"]},
    "string": {"json": "name"},
    "null": {"data": "null", "content_type": "application/json"},
}


@pytest.fixture
def client(shared_flask_app, monkeypatch):
    # /api/token/set refuses before it reads the body while the environment sets the token.
    monkeypatch.delenv("WEB_AUTH_TOKEN")
    settings = get_settings_manager()
    settings.set(
        "media_servers",
        [
            {"id": "jf", "type": "jellyfin", "name": "JF", "enabled": True, "url": "http://jf.example:8096"},
            {"id": "plex", "type": "plex", "name": "Plex", "enabled": True, "url": "http://plex.example:32400"},
        ],
    )
    settings.update_nodes([dict(_NODE)])
    client = shared_flask_app.test_client()
    with client.session_transaction() as session:
        session["authenticated"] = True
    return client


@pytest.fixture
def settings_before(client):
    settings = get_settings_manager()
    return {key: settings.get(key) for key in ("media_servers", "nodes", "worker_groups")}


def _ids(routes):
    return [f"{method} {url}" for method, url in routes]


@pytest.mark.parametrize("body", UNUSABLE_BODIES.values(), ids=UNUSABLE_BODIES)
@pytest.mark.parametrize(
    ("method", "url"),
    REQUIRED_BODY_ROUTES + OPTIONAL_BODY_ROUTES,
    ids=_ids(REQUIRED_BODY_ROUTES + OPTIONAL_BODY_ROUTES),
)
def test_unusable_body_is_a_json_400_that_changes_nothing(client, settings_before, method, url, body):
    resp = client.open(url, method=method, **body)

    assert resp.status_code == 400, resp.get_data(as_text=True)
    assert resp.is_json
    assert resp.get_json()["error"].startswith("The request body must be ")
    assert get_job_manager().get_all_jobs() == []
    settings = get_settings_manager()
    assert {key: settings.get(key) for key in settings_before} == settings_before


@pytest.mark.parametrize(("method", "url"), REQUIRED_BODY_ROUTES, ids=_ids(REQUIRED_BODY_ROUTES))
def test_missing_body_is_a_json_400_when_the_route_needs_one(client, method, url):
    resp = client.open(url, method=method)

    assert resp.status_code == 400, resp.get_data(as_text=True)
    assert resp.get_json()["error"].startswith("The request body must be ")


@pytest.mark.parametrize("content_type", [None, "application/json"])
@pytest.mark.parametrize(("method", "url"), OPTIONAL_BODY_ROUTES, ids=_ids(OPTIONAL_BODY_ROUTES))
def test_missing_body_means_the_defaults_when_the_body_is_optional(client, method, url, content_type):
    job = MagicMock(to_dict=lambda: {"id": "job-1"})
    server = MagicMock()
    server.apply_recommended_settings.return_value = {}
    server.trickplay_fix_all.return_value = {"ok": True}
    with (
        patch("media_preview_generator.web.routes.api_servers._instantiate_for_probe", return_value=server),
        patch("media_preview_generator.web.routes.api_nodes.run_test_access", return_value={"libraries": []}),
        patch("media_preview_generator.markers.triggers.create_intro_credits_job", return_value=job),
        patch("media_preview_generator.loudness.job.create_loudness_job", return_value=job),
        patch("media_preview_generator.voice.job.create_voice_job", return_value=job),
    ):
        resp = client.open(url, method=method, data="", content_type=content_type)

    assert "request body" not in resp.get_data(as_text=True)


@pytest.mark.parametrize("ids", ["12", {"1": True}, [1], [["1"]], 5])
@pytest.mark.parametrize("field", ["library_ids", "library_names"])
def test_library_picks_must_be_a_list_of_text(client, field, ids):
    with patch("media_preview_generator.web.routes.api_jobs._start_job_async") as start:
        resp = client.post("/api/jobs", json={field: ids})

    assert (resp.status_code, resp.get_json()) == (400, {"error": f"{field} must be a list of text values"})
    start.assert_not_called()


# ---- priority ----

_BAD_PRIORITIES = ["urgent", 0, 4, True, "1", [2], None]


@pytest.mark.parametrize("priority", _BAD_PRIORITIES)
@pytest.mark.parametrize(
    ("url", "body"),
    [
        ("/api/jobs", {"library_ids": ["1"]}),
        ("/api/jobs/manual", {"file_paths": ["/media/a.mkv"]}),
        ("/api/markers/jobs", {}),
        ("/api/markers/reconcile", {}),
    ],
)
def test_a_priority_that_is_not_one_starts_no_job(client, url, body, priority):
    resp = client.post(url, json={**body, "priority": priority})

    assert (resp.status_code, resp.get_json()) == (400, {"error": "priority must be 1, 2, 3, high, normal or low"})
    assert get_job_manager().get_all_jobs() == []


@pytest.mark.parametrize("priority", _BAD_PRIORITIES)
def test_changing_to_a_priority_that_is_not_one_keeps_the_old_one(client, priority):
    job = get_job_manager().create_job(library_name="TV", priority=PRIORITY_HIGH)

    resp = client.post(f"/api/jobs/{job.id}/priority", json={"priority": priority})

    assert resp.status_code == 400
    assert get_job_manager().get_job(job.id).priority == PRIORITY_HIGH


@pytest.mark.parametrize(("sent", "stored"), [("high", 1), (" Low ", 3), (2, 2)])
def test_every_spelling_of_a_priority_is_stored_as_its_number(client, sent, stored):
    with patch("media_preview_generator.web.routes.api_jobs._start_job_async"):
        created = client.post("/api/jobs/manual", json={"file_paths": ["/media/a.mkv"], "priority": sent})
    job_id = created.get_json()["id"]
    changed = client.post(f"/api/jobs/{job_id}/priority", json={"priority": sent})

    assert (created.get_json()["priority"], changed.get_json()["priority"]) == (stored, stored)
