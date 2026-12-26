"""Tests for @setup_or_auth_required decorator in web.auth."""

import json

import pytest

from media_preview_generator.web.settings_manager import get_settings_manager
from tests.journeys.conftest import JOURNEY_TOKEN, build_journey_app


@pytest.fixture(autouse=True)
def _no_token_from_the_environment(monkeypatch):
    """The set-token tests read the saved token back, and ``WEB_AUTH_TOKEN`` would win over it."""
    monkeypatch.delenv("WEB_AUTH_TOKEN", raising=False)


@pytest.fixture
def flask_app(flask_app):
    flask_app.config["WTF_CSRF_ENABLED"] = False  # CSRF has its own tests: tests/web/test_csrf.py
    return flask_app


class TestSetupNotComplete:
    """Tests for unauthenticated access when setup is not complete."""

    def test_unauthenticated_get_settings(self, client):
        """Test unauthenticated GET /api/settings when setup incomplete."""
        settings = get_settings_manager()
        assert not settings.is_setup_complete()

        response = client.get("/api/settings")
        assert response.status_code == 200

    def test_unauthenticated_post_setup_set_token(self, client):
        """Test unauthenticated POST /api/setup/set-token when setup incomplete."""
        settings = get_settings_manager()
        assert not settings.is_setup_complete()

        data = {"token": "test-tok-12345678", "confirm_token": "test-tok-12345678"}
        response = client.post(
            "/api/setup/set-token",
            data=json.dumps(data),
            content_type="application/json",
        )
        # A 200 with success=False (token silently not set) must fail too.
        assert response.status_code == 200
        body = response.get_json() or {}
        assert body.get("success") is True, f"set-token must report success=True on success, got {body!r}"
        # Verify the token actually changed.
        from media_preview_generator.web.auth import get_auth_token

        assert get_auth_token() == "test-tok-12345678", (
            "set-token returned 200 with success=True but the token wasn't actually changed"
        )

    def test_a_token_typed_with_spaces_works_for_scripts(self, client):
        """The token is saved without them: a header is trimmed on arrival, so a padded one could never match."""
        body = {"token": " padded-token-1 ", "confirm_token": " padded-token-1 "}

        assert client.post("/api/setup/set-token", json=body).status_code == 200

        get_settings_manager().set("setup_complete", True)
        assert client.get("/api/settings", headers={"X-Auth-Token": "padded-token-1"}).status_code == 200

    @pytest.mark.parametrize("token", [12345678, "        ", None])
    def test_set_token_refuses_what_is_not_a_token(self, client, token):
        response = client.post("/api/setup/set-token", json={"token": token, "confirm_token": token})

        assert response.status_code == 400
        assert response.get_json()["success"] is False

    def test_unauthenticated_get_plex_servers(self, client):
        """During setup the auth decorator lets the request through, and the answer says there is no Plex token.

        400, not 401: the pages take a 401 as an ended session and go to the sign-in page.
        """
        settings = get_settings_manager()
        assert not settings.is_setup_complete()

        response = client.get("/api/plex/servers")

        assert response.status_code == 400
        assert response.get_json()["error"] == "No Plex token. Sign in to Plex first."

    def test_unauthenticated_get_system_status(self, client):
        """Test unauthenticated GET /api/system/status when setup incomplete."""
        settings = get_settings_manager()
        assert not settings.is_setup_complete()

        response = client.get("/api/system/status")
        assert response.status_code == 200

    def test_unauthenticated_get_setup_state(self, client):
        """Test unauthenticated GET /api/setup/state when setup incomplete."""
        settings = get_settings_manager()
        assert not settings.is_setup_complete()

        response = client.get("/api/setup/state")
        assert response.status_code == 200

    def test_unauthenticated_post_setup_state(self, client):
        """Test unauthenticated POST /api/setup/state when setup incomplete."""
        settings = get_settings_manager()
        assert not settings.is_setup_complete()

        data = {"step": 2, "data": {"foo": "bar"}}
        response = client.post(
            "/api/setup/state",
            data=json.dumps(data),
            content_type="application/json",
        )
        assert response.status_code == 200

    def test_unauthenticated_get_token_info(self, client):
        """Test unauthenticated GET /api/setup/token-info when setup incomplete."""
        settings = get_settings_manager()
        assert not settings.is_setup_complete()

        response = client.get("/api/setup/token-info")
        assert response.status_code == 200


class TestSetupComplete:
    """Tests for auth enforcement when setup is complete."""

    def test_unauthenticated_get_settings_requires_auth(self, client):
        """Test unauthenticated GET /api/settings returns 401 after setup."""
        settings = get_settings_manager()
        settings.set("setup_complete", True)

        response = client.get("/api/settings")
        assert response.status_code == 401
        assert response.get_json()["error"] == "Authentication required"

    def test_unauthenticated_post_settings_requires_auth(self, client):
        """Test unauthenticated POST /api/settings returns 401 after setup."""
        settings = get_settings_manager()
        settings.set("setup_complete", True)

        response = client.post(
            "/api/settings",
            data=json.dumps({"plex_url": "http://test:32400"}),
            content_type="application/json",
        )
        assert response.status_code == 401
        assert response.get_json()["error"] == "Authentication required"

    def test_unauthenticated_post_set_token_requires_auth(self, client):
        """Test unauthenticated POST /api/setup/set-token returns 401 after setup."""
        settings = get_settings_manager()
        settings.set("setup_complete", True)

        response = client.post(
            "/api/setup/set-token",
            data=json.dumps({"token": "test12345", "confirm_token": "test12345"}),
            content_type="application/json",
        )
        assert response.status_code == 401

    def test_unauthenticated_get_token_info_requires_auth(self, client):
        """Test unauthenticated GET /api/setup/token-info returns 401 after setup."""
        settings = get_settings_manager()
        settings.set("setup_complete", True)

        response = client.get("/api/setup/token-info")
        assert response.status_code == 401

    def test_valid_bearer_token_get_settings(self, client, auth_headers):
        """Test valid Bearer token allows GET /api/settings after setup."""
        settings = get_settings_manager()
        settings.set("setup_complete", True)

        headers = {"Authorization": f"Bearer {auth_headers['X-Auth-Token']}"}
        response = client.get("/api/settings", headers=headers)
        assert response.status_code == 200

    def test_valid_x_auth_token_get_settings(self, client, auth_headers):
        """Test valid X-Auth-Token allows GET /api/settings after setup."""
        settings = get_settings_manager()
        settings.set("setup_complete", True)

        response = client.get("/api/settings", headers=auth_headers)
        assert response.status_code == 200

    def test_invalid_token_get_settings(self, client):
        """Test invalid X-Auth-Token returns 401 after setup."""
        settings = get_settings_manager()
        settings.set("setup_complete", True)

        headers = {"X-Auth-Token": "invalid-token-xyz"}
        response = client.get("/api/settings", headers=headers)
        assert response.status_code == 401

    def test_invalid_bearer_token_get_settings(self, client):
        """Test invalid Bearer token returns 401 after setup."""
        settings = get_settings_manager()
        settings.set("setup_complete", True)

        headers = {"Authorization": "Bearer invalid-token-xyz"}
        response = client.get("/api/settings", headers=headers)
        assert response.status_code == 401

    def test_authenticated_post_setup_complete(self, client, auth_headers):
        """Test authenticated POST /api/setup/complete succeeds after setup."""
        settings = get_settings_manager()
        settings.set("setup_complete", True)

        response = client.post("/api/setup/complete", headers=auth_headers)
        assert response.status_code == 200

    def test_authenticated_get_system_status(self, client, auth_headers):
        """Test authenticated GET /api/system/status succeeds after setup."""
        settings = get_settings_manager()
        settings.set("setup_complete", True)

        response = client.get("/api/system/status", headers=auth_headers)
        assert response.status_code == 200


class TestEdgeCases:
    """Tests for edge cases and state transitions."""

    def test_setup_completes_mid_session(self, client, auth_headers):
        """Test that completing setup mid-session enforces auth on next request."""
        settings = get_settings_manager()
        assert not settings.is_setup_complete()

        # First request: setup incomplete — no auth required
        response = client.get("/api/settings")
        assert response.status_code == 200

        # Mark setup as complete
        settings.set("setup_complete", True)

        # Second request: setup complete — auth required
        response = client.get("/api/settings")
        assert response.status_code == 401

        # Third request: with valid auth — succeeds
        response = client.get("/api/settings", headers=auth_headers)
        assert response.status_code == 200

    def test_empty_bearer_prefix(self, client):
        """Test 'Bearer ' without token body is rejected after setup."""
        settings = get_settings_manager()
        settings.set("setup_complete", True)

        headers = {"Authorization": "Bearer "}
        response = client.get("/api/settings", headers=headers)
        assert response.status_code == 401

    def test_malformed_authorization_header(self, client):
        """Test non-Bearer Authorization header is rejected after setup."""
        settings = get_settings_manager()
        settings.set("setup_complete", True)

        headers = {"Authorization": "NotBearer some-token"}
        response = client.get("/api/settings", headers=headers)
        assert response.status_code == 401

    def test_empty_x_auth_token(self, client):
        """Test empty X-Auth-Token string is rejected after setup."""
        settings = get_settings_manager()
        settings.set("setup_complete", True)

        headers = {"X-Auth-Token": ""}
        response = client.get("/api/settings", headers=headers)
        assert response.status_code == 401


def _emby_server(**extra):
    return {
        "id": "emby-1",
        "type": "emby",
        "name": "Emby",
        "enabled": True,
        "url": "http://emby.invalid:8096",
        "auth": {"method": "api_key", "api_key": "key"},
        "libraries": [],
        **extra,
    }


def _flat_plex():
    return {"plex_url": "http://plex.invalid:32400", "plex_token": "plex-token"}


class TestASetUpAppNeverOpensAgain:
    """An install set up by environment variables or hand has no ``setup_complete`` flag: it must stay closed."""

    @pytest.fixture
    def make_app(self, tmp_path, monkeypatch):
        def make(settings, **kwargs):
            app = build_journey_app(tmp_path, monkeypatch, settings, **kwargs)
            app.config["WTF_CSRF_ENABLED"] = False
            return app

        return make

    def _assert_closed(self, app):
        anonymous = app.test_client()
        assert anonymous.get("/api/settings").status_code == 401
        assert anonymous.get("/api/servers").status_code == 401
        new_token = {"token": "stolen-token-1", "confirm_token": "stolen-token-1"}
        assert anonymous.post("/api/setup/set-token", json=new_token).status_code == 401

    @pytest.mark.parametrize(
        "settings",
        [{"media_servers": [_emby_server()]}, _flat_plex()],
        ids=["emby-only", "flat-plex-keys"],
    )
    def test_switching_off_or_deleting_the_only_server_keeps_sign_in_on(self, make_app, settings):
        app = make_app(settings)
        signed_in = {"X-Auth-Token": JOURNEY_TOKEN}
        server_id = app.test_client().get("/api/servers", headers=signed_in).get_json()["servers"][0]["id"]

        switched_off = app.test_client().put(f"/api/servers/{server_id}", json={"enabled": False}, headers=signed_in)
        assert switched_off.status_code == 200
        self._assert_closed(app)

        assert app.test_client().delete(f"/api/servers/{server_id}", headers=signed_in).status_code == 200
        self._assert_closed(app)

    @pytest.mark.parametrize(
        "settings",
        [{"media_servers": [_emby_server(enabled=False)]}, {"media_servers": [], **_flat_plex()}],
        ids=["only-server-off", "flat-plex-keys-empty-server-list"],
    )
    def test_an_install_that_starts_without_a_working_server_is_closed(self, make_app, settings):
        self._assert_closed(make_app(settings))

    def test_saving_wizard_progress_on_a_set_up_app_keeps_sign_in_on(self, make_app):
        app = make_app({"media_servers": [_emby_server()]})

        saved = app.test_client().post(
            "/api/setup/state", json={"step": 2, "data": {}}, headers={"X-Auth-Token": JOURNEY_TOKEN}
        )

        assert saved.status_code == 200
        self._assert_closed(app)

    def test_a_wizard_left_open_over_flat_plex_keys_is_closed(self, make_app):
        app = make_app(_flat_plex(), setup_state={"step": 2, "data": {}})

        self._assert_closed(app)

    def test_a_first_setup_left_after_signing_in_to_plex_is_still_open(self, make_app):
        app = make_app(
            {"plex_token": "plex-token", "media_servers": [{**_emby_server(), "type": "plex", "auth": {}}]},
            setup_state={"step": 2, "data": {}},
        )

        assert app.test_client().get("/api/settings").status_code == 200

    def test_a_fresh_install_still_reaches_the_setup_wizard_without_signing_in(self, make_app):
        app = make_app({})
        anonymous = app.test_client()

        assert anonymous.get("/api/settings").status_code == 200
        assert anonymous.post("/api/setup/state", json={"step": 2, "data": {}}).status_code == 200
        assert get_settings_manager().get("setup_complete") is None


def test_the_wizard_compares_the_tokens_without_the_spaces_around_them(client):
    response = client.post("/api/setup/set-token", json={"token": "abcdefgh1234 ", "confirm_token": "abcdefgh1234"})

    assert response.status_code == 200, response.get_json()
