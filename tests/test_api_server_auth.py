"""Tests for the vendor auth-flow API endpoints used by the Add Server wizard."""

from __future__ import annotations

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

    def test_invalid_creds_surfaces_message(self, client, auth_headers, monkeypatch):
        monkeypatch.setattr(
            "media_preview_generator.web.routes.api_server_auth.authenticate_emby_with_password",
            lambda **kw: EmbyAuthResult(ok=False, message="Emby rejected the username/password (401)"),
        )
        response = client.post(
            "/api/servers/auth/emby/password",
            headers=auth_headers,
            json={"url": "http://emby:8096", "username": "admin", "password": "wrong"},
        )
        # Status too, not just the body: a 500 with an ``ok=False`` body must fail.
        assert response.status_code == 200, (
            f"failed-creds path must return 200 with ok=False body (not 500); got {response.status_code}"
        )
        body = response.get_json()
        assert body["ok"] is False
        assert "401" in body["message"]

    def test_missing_url_400(self, client, auth_headers):
        response = client.post(
            "/api/servers/auth/emby/password",
            headers=auth_headers,
            json={"username": "x", "password": "y"},
        )
        assert response.status_code == 400

    def test_missing_username_400(self, client, auth_headers):
        response = client.post(
            "/api/servers/auth/emby/password",
            headers=auth_headers,
            json={"url": "http://x", "password": "y"},
        )
        assert response.status_code == 400

    def test_unexpected_error_returns_500(self, client, auth_headers, monkeypatch):
        def boom(**kw):
            raise RuntimeError("kaboom")

        monkeypatch.setattr(
            "media_preview_generator.web.routes.api_server_auth.authenticate_emby_with_password",
            boom,
        )
        response = client.post(
            "/api/servers/auth/emby/password",
            headers=auth_headers,
            json={"url": "http://x", "username": "a", "password": "b"},
        )
        assert response.status_code == 500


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

    def test_endpoints_dont_persist_anything(self, client, auth_headers, monkeypatch):
        # No matter which auth endpoint runs, settings.media_servers stays empty.
        monkeypatch.setattr(
            "media_preview_generator.web.routes.api_server_auth.authenticate_emby_with_password",
            lambda **kw: EmbyAuthResult(ok=True, access_token="t", user_id="u"),
        )
        client.post(
            "/api/servers/auth/emby/password",
            headers=auth_headers,
            json={"url": "http://emby", "username": "x", "password": "y"},
        )
        # Auth is stateless; media_servers stays empty.
        assert get_settings_manager().get("media_servers") in (None, [])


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


class TestSignInFollowsVerifySsl:
    """Every sign-in endpoint hands the window's Verify SSL certificate switch to the sign-in call (#471)."""

    @pytest.mark.parametrize(("endpoint", "helper", "fields", "result"), _SIGN_IN_ENDPOINTS)
    @pytest.mark.parametrize(("sent", "expected"), [(False, False), (True, True), (None, True)])
    def test_sign_in_passes_verify_ssl_when_the_switch_is_set_or_missing(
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
        assert len(seen) == 1
        assert seen[0]["verify_ssl"] is expected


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
    assert any(reason in answer["message"] for reason in ("Failed to parse", "InvalidURL"))
    assert not answer.get("access_token")
    assert not answer.get("authenticated")
