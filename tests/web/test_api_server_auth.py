"""Tests for the vendor auth-flow API endpoints used by the Add Server wizard."""

from __future__ import annotations

import copy

import pytest

from media_preview_generator.servers.emby_auth import EmbyAuthResult
from media_preview_generator.servers.jellyfin_auth import (
    JellyfinAuthResult,
    QuickConnectInitiation,
)
from media_preview_generator.web.settings_manager import get_settings_manager

SHARED_FLASK_APP = True


class TestEmbyPasswordAuth:
    def test_success_returns_token(self, client, auth_headers, monkeypatch):
        monkeypatch.setattr(
            "media_preview_generator.web.routes.api_server_auth.authenticate_emby_with_password",
            lambda **kw: EmbyAuthResult(
                ok=True,
                access_token="emby-tok",
                user_id="user-1",
                server_id="srv-emby",
                server_name="Office Emby",
                message="OK",
            ),
        )
        response = client.post(
            "/api/servers/auth/emby/password",
            headers=auth_headers,
            json={"url": "http://emby:8096", "username": "admin", "password": "pw"},
        )
        assert response.status_code == 200
        body = response.get_json()
        assert body["ok"] is True
        assert body["access_token"] == "emby-tok"
        assert body["user_id"] == "user-1"
        assert body["server_id"] == "srv-emby"


class TestJellyfinPasswordAuth:
    def test_success(self, client, auth_headers, monkeypatch):
        monkeypatch.setattr(
            "media_preview_generator.web.routes.api_server_auth.authenticate_jellyfin_with_password",
            lambda **kw: JellyfinAuthResult(
                ok=True,
                access_token="jf-tok",
                user_id="jf-u",
                server_id="jf-srv",
                server_name="Family Jellyfin",
                message="OK",
            ),
        )
        response = client.post(
            "/api/servers/auth/jellyfin/password",
            headers=auth_headers,
            json={"url": "http://jellyfin:8096", "username": "admin", "password": "pw"},
        )
        body = response.get_json()
        assert body["ok"] is True
        assert body["access_token"] == "jf-tok"


@pytest.mark.parametrize(
    ("vendor", "helper", "result_class"),
    [
        ("emby", "authenticate_emby_with_password", EmbyAuthResult),
        ("jellyfin", "authenticate_jellyfin_with_password", JellyfinAuthResult),
    ],
)
class TestPasswordAuthFailures:
    def test_invalid_creds_surfaces_message(self, client, auth_headers, monkeypatch, vendor, helper, result_class):
        monkeypatch.setattr(
            f"media_preview_generator.web.routes.api_server_auth.{helper}",
            lambda **kw: result_class(ok=False, message="rejected the username/password (401)"),
        )

        response = client.post(
            f"/api/servers/auth/{vendor}/password",
            headers=auth_headers,
            json={"url": "http://x:8096", "username": "admin", "password": "wrong"},
        )

        assert response.status_code == 200
        body = response.get_json()
        assert body["ok"] is False
        assert body["message"] == body["error"] == "rejected the username/password (401)"

    @pytest.mark.parametrize("missing", ["url", "username"])
    def test_missing_field_400(self, client, auth_headers, vendor, helper, result_class, missing):
        body = {"url": "http://x", "username": "x", "password": "y"}
        del body[missing]

        response = client.post(f"/api/servers/auth/{vendor}/password", headers=auth_headers, json=body)

        assert response.status_code == 400
        said = f"{missing} is required"
        assert response.get_json() == {"ok": False, "message": said, "error": said}


class TestJellyfinQuickConnect:
    def test_initiate_returns_code_and_secret(self, client, auth_headers, monkeypatch):
        monkeypatch.setattr(
            "media_preview_generator.web.routes.api_server_auth.initiate_quick_connect",
            lambda **kw: (QuickConnectInitiation(code="ABC123", secret="abc-secret"), "Initiated"),
        )
        response = client.post(
            "/api/servers/auth/jellyfin/quick-connect/initiate",
            headers=auth_headers,
            json={"url": "http://jellyfin:8096"},
        )
        body = response.get_json()
        assert body["ok"] is True
        assert body["code"] == "ABC123"
        assert body["secret"] == "abc-secret"

    def test_initiate_failure_surfaces_message(self, client, auth_headers, monkeypatch):
        monkeypatch.setattr(
            "media_preview_generator.web.routes.api_server_auth.initiate_quick_connect",
            lambda **kw: (None, "Quick Connect not enabled by admin"),
        )
        response = client.post(
            "/api/servers/auth/jellyfin/quick-connect/initiate",
            headers=auth_headers,
            json={"url": "http://jellyfin:8096"},
        )
        body = response.get_json()
        assert body["ok"] is False
        assert "Quick Connect" in body["message"]
        assert body["error"] == body["message"]

    def test_poll_pending(self, client, auth_headers, monkeypatch):
        monkeypatch.setattr(
            "media_preview_generator.web.routes.api_server_auth.poll_quick_connect",
            lambda **kw: (False, "Pending"),
        )
        response = client.post(
            "/api/servers/auth/jellyfin/quick-connect/poll",
            headers=auth_headers,
            json={"url": "http://jellyfin:8096", "secret": "abc-secret"},
        )
        body = response.get_json()
        assert body["ok"] is True
        assert body["authenticated"] is False

    def test_poll_approved(self, client, auth_headers, monkeypatch):
        monkeypatch.setattr(
            "media_preview_generator.web.routes.api_server_auth.poll_quick_connect",
            lambda **kw: (True, "Approved"),
        )
        response = client.post(
            "/api/servers/auth/jellyfin/quick-connect/poll",
            headers=auth_headers,
            json={"url": "http://jellyfin:8096", "secret": "abc-secret"},
        )
        body = response.get_json()
        assert body["authenticated"] is True

    def test_exchange_success(self, client, auth_headers, monkeypatch):
        monkeypatch.setattr(
            "media_preview_generator.web.routes.api_server_auth.exchange_quick_connect",
            lambda **kw: JellyfinAuthResult(
                ok=True,
                access_token="qc-tok",
                user_id="u1",
                server_id="srv",
                server_name="JF",
                message="Authenticated via Quick Connect",
            ),
        )
        response = client.post(
            "/api/servers/auth/jellyfin/quick-connect/exchange",
            headers=auth_headers,
            json={"url": "http://jellyfin:8096", "secret": "abc-secret"},
        )
        body = response.get_json()
        assert body["ok"] is True
        assert body["access_token"] == "qc-tok"

    def test_exchange_missing_secret(self, client, auth_headers):
        response = client.post(
            "/api/servers/auth/jellyfin/quick-connect/exchange",
            headers=auth_headers,
            json={"url": "http://jellyfin:8096"},
        )
        assert response.status_code == 400


_SIGN_IN_ENDPOINTS = [
    (
        "/api/servers/auth/emby/password",
        "authenticate_emby_with_password",
        {"username": "admin", "password": "pw"},
        EmbyAuthResult(ok=False, message="no"),
    ),
    (
        "/api/servers/auth/jellyfin/password",
        "authenticate_jellyfin_with_password",
        {"username": "admin", "password": "pw"},
        JellyfinAuthResult(ok=False, message="no"),
    ),
    (
        "/api/servers/auth/jellyfin/quick-connect/initiate",
        "initiate_quick_connect",
        {},
        (None, "no"),
    ),
    ("/api/servers/auth/jellyfin/quick-connect/poll", "poll_quick_connect", {"secret": "s"}, (False, "Pending")),
    (
        "/api/servers/auth/jellyfin/quick-connect/exchange",
        "exchange_quick_connect",
        {"secret": "s"},
        JellyfinAuthResult(ok=False, message="no"),
    ),
]


_SIGNED_IN = JellyfinAuthResult(ok=True, access_token="new-token", user_id="u")
_SUCCESS_RESULTS = {
    "authenticate_emby_with_password": EmbyAuthResult(ok=True, access_token="new-token", user_id="u"),
    "authenticate_jellyfin_with_password": _SIGNED_IN,
    "initiate_quick_connect": (QuickConnectInitiation(code="ABC123", secret="s"), "Initiated"),
    "poll_quick_connect": (True, "Approved"),
    "exchange_quick_connect": _SIGNED_IN,
}


@pytest.mark.parametrize(("endpoint", "helper", "fields"), [row[:3] for row in _SIGN_IN_ENDPOINTS])
def test_a_successful_sign_in_saves_nothing(client, auth_headers, monkeypatch, endpoint, helper, fields):
    saved = [{"id": "srv-1", "type": "emby", "name": "Saved", "url": "http://saved:8096"}]
    get_settings_manager().set("media_servers", copy.deepcopy(saved))
    monkeypatch.setattr(
        f"media_preview_generator.web.routes.api_server_auth.{helper}", lambda **kw: _SUCCESS_RESULTS[helper]
    )

    response = client.post(endpoint, headers=auth_headers, json={"url": "http://new:8096", **fields})

    assert response.status_code == 200
    assert response.get_json()["ok"] is True
    assert get_settings_manager().get("media_servers") == saved


class TestSignInFollowsVerifySsl:
    """Every sign-in endpoint hands the typed fields and the Verify SSL switch to the sign-in call (#471)."""

    @pytest.mark.parametrize(("endpoint", "helper", "fields", "result"), _SIGN_IN_ENDPOINTS)
    @pytest.mark.parametrize(("sent", "expected"), [(False, False), (True, True), (None, True)])
    def test_sign_in_passes_the_typed_fields_and_the_switch(
        self, client, auth_headers, monkeypatch, endpoint, helper, fields, result, sent, expected
    ):
        seen: list[dict] = []

        def fake(**kw):
            seen.append(kw)
            return result

        monkeypatch.setattr(f"media_preview_generator.web.routes.api_server_auth.{helper}", fake)
        body = {"url": "https://jf.lan:8920", **fields}
        if sent is not None:
            body["verify_ssl"] = sent

        response = client.post(endpoint, headers=auth_headers, json=body)

        assert response.status_code < 500
        assert seen == [{"base_url": "https://jf.lan:8920", **fields, "verify_ssl": expected}]
        assert seen[0]["verify_ssl"] is expected


@pytest.mark.parametrize(("endpoint", "helper", "fields"), [row[:3] for row in _SIGN_IN_ENDPOINTS])
@pytest.mark.parametrize("sent", ["false", None, 0], ids=["text", "null", "number"])
def test_a_verify_ssl_that_is_not_a_boolean_is_refused(
    client, auth_headers, monkeypatch, endpoint, helper, fields, sent
):
    called: list[dict] = []
    monkeypatch.setattr(f"media_preview_generator.web.routes.api_server_auth.{helper}", lambda **kw: called.append(kw))

    response = client.post(
        endpoint, headers=auth_headers, json={"url": "https://jf.lan:8920", **fields, "verify_ssl": sent}
    )

    assert response.status_code == 400
    reason = "verify_ssl must be true or false"
    assert response.get_json() == {"ok": False, "message": reason, "error": reason}
    assert called == []


@pytest.mark.parametrize(
    ("route", "body"),
    [
        ("emby/password", {"username": "admin"}),
        ("jellyfin/password", {"username": "admin"}),
        ("jellyfin/quick-connect/initiate", {}),
        ("jellyfin/quick-connect/poll", {"secret": "s"}),
        ("jellyfin/quick-connect/exchange", {"secret": "s"}),
    ],
)
@pytest.mark.parametrize("url", ["http://nas..lan:8096", "http://[::1"])
def test_an_address_that_cannot_be_parsed_is_a_json_answer_on_every_sign_in_route(
    client, auth_headers, route, body, url
):
    response = client.post(f"/api/servers/auth/{route}", headers=auth_headers, json={"url": url, **body})

    assert response.is_json
    answer = response.get_json()
    # Which of them says no first depends on the Python version.
    assert any(reason in answer["message"] for reason in ("Failed to parse", "InvalidURL", "Invalid IPv6 URL"))
    assert not answer.get("access_token")
    assert not answer.get("authenticated")
