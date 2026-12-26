"""Signing in and out, the auth and token endpoints, and the health check."""

# ruff: noqa: F811 - imported fixtures

import os

import pytest

from tests.helpers.routes_app import _api_headers, app, client  # noqa: F401 - fixtures
from tests.helpers.sign_in import sign_in

SHARED_FLASK_APP = True


MODULE_APP_ENV = {"CONFIG_DIR": "{config_dir}", "WEB_AUTH_TOKEN": "test-token-12345678", "WEB_PORT": "8099"}


MODULE_APP_SETTINGS = {"setup_complete": True}


MODULE_APP_AUTH_TOKEN = "test-token-12345678"


# The api blueprint is exempt from CSRF; tests of the forms turn it on themselves.
MODULE_APP_CONFIG = {"WTF_CSRF_ENABLED": False}


# ---------------------------------------------------------------------------
# Login / Logout
# ---------------------------------------------------------------------------


class TestLoginLogout:
    """Test login and logout flows."""

    def test_login_post_valid_token(self, client):
        resp = client.post("/login", data={"token": "test-token-12345678"}, follow_redirects=False)
        # Should redirect to dashboard
        assert resp.status_code == 302
        assert "/login" not in resp.headers.get("Location", "")
        # Session must be marked authenticated — bug class: redirect happens
        # but session never updates and the next request bounces back to /login.
        with client.session_transaction() as sess:
            assert sess.get("authenticated")

    def test_login_post_invalid_token(self, client):
        resp = client.post("/login", data={"token": "wrong"})
        assert resp.status_code == 200
        # Pin a stable Bootstrap alert marker — substring "didn"/"invalid"
        # lets unrelated content pass. The error alert div is what the
        # template only renders when ``error`` is set in the context.
        body = resp.data
        assert b'class="alert alert-danger' in body, "invalid-token POST must render the danger alert"
        assert b'role="alert"' in body

    def test_already_authenticated_redirects_from_login(self, authed_client):
        resp = authed_client.get("/login", follow_redirects=False)
        assert resp.status_code == 302
        # Should redirect to dashboard (/), not loop back to /login.
        assert "/login" not in resp.headers.get("Location", "")

    def test_logout_clears_session(self, authed_client):
        resp = authed_client.post("/logout", follow_redirects=False)
        assert resp.status_code == 302
        assert resp.headers["Location"].endswith("/login")
        # Subsequent request should require login
        resp2 = authed_client.get("/", follow_redirects=False)
        assert resp2.status_code == 302
        assert "/login" in resp2.headers.get("Location", "")

    def test_logout_get_only_asks_and_keeps_the_session(self, authed_client):
        # Any page can make the browser GET /logout (an <img>), so a GET must not sign out.
        resp = authed_client.get("/logout")

        assert resp.status_code == 200
        assert b'id="logoutConfirm"' in resp.data
        assert authed_client.get("/", follow_redirects=False).status_code == 200

    def test_logout_get_when_signed_out_goes_to_login(self, client):
        resp = client.get("/logout", follow_redirects=False)

        assert resp.status_code == 302
        assert resp.headers["Location"].endswith("/login")

    def test_login_rate_limit_exceeded(self, client):
        """The first 5 POSTs to /login are answered; the 6th is the first to get 429."""
        for i in range(5):
            r = client.post("/login", data={"token": "wrong"})
            assert r.status_code == 200, f"attempt {i + 1} should still be allowed, got {r.status_code}"
        resp = client.post("/login", data={"token": "wrong"})
        assert resp.status_code == 429, "6th attempt must be rate-limited"

    def test_api_login_rate_limit_exceeded(self, client):
        """After 10 POSTs to /api/auth/login, 11th returns 429.

        Assert the matrix: each of the first 10 POSTs returns 401
        (legitimate invalid-token), only the 11th returns 429.
        """
        for i in range(10):
            r = client.post("/api/auth/login", json={"token": "wrong"})
            assert r.status_code == 401, f"attempt {i + 1} should be 401 (invalid token), got {r.status_code}"
        resp = client.post("/api/auth/login", json={"token": "wrong"})
        assert resp.status_code == 429, "11th attempt must be rate-limited"


# ---------------------------------------------------------------------------
# Auth API
# ---------------------------------------------------------------------------


class TestAuthAPI:
    """Test /api/auth/* endpoints."""

    def test_auth_status_unauthenticated(self, client):
        resp = client.get("/api/auth/status")
        data = resp.get_json()
        assert data["authenticated"] is False

    def test_auth_status_authenticated(self, authed_client):
        resp = authed_client.get("/api/auth/status")
        data = resp.get_json()
        assert data["authenticated"] is True

    def test_api_login_valid(self, client):
        resp = client.post("/api/auth/login", json={"token": "test-token-12345678"})
        assert resp.status_code == 200
        assert resp.get_json()["success"] is True

    def test_api_login_invalid(self, client):
        resp = client.post("/api/auth/login", json={"token": "bad"})
        assert resp.status_code == 401
        assert resp.get_json()["success"] is False

    def test_api_logout(self, authed_client):
        resp = authed_client.post("/api/auth/logout")
        assert resp.status_code == 200
        assert resp.get_json()["success"] is True
        # The session must really be cleared, not just answered with success.
        status = authed_client.get("/api/auth/status")
        assert status.get_json()["authenticated"] is False, (
            "logout must invalidate the session — subsequent /api/auth/status still reports authenticated=True"
        )


# ---------------------------------------------------------------------------
# Health Check
# ---------------------------------------------------------------------------


class TestHealthCheck:
    """Test /api/health endpoint."""

    def test_health_no_auth_required(self, client):
        resp = client.get("/api/health")
        assert resp.status_code == 200
        assert resp.get_json()["status"] == "healthy"


# ---------------------------------------------------------------------------
# Token Endpoints
# ---------------------------------------------------------------------------


class TestGeneratedToken:
    """Setup insists on a new token only while the app's own generated one is in use."""

    @pytest.fixture(autouse=True)
    def _token_in_auth_json(self, app, monkeypatch):
        monkeypatch.delenv("WEB_AUTH_TOKEN", raising=False)

    @staticmethod
    def _generated() -> bool:
        from media_preview_generator.web.auth import get_token_info

        return get_token_info()["generated"]

    def test_the_first_token_is_generated_until_the_user_chooses_one(self):
        from media_preview_generator.web import auth

        os.unlink(auth.AUTH_FILE)
        auth.get_auth_token()
        assert self._generated() is True

        assert auth.set_auth_token("a-token-i-chose") == {"success": True}
        assert self._generated() is False

        auth.regenerate_token()
        assert self._generated() is False

    @pytest.mark.parametrize("setup_complete", [True, False])
    def test_an_auth_file_without_the_flag_goes_by_whether_setup_was_finished(self, setup_complete):
        from media_preview_generator.web import auth
        from media_preview_generator.web.settings_manager import get_settings_manager

        auth.save_auth_config({"token": "written-by-an-older-version"})
        get_settings_manager().set("setup_complete", setup_complete)

        assert self._generated() is (not setup_complete)

    def test_an_environment_token_is_never_generated(self, monkeypatch):
        monkeypatch.setenv("WEB_AUTH_TOKEN", "from-the-environment-1234")

        assert self._generated() is False


class TestTokenChangeSignsBrowsersOut:
    """A session stands for the token it signed in with, so a new token ends it, in every browser."""

    NEW = "replacement-token-123"

    @pytest.fixture
    def browsers(self, app, monkeypatch):
        """Two signed-in browsers, with the token in auth.json so that the app can change it."""
        monkeypatch.delenv("WEB_AUTH_TOKEN", raising=False)
        mine, other = app.test_client(), app.test_client()
        sign_in(mine)
        sign_in(other)
        assert other.get("/api/jobs").status_code == 200
        return mine, other

    @pytest.mark.parametrize(
        ("path", "body", "stays_signed_in"),
        [
            ("/api/token/regenerate", None, False),
            ("/api/token/set", {"token": NEW, "confirm_token": NEW}, False),
            ("/api/setup/set-token", {"token": NEW, "confirm_token": NEW}, True),
        ],
    )
    def test_a_change_from_the_app_signs_the_other_browser_out(self, browsers, path, body, stays_signed_in):
        mine, other = browsers
        with mine.session_transaction() as sess:
            sess["csrf_token"] = "the-page-has-this"

        assert mine.post(path, json=body).status_code == 200

        assert other.get("/api/jobs").status_code == 401
        assert mine.get("/api/jobs").status_code == (200 if stays_signed_in else 401)
        if stays_signed_in:
            # The setup wizard's next request carries the CSRF token its page already has.
            with mine.session_transaction() as sess:
                assert sess["csrf_token"] == "the-page-has-this"

    @pytest.mark.parametrize("how", ["auth.json", "WEB_AUTH_TOKEN"])
    def test_a_change_from_outside_the_app_signs_every_browser_out(self, browsers, monkeypatch, how):
        from media_preview_generator.web import auth

        if how == "auth.json":
            auth.save_auth_config({"token": self.NEW})
        else:
            monkeypatch.setenv("WEB_AUTH_TOKEN", self.NEW)

        assert [browser.get("/api/jobs").status_code for browser in browsers] == [401, 401]

    def test_setting_the_token_in_setup_does_not_sign_a_stranger_in(self, app, monkeypatch):
        from media_preview_generator.web.settings_manager import get_settings_manager

        monkeypatch.delenv("WEB_AUTH_TOKEN", raising=False)
        get_settings_manager().set("setup_complete", False)
        stranger = app.test_client()

        answer = stranger.post("/api/setup/set-token", json={"token": self.NEW, "confirm_token": self.NEW})

        assert answer.status_code == 200
        with stranger.session_transaction() as sess:
            assert not sess.get("authenticated")
            assert "token_proof" not in sess

    def test_the_cookie_does_not_carry_the_token_or_a_plain_hash_of_it(self, browsers):
        import hashlib

        from media_preview_generator.web.auth import get_auth_token

        token = get_auth_token()
        with browsers[0].session_transaction() as sess:
            stored = " ".join(str(value) for value in sess.values())

        assert token not in stored
        assert hashlib.sha256(token.encode()).hexdigest() not in stored


class TestTokenEndpoints:
    """Test token regeneration and info endpoints."""

    def test_regenerate_token_requires_auth(self, client):
        resp = client.post("/api/token/regenerate")
        assert resp.status_code == 401

    def test_regenerate_token_invalidates_session(self, client, monkeypatch):
        """After token regeneration, session is cleared; request with old session gets 401."""
        # A token set by the environment can't be regenerated.
        monkeypatch.delenv("WEB_AUTH_TOKEN", raising=False)
        from media_preview_generator.web.auth import load_auth_config

        client.post("/api/auth/login", json={"token": load_auth_config()["token"]})
        assert client.get("/api/jobs").status_code == 200
        assert client.post("/api/token/regenerate").status_code == 200
        resp = client.get("/api/jobs")
        assert resp.status_code == 401

    def test_setup_token_info(self, client):
        resp = client.get("/api/setup/token-info", headers=_api_headers())
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["token"] == "****5678"
        # The fixture sets WEB_AUTH_TOKEN, so the token comes from the environment.
        assert data["source"] == "environment", data
        assert data["env_controlled"] is True
        # Token length must reflect the real token, not the masked one.
        assert data["token_length"] == len("test-token-12345678")

    def test_set_custom_token_requires_auth(self, client):
        # No auth header → 401 regardless of env-var state.
        resp = client.post("/api/token/set", json={"token": "newtoken123", "confirm_token": "newtoken123"})
        assert resp.status_code == 401

    def test_set_custom_token_persists_to_disk(self, client, monkeypatch):
        # The fixture pins WEB_AUTH_TOKEN in env, which would normally make the
        # endpoint 409. Bypass only the env-control gate so the new token lands
        # on disk; we don't assert that the new token grants access (the env
        # var still wins until container restart, which is the documented
        # behaviour).
        monkeypatch.setattr(
            "media_preview_generator.web.auth.is_token_env_controlled",
            lambda: False,
        )
        resp = client.post(
            "/api/token/set",
            headers=_api_headers(),
            json={"token": "supersecret-12345", "confirm_token": "supersecret-12345"},
        )
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["success"] is True
        assert body["token"] == "****2345"
        from media_preview_generator.web.auth import load_auth_config

        assert load_auth_config()["token"] == "supersecret-12345"

    @pytest.mark.parametrize("token", [123456789012, ["newtoken123"]], ids=["number", "list"])
    def test_set_custom_token_rejects_what_is_not_text(self, client, monkeypatch, token):
        monkeypatch.setattr("media_preview_generator.web.auth.is_token_env_controlled", lambda: False)

        resp = client.post("/api/token/set", headers=_api_headers(), json={"token": token, "confirm_token": token})

        assert resp.status_code == 400
        assert resp.get_json()["error"] == "Token must be text."

    def test_set_custom_token_answers_no_more_of_a_short_token_than_the_logs_show(self, client, monkeypatch):
        monkeypatch.setattr("media_preview_generator.web.auth.is_token_env_controlled", lambda: False)

        resp = client.post(
            "/api/token/set", headers=_api_headers(), json={"token": " nine-char ", "confirm_token": "nine-char"}
        )

        assert resp.status_code == 200, resp.get_json()
        assert resp.get_json()["token"] == "****"

    def test_set_custom_token_rejects_mismatch(self, client, monkeypatch):
        # Keep WEB_AUTH_TOKEN in env (auth still works) but lie about
        # env-control so the endpoint reaches its real validation paths.
        monkeypatch.setattr(
            "media_preview_generator.web.auth.is_token_env_controlled",
            lambda: False,
        )
        resp = client.post(
            "/api/token/set",
            headers=_api_headers(),
            json={"token": "abc12345", "confirm_token": "different-token"},
        )
        assert resp.status_code == 400
        assert "match" in resp.get_json()["error"].lower()

    def test_set_custom_token_rejects_too_short(self, client, monkeypatch):
        # Keep WEB_AUTH_TOKEN in env (auth still works) but lie about
        # env-control so the endpoint reaches its real validation paths.
        monkeypatch.setattr(
            "media_preview_generator.web.auth.is_token_env_controlled",
            lambda: False,
        )
        resp = client.post(
            "/api/token/set",
            headers=_api_headers(),
            json={"token": "short", "confirm_token": "short"},
        )
        assert resp.status_code == 400
        # The reason matters: the mismatch check answers 400 too.
        body = resp.get_json()
        assert "8 characters" in body["error"], body

    def test_setup_skip_marks_complete(self, client):
        """/api/setup/skip lets Emby/Jellyfin users bypass the
        Plex-first wizard and land on the dashboard."""
        from media_preview_generator.web.settings_manager import get_settings_manager

        sm = get_settings_manager()
        # Ensure setup isn't already complete (the fixture marks it complete
        # but we want to assert the endpoint *re-asserts* it).
        sm.set("setup_complete", False)
        resp = client.post("/api/setup/skip", headers=_api_headers())
        assert resp.status_code == 200
        assert resp.get_json()["success"] is True
        assert sm.is_setup_complete() is True

    def test_setup_skip_works_when_already_authenticated(self, authed_client):
        """A signed-in user picking Emby or Jellyfin in the wizard reaches /api/setup/skip instead of being
        redirected to /setup by check_setup.
        """
        from media_preview_generator.web.settings_manager import get_settings_manager

        sm = get_settings_manager()
        sm.set("setup_complete", False)
        # check_setup treats signed-in users differently, so sign in.
        resp = authed_client.post("/api/setup/skip")
        # Must be 200 (not 302 redirect to /setup).
        assert resp.status_code == 200, (
            f"expected 200, got {resp.status_code} (Location={resp.headers.get('Location')!r}) — "
            "before_request probably bounced the POST back to /setup"
        )
        assert resp.get_json()["success"] is True
        assert sm.is_setup_complete() is True

    def test_set_custom_token_rejects_when_env_controlled(self, client):
        # The fixture already has WEB_AUTH_TOKEN set, so any /api/token/set
        # call should 409 with the env-var message.
        resp = client.post(
            "/api/token/set",
            headers=_api_headers(),
            json={"token": "newtoken123", "confirm_token": "newtoken123"},
        )
        assert resp.status_code == 409
        assert "WEB_AUTH_TOKEN" in resp.get_json()["error"]

    @pytest.mark.parametrize(
        "method,path,payload",
        [
            ("POST", "/api/servers/auth/jellyfin/password", {"url": "http://x", "username": "u"}),
            ("POST", "/api/servers/auth/emby/password", {"url": "http://x", "username": "u"}),
            ("POST", "/api/servers/auth/jellyfin/quick-connect/initiate", {"url": "http://x"}),
            (
                "POST",
                "/api/servers/test-connection",
                {"type": "jellyfin", "url": "http://x", "auth": {"method": "api_key", "api_key": "k"}},
            ),
            ("GET", "/api/servers", None),
        ],
    )
    def test_wizard_server_endpoints_not_redirected_during_setup(self, authed_client, method, path, payload):
        """Add Server wizard endpoints must reach the route during setup
        instead of being 302'd back to /setup by the check_setup
        middleware.

        Without the exempt-endpoints entries the JS-side fetch follows
        the 302, gets the HTML setup page (HTTP 200), fails to JSON-parse
        and surfaces a misleading "Authentication failed (HTTP 200)" /
        "Connection failed" message instead of the actual backend reason.
        """
        from media_preview_generator.web.settings_manager import get_settings_manager

        sm = get_settings_manager()
        sm.set("setup_complete", False)
        kwargs = {"json": payload} if payload is not None else {}
        resp = authed_client.open(path, method=method, **kwargs)
        # A 4xx for missing fields or ok=False for an upstream failure is fine; a 302 to /setup is not.
        assert resp.status_code != 302, (
            f"{method} {path} got 302 to {resp.headers.get('Location')!r} — "
            "endpoint is missing from check_setup's exempt_endpoints list"
        )
        # And catch the other failure mode — a generic 500 means the
        # endpoint is exempt but crashing. Pin the legitimate set so a
        # regression that 500s every wizard endpoint fails loudly here.
        assert resp.status_code in {200, 400, 401, 502}, (
            f"{method} {path} returned unexpected {resp.status_code} — "
            "wizard endpoints must reach the route and return a real status code"
        )


# ---------------------------------------------------------------------------
# Bearer vs Session Auth
# ---------------------------------------------------------------------------


class TestAuthMethods:
    """Test that both Bearer token and session auth work for API.

    Each test asserts the endpoint returned a real JSON body (not just
    "auth didn't reject"). A regression where auth silently passes but
    the endpoint short-circuits with 200+empty would otherwise look
    identical to a healthy response here.
    """

    def test_bearer_auth(self, client):
        resp = client.get("/api/jobs", headers={"Authorization": "Bearer test-token-12345678"})
        assert resp.status_code == 200
        body = resp.get_json()
        assert isinstance(body, dict) and "jobs" in body, body

    def test_x_auth_token_header(self, client):
        resp = client.get("/api/jobs", headers={"X-Auth-Token": "test-token-12345678"})
        assert resp.status_code == 200
        body = resp.get_json()
        assert isinstance(body, dict) and "jobs" in body, body

    def test_session_auth(self, authed_client):
        resp = authed_client.get("/api/jobs")
        assert resp.status_code == 200
        body = resp.get_json()
        assert isinstance(body, dict) and "jobs" in body, body
