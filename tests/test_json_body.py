"""Routes that read a JSON body answer a JSON 400 when the body isn't an object, and change nothing."""

from __future__ import annotations

import pytest

from media_preview_generator.web.settings_manager import get_settings_manager

SHARED_FLASK_APP = "signed_in"

BODY_REQUIRED = [
    ("POST", "/api/inspector/status"),
    ("POST", "/api/inspector/show"),
    ("POST", "/api/inspector/delete-preview"),
    ("POST", "/api/library-health/plex-reread"),
    ("POST", "/api/library-health/chapters-job"),
    ("POST", "/api/quiet-hours"),
    ("POST", "/api/schedules"),
    ("PUT", "/api/schedules/any"),
    ("POST", "/api/servers/auth/emby/password"),
    ("POST", "/api/servers/auth/jellyfin/password"),
    ("POST", "/api/servers/auth/jellyfin/quick-connect/initiate"),
    ("POST", "/api/servers/auth/jellyfin/quick-connect/poll"),
    ("POST", "/api/servers/auth/jellyfin/quick-connect/exchange"),
    ("POST", "/api/settings"),
    ("PUT", "/api/settings/log-level"),
    ("POST", "/api/settings/validate-local-path"),
    ("POST", "/api/settings/validate-plex-config-folder"),
    ("POST", "/api/settings/validate-jellyfin-config-folder"),
    ("POST", "/api/settings/backups/restore"),
    ("POST", "/api/setup/state"),
    ("POST", "/api/setup/set-token"),
    ("POST", "/api/setup/validate-paths"),
]
BODY_OPTIONAL = [
    ("POST", "/api/settings/plex_webhook/register"),
    ("POST", "/api/settings/plex_webhook/unregister"),
]
NOT_AN_OBJECT = {"error": "Send a JSON object as the request body, with Content-Type: application/json."}


@pytest.fixture
def send(client, auth_headers):
    return lambda method, url, **body: client.open(url, method=method, headers=auth_headers, **body)


@pytest.mark.parametrize(("method", "url"), BODY_REQUIRED + BODY_OPTIONAL)
@pytest.mark.parametrize(
    "body",
    [
        {"json": ["enabled"]},
        {"json": "text"},
        {"json": 5},
        {"data": '{"a": 1,}', "content_type": "application/json"},
        {"data": '{"a": 1}', "content_type": "text/plain"},
    ],
    ids=["list", "string", "number", "broken-json", "wrong-content-type"],
)
def test_a_body_that_is_not_an_object_is_refused(send, method, url, body):
    before = get_settings_manager().get_all()

    resp = send(method, url, **body)

    assert resp.status_code == 400
    assert resp.get_json() == NOT_AN_OBJECT
    assert get_settings_manager().get_all() == before


@pytest.mark.parametrize(("method", "url"), BODY_REQUIRED)
def test_a_missing_body_is_refused_where_the_route_needs_one(send, method, url):
    resp = send(method, url)

    assert resp.status_code == 400
    assert resp.get_json() == NOT_AN_OBJECT


@pytest.mark.parametrize(("method", "url"), BODY_OPTIONAL)
def test_the_webhook_routes_take_their_server_from_the_address_alone(send, method, url):
    resp = send(method, f"{url}?server_id=missing")

    assert resp.status_code == 404
    assert resp.get_json()["reason"] == "server_not_found"
