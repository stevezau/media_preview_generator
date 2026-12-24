"""Tests for @setup_or_auth_required decorator in web.auth."""

import json

import pytest

from media_preview_generator.web.settings_manager import get_settings_manager


@pytest.fixture
def mock_auth_config(tmp_path, monkeypatch):
    """Mock auth module to use temp directory."""
    monkeypatch.delenv("WEB_AUTH_TOKEN", raising=False)
    auth_file = str(tmp_path / "auth.json")
    monkeypatch.setattr("media_preview_generator.web.auth.AUTH_FILE", auth_file)
    monkeypatch.setattr("media_preview_generator.web.auth.get_config_dir", lambda: str(tmp_path))
    from media_preview_generator.web.settings_manager import reset_settings_manager

    reset_settings_manager()
    from media_preview_generator.web.routes import clear_gpu_cache

    clear_gpu_cache()
    return str(tmp_path)


@pytest.fixture
def flask_app(tmp_path, mock_auth_config):
    """Create Flask test app with temp directory."""
    from media_preview_generator.web.app import create_app

    app = create_app(config_dir=str(tmp_path))
    app.config["TESTING"] = True
    app.config["WTF_CSRF_ENABLED"] = False  # CSRF has its own tests: tests/test_csrf.py
    return app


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
        """Test unauthenticated GET /api/plex/servers when setup incomplete.

        The auth decorator should not block the request (no 401 from
        authentication).  A downstream 401 for missing Plex token is
        acceptable.
        """
        settings = get_settings_manager()
        assert not settings.is_setup_complete()

        response = client.get("/api/plex/servers")
        # In the no-plex-token-configured fixture state, the endpoint returns
        # 401 from its OWN body check (api_plex.py: "No Plex token. Sign in to Plex first.")
        # — not from @setup_or_auth_required. Wrapping in `if status_code == 401`
        # let the test pass even if the auth decorator fired its own 401, which
        # is the exact bug class this test is supposed to guard. Pin to 401
        # AND assert the error string proves it came from the body check.
        assert response.status_code == 401
        data = response.get_json()
        assert data.get("error") != "Authentication required", (
            "401 here MUST be the body-level 'No Plex token' error, not the auth decorator"
        )
        assert "token" in (data.get("error") or "").lower()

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
