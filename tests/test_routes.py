"""
Unit tests for Flask web routes.

Covers: login flow, auth API, settings CRUD, job management,
setup wizard, token endpoints, health check, and schedule endpoints.
Uses Flask's test client with an in-memory config dir.
"""

import json
import os
import threading
import time
from unittest.mock import MagicMock, patch

import pytest

from media_preview_generator.audio_jobs import runner as audio_runner
from media_preview_generator.config import normalize_path_mappings
from media_preview_generator.upgrade import _CURRENT_SCHEMA_VERSION
from media_preview_generator.web.app import create_app
from media_preview_generator.web.settings_manager import reset_settings_manager
from tests.conftest import tls_error

# ---------------------------------------------------------------------------
# Fixtures
# ---------------------------------------------------------------------------


def _save_test_worker_group(resource="cpu", count=1):
    """Save one unambiguous group using the same validated policy as the UI."""
    from media_preview_generator.web.settings_manager import get_settings_manager

    group = {
        "id": "test-group",
        "name": "Test workers",
        "enabled": True,
        "availability": {"mode": "always"},
        "members": [
            {
                "id": "m1",
                "resource": resource,
                "device": "cuda:0" if resource == "gpu" else None,
                "count": count,
                "job_types": (
                    ["previews", "intro_credits"] if resource == "gpu" else ["previews", "intro_credits", "loudness"]
                ),
            }
        ],
    }
    get_settings_manager().update_worker_groups([group])
    return group


SHARED_FLASK_APP = True
MODULE_APP_ENV = {"CONFIG_DIR": "{config_dir}", "WEB_AUTH_TOKEN": "test-token-12345678", "WEB_PORT": "8099"}
MODULE_APP_SETTINGS = {"setup_complete": True}
MODULE_APP_AUTH_TOKEN = "test-token-12345678"
# The api blueprint is exempt from CSRF; tests of the forms turn it on themselves.
MODULE_APP_CONFIG = {"WTF_CSRF_ENABLED": False}


@pytest.fixture()
def app(shared_flask_app):
    """The module's Flask app with a known access token and setup complete."""
    return shared_flask_app


@pytest.fixture()
def client(app):
    """Flask test client."""
    return app.test_client()


@pytest.fixture()
def authed_client(client):
    """Flask test client with an authenticated session."""
    with client.session_transaction() as sess:
        sess["authenticated"] = True
    return client


def _api_headers(token: str = "test-token-12345678") -> dict:
    """Return headers for Bearer-token-authenticated API calls."""
    return {"Authorization": f"Bearer {token}", "Content-Type": "application/json"}


def _allow_dev_tmp_path(monkeypatch: pytest.MonkeyPatch) -> None:
    """Exempt ``/dev`` from the folder-browse denylist for a single test.

    ``tmp_path`` lives under ``/dev/shm`` on this suite's RAM-backed temp root
    (see ``tests/conftest.py``), which would otherwise trip the ``/dev`` entry
    meant to keep real system dirs like ``/dev/sda`` out of the picker.
    ``test_browse_rejects_denylisted_paths`` still exercises the real,
    unpatched denylist.
    """
    from media_preview_generator.web.routes import api_system

    monkeypatch.setattr(api_system, "_BROWSE_DENYLIST", tuple(p for p in api_system._BROWSE_DENYLIST if p != "/dev"))


# ---------------------------------------------------------------------------
# Page Routes
# ---------------------------------------------------------------------------


class TestPageRoutes:
    """Test HTML page routes."""

    def test_index_redirects_to_login_when_unauthenticated(self, client):
        resp = client.get("/", follow_redirects=False)
        # @login_required uses Flask's default redirect (302). A 308 here would
        # mean the route became a permanent redirect, which is a UX regression.
        assert resp.status_code == 302
        assert "/login" in resp.headers.get("Location", "")

    def test_login_page_renders(self, client):
        resp = client.get("/login")
        assert resp.status_code == 200
        # Pin stable form markers — disjunctive substring match on the
        # word "login"/"token" was so loose any error page passed.
        body = resp.data
        assert b'name="token"' in body, "login form must include the token input"
        assert b'type="password"' in body, "token input must be type=password"
        assert b'method="POST"' in body, "login form must POST"

    def test_settings_requires_auth(self, client):
        resp = client.get("/settings", follow_redirects=False)
        assert resp.status_code == 302
        assert "/login" in resp.headers.get("Location", "")

    def test_settings_uses_group_editor_and_api_capacity_limits(self, authed_client):
        resp = authed_client.get("/settings")
        assert resp.status_code == 200
        assert b'id="workerGroupSettings"' in resp.data
        assert b"worker_groups.js" in resp.data
        assert b'id="cpuThreads"' not in resp.data
        # The shared editor consumes API limits; it has no independent legacy count input.
        with patch("media_preview_generator.web.routes.api_worker_groups.MAX_CPU_WORKERS", 7):
            snapshot = authed_client.get("/api/worker-groups")
        assert snapshot.status_code == 200
        assert snapshot.get_json()["limits"]["cpu"] == 7

    def test_settings_lists_each_routing_rule_with_its_own_switch(self, authed_client, monkeypatch):
        """A rule added to the registry shows on the page with no edit to the template."""
        from media_preview_generator.jobs import routing

        extra = routing.Rule(
            "av1", "AV1 files on GPUs", "Labels AV1 files as needing a GPU.", routing.NEEDS, False, None
        )
        monkeypatch.setattr(routing, "RULES", (*routing.RULES, extra))

        body = authed_client.get("/settings").data.decode()

        assert 'id="routing-rules"' in body
        for rule in routing.RULES:
            assert f'data-routing-rule="{rule.id}"' in body
            assert rule.title in body and rule.description in body

    def test_settings_accessible_when_authenticated(self, authed_client):
        resp = authed_client.get("/settings")
        assert resp.status_code == 200
        # Pin stable settings-page markers — substring "setting" is too
        # permissive (any error page mentioning the word "setting"
        # passes). The sidebar nav anchors are the load-bearing structure
        # the page is built around.
        body = resp.data
        assert b'id="settings-sidebar"' in body, "settings page must include the sidebar nav"
        assert b'id="section-processing"' in body, "settings page must include the Processing section"

    def test_library_health_requires_auth(self, client):
        resp = client.get("/library-health", follow_redirects=False)
        assert resp.status_code == 302
        assert "/login" in resp.headers.get("Location", "")

    def test_library_health_page_renders(self, authed_client):
        resp = authed_client.get("/library-health")
        assert resp.status_code == 200
        body = resp.data
        assert b"Library Health" in body
        assert b'id="lhApp"' in body, "page missing the container the JS renders into"
        assert b"js/library_health.js" in body

    def test_webhook_activity_requires_auth(self, client):
        resp = client.get("/webhook-activity", follow_redirects=False)
        assert resp.status_code == 302
        assert "/login" in resp.headers.get("Location", "")

    def test_webhook_activity_page_renders(self, authed_client):
        """The relocated Tools page must carry the history table + pagination
        markup the JS binds to; a 200 with the wrong template would strand
        loadHistory() against missing elements."""
        resp = authed_client.get("/webhook-activity")
        assert resp.status_code == 200
        body = resp.data
        assert b'id="section-webhooks-activity"' in body, "page missing the activity card"
        assert b'id="historyTable"' in body, "page missing the history table the JS renders into"
        assert b'id="historyPaginationControls"' in body, "page missing pagination controls"
        # The markup is inert without the moved JS — assert the load-bearing
        # functions shipped too, so a truncated script copy can't pass green.
        assert b"function loadHistory" in body, "page missing loadHistory() — table would never populate"
        assert b"function clearHistory" in body, "page missing clearHistory() — Clear button would throw"

    def test_automation_links_out_to_webhook_activity_not_inline_table(self, authed_client):
        """After the move, the Automation page must NOT embed the history
        table (that lives under Tools now) but MUST link to it — otherwise
        the configure→verify path is broken."""
        resp = authed_client.get("/automation")
        assert resp.status_code == 200
        body = resp.data
        assert b'id="historyTable"' not in body, "history table must no longer be inline on Automation"
        assert b"/webhook-activity" in body, "Automation must link to the Webhook activity page"

    def test_servers_page_accepts_add_query_param(self, authed_client):
        """Setup wizard step 1's vendor picker redirects to
        /servers?add=<vendor> when the user picks Emby/Jellyfin. The page
        itself must render normally — the actual modal-open is JS-side
        (we only verify the route doesn't choke on the param).

        Pin a stable page marker so a regression that 200s with an empty
        body / wrong template (and the modal-open JS therefore fails
        silently) is still caught.
        """
        for vendor in ("plex", "emby", "jellyfin", "invalid", ""):
            resp = authed_client.get(f"/servers?add={vendor}")
            assert resp.status_code == 200, f"vendor={vendor!r} returned {resp.status_code}"
            # The Add Server modal MUST be present in every render — the
            # whole point of the ?add= deep link is that JS opens it on load.
            assert b'id="addServerModal"' in resp.data, f"vendor={vendor!r} body missing modal"
            assert b'id="serverList"' in resp.data, f"vendor={vendor!r} body missing serverList container"

    def test_gpu_config_panel_js_served(self, client):
        """The shared per-GPU panel JS is loaded by both /setup and /settings.
        If the file is missing or renamed, the wizard's step 4 silently
        breaks (renderGpuConfigPanel undefined). Catch that with a
        smoke check that the static asset is reachable."""
        resp = client.get("/static/js/gpu_config_panel.js")
        assert resp.status_code == 200
        assert b"renderGpuConfigPanel" in resp.data
        assert b"collectGpuConfig" in resp.data

    def test_stepper_js_served(self, client):
        """The shared stepper widget is loaded by base.html for every page.
        If renamed/removed, every numeric input loses its −/+ buttons."""
        resp = client.get("/static/js/stepper.js")
        assert resp.status_code == 200
        assert b"attachStepper" in resp.data
        assert b"attachSteppersTo" in resp.data

    def test_setup_page_loads_shared_panel_scripts(self, client):
        """The wizard relies on three external JS modules (folder picker,
        gpu config panel, servers helpers). A missing <script> tag is a
        silent regression — verify all three are referenced from /setup.
        Uses the unauthed `client` fixture because authed_client marks
        setup_complete and /setup then redirects."""
        resp = client.get("/setup")
        assert resp.status_code == 200
        body = resp.data
        assert b"folder_picker.js" in body
        assert b"gpu_config_panel.js" in body
        assert b"servers.js" in body

    def test_setup_uses_group_editor_and_api_capacity_limits(self, client):
        from media_preview_generator.web.settings_manager import get_settings_manager

        get_settings_manager().update({"setup_complete": False})
        resp = client.get("/setup")
        assert resp.status_code == 200
        assert b'id="workerGroupSettings"' in resp.data
        assert b"worker_groups.js" in resp.data
        assert b'id="cpuThreads"' not in resp.data
        # The shared editor consumes API limits; it has no independent legacy count input.
        with patch("media_preview_generator.web.routes.api_worker_groups.MAX_CPU_WORKERS", 7):
            snapshot = client.get("/api/worker-groups")
        assert snapshot.status_code == 200
        assert snapshot.get_json()["limits"]["cpu"] == 7

    def test_setup_page_inlines_connection_form_partial(self, client):
        """The Emby/Jellyfin connection form is rendered inline inside the
        wizard card (not in a modal popup). Assert the expected markers
        are present and the modal partial is *not* — that combination is
        what makes the wizard feel like one continuous flow."""
        resp = client.get("/setup")
        assert resp.status_code == 200
        body = resp.data
        # Inline panel + connection-form fields from the shared partial
        assert b"ejConnectPanel" in body
        assert b'id="serverUrl"' in body
        assert b'id="auth-method-section"' in body
        # The Add Server modal must NOT be on /setup anymore — it was
        # the popup the user disliked. /servers still has it.
        assert b'id="addServerModal"' not in body

    def test_servers_page_still_has_modal(self, authed_client):
        """Sanity: the modal popup stays on /servers (it's the surface
        for adding servers post-setup). Catches an over-zealous removal."""
        resp = authed_client.get("/servers")
        assert resp.status_code == 200
        assert b'id="addServerModal"' in resp.data
        # The connection-form partial is shared with /setup.
        assert b'id="serverUrl"' in resp.data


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
            assert sess.get("authenticated") is True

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
        """After 5 POSTs to /login, 6th returns 429.

        Assert the matrix: each of the first 5 POSTs returns 200 (legitimate
        invalid-token render), and only the 6th flips to 429. Without this
        ordering check a regression that bumped the limit to 50 would still
        pass the previous test (it only checked that the 6th was 429).
        """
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
        # Verify the session was actually cleared — bare success=True
        # was bug-blind to a no-op endpoint that always returns success.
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


class TestTokenEndpoints:
    """Test token regeneration and info endpoints."""

    def test_regenerate_token_requires_auth(self, client):
        resp = client.post("/api/token/regenerate")
        assert resp.status_code == 401

    def test_regenerate_token_returns_masked(self, client, monkeypatch):
        # The fixture pins WEB_AUTH_TOKEN in env, which causes regenerate_token()
        # to short-circuit and return the env token unchanged. Bypass the env-control
        # gate so the endpoint actually mints a new token on disk and we can verify
        # the change.
        monkeypatch.delenv("WEB_AUTH_TOKEN", raising=False)
        from media_preview_generator.web.auth import load_auth_config

        original_token = load_auth_config()["token"]

        resp = client.post("/api/token/regenerate", headers={"Authorization": f"Bearer {original_token}"})
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["success"] is True
        assert data["token"].startswith("****")
        # Verify the persisted token actually changed — without this assertion
        # a no-op endpoint would still pass the masked-prefix check.
        new_token = load_auth_config()["token"]
        assert new_token != original_token
        assert data["token"].endswith(new_token[-4:])

    def test_regenerate_token_invalidates_session(self, client):
        """After token regeneration, session is cleared; request with old session gets 401."""
        client.post("/api/auth/login", json={"token": "test-token-12345678"})
        client.post("/api/token/regenerate", headers=_api_headers())
        resp = client.get("/api/jobs")
        assert resp.status_code == 401

    def test_setup_token_info(self, client):
        resp = client.get("/api/setup/token-info", headers=_api_headers())
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["token"].startswith("****")
        # The fixture sets WEB_AUTH_TOKEN, so source is "environment".
        # Pin the enumerated value, not just key-presence — a regression
        # returning source="leaked" would have passed.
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
        assert body["token"].startswith("****")
        from media_preview_generator.web.auth import load_auth_config

        assert load_auth_config()["token"] == "supersecret-12345"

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
        # Pin the validation reason — bare 400 was bug-blind to the "match"
        # path firing instead of the "too short" path.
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
        """The check_setup before_request hook used to redirect authed users
        away from /api/setup/skip → /setup, so the POST never reached the
        route and setup_complete never flipped. Regression: the skip endpoint
        is now in the exempt_endpoints list so authed pivots from the
        wizard's vendor picker (Emby/Jellyfin path) actually fire."""
        from media_preview_generator.web.settings_manager import get_settings_manager

        sm = get_settings_manager()
        sm.set("setup_complete", False)
        # Use authed_client so check_setup's "is_authenticated" branch is
        # taken — the bug only fires for authed users.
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
        # Anything other than a redirect to /setup is fine — the route
        # may legitimately 4xx for missing fields, or 200 with ok=False
        # for upstream failures. The bug is *only* the 302 bounce.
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
# Jobs API
# ---------------------------------------------------------------------------


class TestJobsAPI:
    """Test /api/jobs/* endpoints."""

    def test_get_jobs_requires_auth(self, client):
        resp = client.get("/api/jobs")
        assert resp.status_code == 401

    def test_get_jobs_empty(self, client):
        resp = client.get("/api/jobs", headers=_api_headers())
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["jobs"] == []
        assert data["total"] == 0
        assert data["page"] == 1
        assert data["per_page"] == 50
        assert data["pages"] == 1

    def test_create_job(self, client):
        """Test creating a job (mocking _start_job_async to avoid real processing)."""
        with patch("media_preview_generator.web.routes.api_jobs._start_job_async"):
            resp = client.post("/api/jobs", headers=_api_headers(), json={"library_name": "Movies"})
        assert resp.status_code == 201
        data = resp.get_json()
        assert data["status"] == "pending"
        # Pin id is a non-empty string — bare key-presence was bug-blind
        # to a regression returning id=None or id="".
        assert isinstance(data["id"], str) and data["id"], data
        assert data["library_name"] == "Movies"

    def test_create_job_library_ids_propagate_to_overrides(self, client):
        """library_ids array → selected_library_ids in overrides
        (replaces the legacy comma-joined library_id hack)."""
        with patch("media_preview_generator.web.routes.api_jobs._start_job_async") as mock_start:
            resp = client.post(
                "/api/jobs",
                headers=_api_headers(),
                json={
                    "library_ids": ["1", "5", "9"],
                    "library_name": "3 Libraries",
                    "config": {},
                },
            )
        assert resp.status_code == 201
        # Job stored library_id=None for multi-library jobs (display field).
        assert resp.get_json()["library_id"] is None
        # Dispatcher gets the full ID list via selected_library_ids.
        overrides = mock_start.call_args[0][1]
        assert overrides["selected_library_ids"] == ["1", "5", "9"]

    def test_create_job_single_library_id_keeps_back_compat(self, client):
        """Single library_ids element keeps Job.library_id populated for the
        existing Jobs UI rendering."""
        with patch("media_preview_generator.web.routes.api_jobs._start_job_async"):
            resp = client.post(
                "/api/jobs",
                headers=_api_headers(),
                json={"library_ids": ["42"], "library_name": "Movies"},
            )
        assert resp.status_code == 201
        assert resp.get_json()["library_id"] == "42"

    def test_create_job_infers_server_from_single_library_id(self, client):
        """When caller picks one library but no server, infer from library."""
        from media_preview_generator.web.settings_manager import get_settings_manager

        get_settings_manager().update(
            {
                "media_servers": [
                    {
                        "id": "plex-default",
                        "name": "My Plex",
                        "type": "plex",
                        "enabled": True,
                        "libraries": [{"id": "42", "name": "Movies", "enabled": True}],
                    }
                ]
            }
        )
        try:
            with patch("media_preview_generator.web.routes.api_jobs._start_job_async") as mock_start:
                resp = client.post(
                    "/api/jobs",
                    headers=_api_headers(),
                    json={"library_ids": ["42"], "library_name": "Movies"},
                )
            assert resp.status_code == 201
            body = resp.get_json()
            assert body["server_id"] == "plex-default"
            assert body["server_name"] == "My Plex"
            assert body["server_type"] == "plex"
            # Inferred server_id also propagates into the dispatcher overrides
            # so the dispatcher pins to that server (no fan-out leak).
            overrides = mock_start.call_args[0][1]
            assert overrides.get("server_id") == "plex-default"
        finally:
            get_settings_manager().update({"media_servers": []})

    def test_create_job_infers_server_when_all_libraries_from_same_server(self, client):
        """Multi-library jobs where every library belongs to one server
        must still get pinned to that server.

        User picked three Plex libraries
        (Movies + Sports + TV Shows, all on the same Plex) expecting
        "only scan Plex", but because len(library_ids) > 1 the
        inference was short-circuited, server_id stayed empty, and the
        multi-server fan-out published BIFs to Emby + Jellyfin too. The
        pin must fire whenever the library selection resolves to a
        single server — single-library is just the trivial case.
        """
        from media_preview_generator.web.settings_manager import get_settings_manager

        get_settings_manager().update(
            {
                "media_servers": [
                    {
                        "id": "plex-default",
                        "name": "My Plex",
                        "type": "plex",
                        "enabled": True,
                        "libraries": [
                            {"id": "1", "name": "Movies", "enabled": True},
                            {"id": "2", "name": "TV", "enabled": True},
                            {"id": "12", "name": "Sports", "enabled": True},
                        ],
                    },
                    # Second server with DIFFERENT library IDs so a bug
                    # that accidentally picks "first server in list"
                    # would still pass the single-server test. This
                    # server MUST NOT be picked for the Plex-only selection.
                    {
                        "id": "emby-other",
                        "name": "Emby Other",
                        "type": "emby",
                        "enabled": True,
                        "libraries": [{"id": "e1", "name": "Movies", "enabled": True}],
                    },
                ]
            }
        )
        try:
            with patch("media_preview_generator.web.routes.api_jobs._start_job_async") as mock_start:
                resp = client.post(
                    "/api/jobs",
                    headers=_api_headers(),
                    json={"library_ids": ["1", "2", "12"], "library_name": "3 Libraries"},
                )
            assert resp.status_code == 201
            body = resp.get_json()
            assert body["server_id"] == "plex-default", (
                f"All 3 library_ids belong to plex-default; Job.server_id must be pinned to it. "
                f"Got server_id={body['server_id']!r}."
            )
            assert body["server_type"] == "plex"
            overrides = mock_start.call_args[0][1]
            assert overrides.get("server_id") == "plex-default", (
                f"Inferred server_id must propagate into dispatcher overrides so "
                f"the publish fan-out is scoped to plex-default only — without this, "
                f"Emby and Jellyfin still receive bundles for every path they own "
                f"(the symptom users saw). "
                f"Got overrides={overrides!r}."
            )
        finally:
            get_settings_manager().update({"media_servers": []})

    def test_create_job_stays_unpinned_when_libraries_span_servers(self, client):
        """Mixed-server selection legitimately needs peer-equal fan-out."""
        from media_preview_generator.web.settings_manager import get_settings_manager

        get_settings_manager().update(
            {
                "media_servers": [
                    {
                        "id": "plex-default",
                        "name": "My Plex",
                        "type": "plex",
                        "enabled": True,
                        "libraries": [{"id": "1", "name": "Movies", "enabled": True}],
                    },
                    {
                        "id": "emby-other",
                        "name": "My Emby",
                        "type": "emby",
                        "enabled": True,
                        "libraries": [{"id": "e1", "name": "TV", "enabled": True}],
                    },
                ]
            }
        )
        try:
            with patch("media_preview_generator.web.routes.api_jobs._start_job_async"):
                resp = client.post(
                    "/api/jobs",
                    headers=_api_headers(),
                    json={"library_ids": ["1", "e1"], "library_name": "Cross-server"},
                )
            assert resp.status_code == 201
            body = resp.get_json()
            assert body["server_id"] is None, (
                f"Libraries spanning multiple servers must stay unpinned so the "
                f"dispatcher can legitimately fan across both. Got server_id={body['server_id']!r}."
            )
            assert body["server_type"] is None
            assert body["server_name"] is None
        finally:
            get_settings_manager().update({"media_servers": []})

    def test_create_job_explicit_server_id_overrides_inference(self, client):
        """When the caller passes server_id explicitly, never re-infer it."""
        from media_preview_generator.web.settings_manager import get_settings_manager

        get_settings_manager().update(
            {
                "media_servers": [
                    {
                        "id": "plex-A",
                        "name": "Plex A",
                        "type": "plex",
                        "enabled": True,
                        "libraries": [{"id": "100", "name": "Movies", "enabled": True}],
                    },
                    {
                        "id": "plex-B",
                        "name": "Plex B",
                        "type": "plex",
                        "enabled": True,
                        "libraries": [{"id": "200", "name": "Movies", "enabled": True}],
                    },
                ]
            }
        )
        try:
            with patch("media_preview_generator.web.routes.api_jobs._start_job_async") as mock_start:
                # Library 100 belongs to Plex-A but caller pinned to Plex-B
                resp = client.post(
                    "/api/jobs",
                    headers=_api_headers(),
                    json={
                        "library_ids": ["100"],
                        "library_name": "Movies",
                        "server_id": "plex-B",
                    },
                )
            assert resp.status_code == 201
            body = resp.get_json()
            assert body["server_id"] == "plex-B", "Explicit server_id from caller must win over the library inference."
            # Audit fix — also pin the dispatcher-bound override kwargs.
            # The stored Job.server_id is one half of the contract; the
            # OTHER half is the override fed to _start_job_async (which
            # the dispatcher reads to pin the run to a specific server).
            # A regression that resolved the Job correctly but leaked
            # the inferred id into the dispatcher overrides would have
            # passed the previous server_id-only check.
            overrides = mock_start.call_args[0][1]
            assert overrides.get("server_id") == "plex-B", overrides
        finally:
            get_settings_manager().update({"media_servers": []})

    def test_create_job_ignores_credential_overrides(self, client):
        """Job creation must STRIP credential-like keys, not just accept the request.

        Originally this test only asserted the request returned 201 and that
        ``_start_job_async`` was called once — neither of which proves the
        allow-list actually filtered the credential keys. A regression where
        ``plex_token`` / ``plex_url`` flowed straight into the worker's
        Config (replacing the user's real credentials with attacker-supplied
        ones) would have passed silently. Audit fix — assert the SUT
        contract: credentials MUST NOT appear in the overrides dict that
        ``_start_job_async`` receives.
        """
        with patch("media_preview_generator.web.routes.api_jobs._start_job_async") as mock_start:
            resp = client.post(
                "/api/jobs",
                headers=_api_headers(),
                json={
                    "library_name": "Movies",
                    "config": {
                        "plex_token": "evil-token",
                        "plex_url": "http://evil.com",
                        "plex_config_folder": "/tmp/evil",
                    },
                },
            )
        assert resp.status_code == 201
        mock_start.assert_called_once()
        # _start_job_async(job_id, overrides) — both positional. Inspect the
        # second arg for credential leakage.
        call_args = mock_start.call_args
        overrides = call_args[0][1] if len(call_args[0]) > 1 else call_args.kwargs.get("config_overrides", {})
        assert call_args[0][0], "job_id should be present"
        for forbidden_key in ("plex_token", "plex_url", "plex_config_folder"):
            assert forbidden_key not in overrides, (
                f"Credential key {forbidden_key!r} leaked into job overrides — "
                f"the route's allow-list must strip it. overrides={overrides!r}"
            )

    def test_get_specific_job(self, client):
        with patch("media_preview_generator.web.routes.api_jobs._start_job_async"):
            create_resp = client.post("/api/jobs", headers=_api_headers(), json={"library_name": "TV"})
        job_id = create_resp.get_json()["id"]
        resp = client.get(f"/api/jobs/{job_id}", headers=_api_headers())
        assert resp.status_code == 200
        assert resp.get_json()["id"] == job_id

    def test_get_nonexistent_job(self, client):
        resp = client.get("/api/jobs/nonexistent", headers=_api_headers())
        assert resp.status_code == 404

    def test_cancel_job(self, client):
        with patch("media_preview_generator.web.routes.api_jobs._start_job_async"):
            create_resp = client.post("/api/jobs", headers=_api_headers(), json={})
        job_id = create_resp.get_json()["id"]
        resp = client.post(f"/api/jobs/{job_id}/cancel", headers=_api_headers())
        assert resp.status_code == 200
        logs_resp = client.get(f"/api/jobs/{job_id}/logs", headers=_api_headers())
        logs = logs_resp.get_json()["logs"]
        assert any("Cancellation requested by user" in line for line in logs)

    def test_complete_job_does_not_override_cancelled_status(self, client):
        with patch("media_preview_generator.web.routes.api_jobs._start_job_async"):
            create_resp = client.post("/api/jobs", headers=_api_headers(), json={})
        job_id = create_resp.get_json()["id"]

        from media_preview_generator.web.jobs import get_job_manager

        jm = get_job_manager()
        jm.start_job(job_id)
        jm.request_cancellation(job_id)
        jm.cancel_job(job_id)
        jm.complete_job(job_id)

        resp = client.get(f"/api/jobs/{job_id}", headers=_api_headers())
        assert resp.status_code == 200
        assert resp.get_json()["status"] == "cancelled"

    def test_delete_job(self, client):
        with patch("media_preview_generator.web.routes.api_jobs._start_job_async"):
            create_resp = client.post("/api/jobs", headers=_api_headers(), json={})
        job_id = create_resp.get_json()["id"]
        # Cancel first so it can be deleted (only non-running jobs)
        client.post(f"/api/jobs/{job_id}/cancel", headers=_api_headers())
        resp = client.delete(f"/api/jobs/{job_id}", headers=_api_headers())
        assert resp.status_code == 200
        assert resp.get_json()["success"] is True

    def test_delete_nonexistent_job(self, client):
        resp = client.delete("/api/jobs/nonexistent", headers=_api_headers())
        assert resp.status_code == 404

    def test_clear_jobs(self, client):
        # Seed three terminal jobs (cancelled), then clear and verify the
        # exact count came back — key-presence alone would let a regression
        # returning {"cleared": -1} or 0 pass silently.
        with patch("media_preview_generator.web.routes.api_jobs._start_job_async"):
            ids = [client.post("/api/jobs", headers=_api_headers(), json={}).get_json()["id"] for _ in range(3)]
        for jid in ids:
            client.post(f"/api/jobs/{jid}/cancel", headers=_api_headers())

        resp = client.post("/api/jobs/clear", headers=_api_headers())
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["success"] is True
        assert body["cleared"] == 3, body
        # And the jobs are actually gone now.
        list_resp = client.get("/api/jobs", headers=_api_headers())
        assert list_resp.get_json()["total"] == 0

    def test_clear_jobs_with_status_filter(self, client):
        """Clearing ["cancelled"] removes only cancelled jobs and leaves other terminal jobs."""
        from media_preview_generator.web.jobs import get_job_manager

        jm = get_job_manager()
        with patch("media_preview_generator.web.routes.api_jobs._start_job_async"):
            ids = [client.post("/api/jobs", headers=_api_headers(), json={}).get_json()["id"] for _ in range(3)]
        completed_id, failed_id, cancelled_id = ids
        jm.start_job(completed_id)
        jm.complete_job(completed_id)
        jm.start_job(failed_id)
        jm.complete_job(failed_id, error="boom")
        jm.start_job(cancelled_id)
        jm.cancel_job(cancelled_id)

        resp = client.post(
            "/api/jobs/clear",
            headers=_api_headers(),
            json={"statuses": ["cancelled"]},
        )
        assert resp.status_code == 200
        assert resp.get_json()["cleared"] == 1
        remaining = {j["id"] for j in client.get("/api/jobs", headers=_api_headers()).get_json()["jobs"]}
        assert remaining == {completed_id, failed_id}

    def test_clear_jobs_empty_statuses_clears_all_terminal(self, client):
        """Empty body clears all terminal (completed/failed/cancelled) jobs.

        Seed jobs in completed + failed + cancelled + a running one;
        verify the three terminal jobs are cleared and the running one
        survives. Without the survivors check the test is identical to
        an endpoint that just truncates _jobs unconditionally.
        """
        from media_preview_generator.web.jobs import get_job_manager

        jm = get_job_manager()
        with patch("media_preview_generator.web.routes.api_jobs._start_job_async"):
            ids = [client.post("/api/jobs", headers=_api_headers(), json={}).get_json()["id"] for _ in range(4)]
        completed_id, failed_id, cancelled_id, running_id = ids
        jm.start_job(completed_id)
        jm.complete_job(completed_id)
        jm.start_job(failed_id)
        jm.complete_job(failed_id, error="boom")
        jm.start_job(cancelled_id)
        jm.cancel_job(cancelled_id)
        jm.start_job(running_id)  # left RUNNING

        resp = client.post("/api/jobs/clear", headers=_api_headers(), json={})
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["cleared"] == 3, body
        # The running job survived; only the three terminal ones were removed.
        remaining = {j["id"] for j in client.get("/api/jobs", headers=_api_headers()).get_json()["jobs"]}
        assert remaining == {running_id}, remaining

    def test_get_jobs_pagination(self, client):
        """Pagination returns correct slices and metadata."""
        with patch("media_preview_generator.web.routes.api_jobs._start_job_async"):
            for _ in range(5):
                client.post("/api/jobs", headers=_api_headers(), json={})

        resp = client.get("/api/jobs?page=1&per_page=2", headers=_api_headers())
        data = resp.get_json()
        assert resp.status_code == 200
        assert len(data["jobs"]) == 2
        assert data["total"] == 5
        assert data["page"] == 1
        assert data["per_page"] == 2
        assert data["pages"] == 3

    def test_get_jobs_pagination_last_page(self, client):
        """Last page may have fewer items than per_page."""
        with patch("media_preview_generator.web.routes.api_jobs._start_job_async"):
            for _ in range(5):
                client.post("/api/jobs", headers=_api_headers(), json={})

        resp = client.get("/api/jobs?page=3&per_page=2", headers=_api_headers())
        data = resp.get_json()
        assert len(data["jobs"]) == 1
        assert data["page"] == 3

    def test_get_jobs_pagination_out_of_range(self, client):
        """Page beyond total returns empty jobs list."""
        resp = client.get("/api/jobs?page=99&per_page=10", headers=_api_headers())
        data = resp.get_json()
        assert resp.status_code == 200
        assert data["jobs"] == []
        assert data["page"] == 99

    def test_get_jobs_unpaginated(self, client):
        """page=0 returns all jobs without pagination."""
        with patch("media_preview_generator.web.routes.api_jobs._start_job_async"):
            for _ in range(3):
                client.post("/api/jobs", headers=_api_headers(), json={})

        resp = client.get("/api/jobs?page=0", headers=_api_headers())
        data = resp.get_json()
        assert resp.status_code == 200
        assert len(data["jobs"]) == 3
        assert data["page"] == 0
        assert data["pages"] == 1

    def test_get_jobs_sort_order(self, client):
        """Jobs are sorted: running first, pending oldest-first, terminal newest-first."""
        from media_preview_generator.web.jobs import get_job_manager

        jm = get_job_manager()
        with patch("media_preview_generator.web.routes.api_jobs._start_job_async"):
            r1 = client.post("/api/jobs", headers=_api_headers(), json={})
            r2 = client.post("/api/jobs", headers=_api_headers(), json={})
            r3 = client.post("/api/jobs", headers=_api_headers(), json={})

        id1, id2, _id3 = r1.get_json()["id"], r2.get_json()["id"], r3.get_json()["id"]
        jm.start_job(id1)
        jm.complete_job(id1)
        jm.start_job(id2)

        resp = client.get("/api/jobs?page=0", headers=_api_headers())
        jobs = resp.get_json()["jobs"]
        statuses = [j["status"] for j in jobs]
        assert statuses[0] == "running"
        assert statuses[1] == "pending"
        assert statuses[2] == "completed"

    def test_get_job_stats(self, client):
        # Empty seed state — every counter must be 0, not None / missing.
        # The dashboard renders these directly; a regression where
        # ``get_stats()`` returned ``{"total": None}`` previously passed
        # because the test only checked key presence.
        resp = client.get("/api/jobs/stats", headers=_api_headers())
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["total"] == 0
        assert data["pending"] == 0
        assert data["running"] == 0
        assert data["completed"] == 0
        assert data["failed"] == 0
        assert data["cancelled"] == 0

        # Seed one of each terminal state and re-check the per-status counters.
        from media_preview_generator.web.jobs import get_job_manager

        jm = get_job_manager()
        with patch("media_preview_generator.web.routes.api_jobs._start_job_async"):
            ids = [client.post("/api/jobs", headers=_api_headers(), json={}).get_json()["id"] for _ in range(3)]
        completed_id, failed_id, cancelled_id = ids
        jm.start_job(completed_id)
        jm.complete_job(completed_id)
        jm.start_job(failed_id)
        jm.complete_job(failed_id, error="boom")
        jm.start_job(cancelled_id)
        jm.cancel_job(cancelled_id)

        data2 = client.get("/api/jobs/stats", headers=_api_headers()).get_json()
        assert data2["total"] == 3
        assert data2["completed"] == 1
        assert data2["failed"] == 1
        assert data2["cancelled"] == 1
        assert data2["running"] == 0
        assert data2["pending"] == 0

    def test_get_worker_statuses(self, client):
        # Idle path: with no running job + no dispatcher pool, the route
        # synthesises idle workers from the configured gpu_config + cpu_threads
        # (see api_jobs._build_idle_workers_from_config).
        # Pin per-entry shape so an empty list (or wrong-shape entries) fails
        # — key-presence + isinstance(list) was bug-blind to both.
        from media_preview_generator.web.settings_manager import get_settings_manager

        sm = get_settings_manager()
        # Force a known CPU thread count so we can pin the idle worker count.
        _save_test_worker_group(count=3)
        sm.set("gpu_config", [])

        resp = client.get("/api/jobs/workers", headers=_api_headers())
        assert resp.status_code == 200
        data = resp.get_json()
        assert isinstance(data["workers"], list)
        # 3 CPU workers + 0 GPUs = 3 entries.
        assert len(data["workers"]) == 3, data
        # Every entry must carry the FULL idle-worker contract — same key
        # set the dispatcher's _build_worker_statuses() emits for idle rows.
        # Without parity, a regression that drops a field from one path but
        # not the other would silently flip the UI between rendering modes
        # when the dispatcher takes over (e.g. missing ffmpeg_started =
        # workers stuck in "Working…" branch as in the dev regression).
        idle_contract_keys = {
            "worker_id",
            "worker_type",
            "worker_name",
            "status",
            "current_title",
            "library_name",
            "progress_percent",
            "speed",
            "remaining_time",
            "fallback_active",
            "fallback_reason",
            "fallback_title",
            "ffmpeg_started",
            "current_phase",
        }
        for entry in data["workers"]:
            assert isinstance(entry, dict), entry
            missing = idle_contract_keys - entry.keys()
            assert not missing, (
                f"synth idle worker dropped {missing!r} — diverges from the dispatcher's "
                f"idle row shape and lets a regression slip through. entry={entry!r}"
            )
            assert isinstance(entry["worker_id"], int), entry
            assert entry["worker_type"] in {"GPU", "CPU"}, entry
            assert isinstance(entry["worker_name"], str) and entry["worker_name"], entry
            assert entry["status"] == "idle", entry
            assert entry["current_title"] == "", entry
            assert entry["progress_percent"] == 0, entry
            assert entry["speed"] == "0.0x", entry
            # Idle-state defaults the UI relies on.
            assert entry["ffmpeg_started"] is False, entry
            assert entry["current_phase"] == "", entry

    def test_workers_endpoint_returns_synth_idle_during_enumeration_phase(self, client):
        """The Workers panel went BLANK for
        30-60+ seconds at the start of a Jellyfin Shows scan (118k
        items). Workers reappeared the moment the user cancelled.

        Root cause: the multi-server dispatcher only builds slots AND
        emits the initial worker snapshot AFTER enumeration finishes,
        and enumeration of a huge library takes tens of seconds. The
        previous gate (commit 49dcd7b) returned ``[]`` during that
        window to avoid mixing the legacy 0-based fallback with the
        multi-server 1-based scheme — but the user's mental model is
        "workers are always visible; jobs just feed items into them."

        Fix: when a job is running AND ``_worker_statuses`` is empty
        (enumeration phase), return synthesised idle workers from
        the saved config using the SAME 1-based ID scheme the
        dispatcher will use. When the dispatcher's force-emit lands,
        ``_worker_statuses`` populates with the same keys and the
        cards transition in place — no DOM swap, no blank panel.

        Contract pinned by this test:
        * during enumeration, API returns non-empty workers list;
        * those workers use 1-based IDs (matching the multi-server
          dispatcher's ``_seq_state["slot"]`` scheme, so the eventual
          real emit doesn't trigger a card-key change);
        * shape parity with the legacy synth path (other test pins
          this separately, but cross-reference here is helpful).
        """
        from media_preview_generator.web.jobs import Job, JobStatus, get_job_manager
        from media_preview_generator.web.settings_manager import get_settings_manager

        # Pin a known worker count so the assertion is deterministic.
        sm = get_settings_manager()
        _save_test_worker_group(count=3)
        sm.set("gpu_config", [])

        jm = get_job_manager()
        jm.clear_worker_statuses()

        job = Job(id="job-enumerating", status=JobStatus.RUNNING, created_at="2026-05-14T00:00:00Z")
        with jm._lock:
            jm._jobs[job.id] = job
            jm._running_job_ids.add(job.id)
        try:
            resp = client.get("/api/jobs/workers", headers=_api_headers())
            workers = resp.get_json()["workers"]
        finally:
            with jm._lock:
                jm._jobs.pop(job.id, None)
                jm._running_job_ids.discard(job.id)

        assert workers, (
            "With a multi-server job in its enumeration phase (RUNNING + empty _worker_statuses), "
            "the API must return synthesised idle workers so the dashboard panel doesn't go blank "
            "for the 30-60+ seconds it takes Jellyfin to walk a 118k-item library. "
            "Got empty list — the user sees 'No active workers' during enumeration, which "
            "was the regression."
        )
        assert len(workers) == 3, f"Expected 3 idle CPU workers (cpu_threads=3); got {len(workers)}"
        ids = [w["worker_id"] for w in workers]
        # 1-based IDs match the multi-server dispatcher's _seq_state
        # scheme — when the real force-emit lands, same keys are
        # updated and cards transition in place.
        assert ids == [1, 2, 3], (
            f"Synth idle workers during enumeration must use 1-based IDs to match the "
            f"multi-server dispatcher's slot IDs (so the eventual real emit doesn't "
            f"trigger a DOM-key swap). Got IDs: {ids!r}"
        )
        for w in workers:
            assert w["status"] == "idle", f"workers during enumeration are idle until dispatch: {w!r}"

    def test_synth_idle_workers_match_dispatcher_idle_shape(self, client):
        """Parity guard: ``_build_idle_workers_from_config`` (used before
        any pool exists) and ``JobDispatcher._build_worker_statuses``
        (used once the pool is created) MUST produce the same key set
        for an idle worker. Otherwise the row's key set silently changes
        the moment the first job runs, and any UI field bound to a key
        present in only one path flickers on/off across that boundary.
        """
        from media_preview_generator.jobs.dispatcher import JobDispatcher, reset_dispatcher
        from media_preview_generator.jobs.worker import WorkerPool
        from media_preview_generator.web.routes.api_jobs import _build_idle_workers_from_config
        from media_preview_generator.web.settings_manager import get_settings_manager

        sm = get_settings_manager()
        sm.set("cpu_threads", 1)
        sm.set("gpu_config", [])

        synth = _build_idle_workers_from_config()
        assert synth, "Need at least one synthesised idle worker for parity check"
        synth_keys = set(synth[0].keys())

        reset_dispatcher()
        pool = WorkerPool(cpu_workers=1, gpu_workers=0, selected_gpus=[])
        dispatcher = JobDispatcher(pool)
        try:
            dispatch_idle = dispatcher._build_worker_statuses()
            assert dispatch_idle, "dispatcher idle row missing"
            dispatch_keys = set(dispatch_idle[0].keys())
        finally:
            dispatcher.shutdown()
            reset_dispatcher()

        assert synth_keys == dispatch_keys, (
            f"idle row shape diverges between paths.\n"
            f"  synth-only: {sorted(synth_keys - dispatch_keys)!r}\n"
            f"  dispatcher-only: {sorted(dispatch_keys - synth_keys)!r}"
        )

    def test_get_job_logs(self, client):
        with patch("media_preview_generator.web.routes.api_jobs._start_job_async"):
            create_resp = client.post("/api/jobs", headers=_api_headers(), json={})
        job_id = create_resp.get_json()["id"]
        resp = client.get(f"/api/jobs/{job_id}/logs", headers=_api_headers())
        assert resp.status_code == 200
        data = resp.get_json()
        assert "logs" in data
        assert "log_cleared_by_retention" in data
        assert data["log_cleared_by_retention"] is False

    def test_get_job_logs_returns_retention_flag_when_log_cleared(self, client, app):
        """When job exists but log file was removed by retention, API returns log_cleared_by_retention."""
        with patch("media_preview_generator.web.routes.api_jobs._start_job_async"):
            create_resp = client.post("/api/jobs", headers=_api_headers(), json={})
        job_id = create_resp.get_json()["id"]
        from media_preview_generator.web.jobs import get_job_manager

        jm = get_job_manager()
        jm.start_job(job_id)
        jm.complete_job(job_id)
        # Remove in-memory logs and delete log file to simulate retention cleanup
        jm._delete_job_log_file(job_id)
        jm._job_logs.pop(job_id, None)
        resp = client.get(f"/api/jobs/{job_id}/logs", headers=_api_headers())
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["log_cleared_by_retention"] is True
        assert data["logs"] == ["Log file was cleared due to log retention policy."]

    def test_pause_resume_job(self, client):
        """A preview pause belongs to that job and leaves the global pause alone."""
        from media_preview_generator.web.settings_manager import get_settings_manager

        sm = get_settings_manager()
        # Start unpaused so we can witness the toggle.
        sm.processing_paused = False

        with patch("media_preview_generator.web.routes.api_jobs._start_job_async"):
            create_resp = client.post("/api/jobs", headers=_api_headers(), json={})
        job_id = create_resp.get_json()["id"]

        from media_preview_generator.web.jobs import get_job_manager

        jm = get_job_manager()
        jm.start_job(job_id)

        pause_resp = client.post(f"/api/jobs/{job_id}/pause", headers=_api_headers())
        assert pause_resp.status_code == 200
        assert pause_resp.get_json().get("paused") is True
        # Verify the job owns the pause and unrelated jobs can continue.
        assert jm.is_pause_requested(job_id)
        assert sm.processing_paused is False

        resume_resp = client.post(f"/api/jobs/{job_id}/resume", headers=_api_headers())
        assert resume_resp.status_code == 200
        assert resume_resp.get_json().get("paused") is False
        assert sm.processing_paused is False

    @pytest.mark.parametrize("kind", ["previews", "intro_credits", "loudness"])
    def test_pause_resume_job_matrix_by_kind(self, client, kind):
        """Every job kind has an independent manual pause."""
        from media_preview_generator.web.jobs import get_job_manager
        from media_preview_generator.web.settings_manager import get_settings_manager

        sm = get_settings_manager()
        sm.processing_paused = False
        jm = get_job_manager()
        job = jm.create_job(library_name="x", kind=kind)
        jm.start_job(job.id)

        resp = client.post(f"/api/jobs/{job.id}/pause", headers=_api_headers())
        assert resp.status_code == 200
        assert sm.processing_paused is False
        assert jm.is_pause_requested(job.id) is True
        assert resp.get_json()["paused"] is True

        resp = client.post(f"/api/jobs/{job.id}/resume", headers=_api_headers())
        assert resp.status_code == 200
        assert sm.processing_paused is False
        assert jm.is_pause_requested(job.id) is False

    def test_pause_pending_intro_credits_job_holds_it_before_admission(self, client):
        from media_preview_generator.web.jobs import get_job_manager

        job = get_job_manager().create_job(library_name="x", kind="intro_credits")
        resp = client.post(f"/api/jobs/{job.id}/pause", headers=_api_headers())
        assert resp.status_code == 200
        assert get_job_manager().is_pause_requested(job.id)
        assert get_job_manager().get_job(job.id).status.value == "pending"

    def test_resume_pending_intro_credits_job_is_409(self, client):
        from media_preview_generator.web.jobs import get_job_manager

        job = get_job_manager().create_job(library_name="x", kind="intro_credits")
        resp = client.post(f"/api/jobs/{job.id}/resume", headers=_api_headers())
        assert resp.status_code == 409

    def test_global_pause_preserves_all_per_job_pause_flags(self, client):
        """Pause all holds Intro & Credits jobs through the global flag; their per-job flag is the user's own."""
        from media_preview_generator.web.jobs import get_job_manager
        from media_preview_generator.web.settings_manager import get_settings_manager

        sm = get_settings_manager()
        sm.processing_paused = False
        jm = get_job_manager()
        prev = jm.create_job(library_name="p")
        ic = jm.create_job(library_name="ic", kind="intro_credits")
        jm.start_job(prev.id)
        jm.start_job(ic.id)
        try:
            resp = client.post("/api/processing/pause", headers=_api_headers())
            assert resp.status_code == 200
            assert sm.processing_paused is True
            assert jm.is_pause_requested(prev.id) is False
            assert jm.is_pause_requested(ic.id) is False
            assert jm.get_job(ic.id).paused is False
        finally:
            sm.processing_paused = False

    @pytest.mark.parametrize("resume_via", ["global_resume", "preview_job_resume"])
    def test_global_resume_keeps_an_intro_credits_jobs_own_pause(self, client, resume_via):
        """Global and individual Resume only clear the pause each one owns."""
        from media_preview_generator.web.jobs import get_job_manager
        from media_preview_generator.web.settings_manager import get_settings_manager

        sm = get_settings_manager()
        jm = get_job_manager()
        prev = jm.create_job(library_name="p")
        ic = jm.create_job(library_name="ic", kind="intro_credits")
        jm.start_job(prev.id)
        jm.start_job(ic.id)
        assert jm.request_pause(prev.id)
        assert jm.request_pause(ic.id)
        sm.processing_paused = True
        url = "/api/processing/resume" if resume_via == "global_resume" else f"/api/jobs/{prev.id}/resume"
        try:
            with patch("media_preview_generator.web.routes.job_runner._start_job_async"):
                resp = client.post(url, headers=_api_headers())
            assert resp.status_code == 200
            assert sm.processing_paused is (resume_via == "preview_job_resume")
            assert jm.is_pause_requested(prev.id) is (resume_via == "global_resume")
            assert jm.is_pause_requested(ic.id) is True
            assert jm.get_job(ic.id).paused is True
        finally:
            sm.processing_paused = False

    def test_resume_intro_credits_job_while_global_pause_reports_processing_paused(self, client):
        from media_preview_generator.web.jobs import get_job_manager
        from media_preview_generator.web.settings_manager import get_settings_manager

        sm = get_settings_manager()
        jm = get_job_manager()
        ic = jm.create_job(library_name="ic", kind="intro_credits")
        jm.start_job(ic.id)
        assert jm.request_pause(ic.id)
        sm.processing_paused = True
        try:
            resp = client.post(f"/api/jobs/{ic.id}/resume", headers=_api_headers())
            assert resp.status_code == 200
            body = resp.get_json()
            assert body["id"] == ic.id and body["kind"] == "intro_credits"
            assert body["paused"] is False
            assert body["processing_paused"] is True
            assert sm.processing_paused is True
            assert jm.is_pause_requested(ic.id) is False
        finally:
            sm.processing_paused = False

    def test_processing_state_get(self, client):
        """GET /api/processing/state returns global pause state.

        Round-trips both branches — a regression that hard-coded the
        return value (always True or always False) would have passed
        the previous "key in body + isinstance bool" assertion.
        """
        from media_preview_generator.web.settings_manager import get_settings_manager

        sm = get_settings_manager()
        sm.processing_paused = False
        resp = client.get("/api/processing/state", headers=_api_headers())
        assert resp.status_code == 200
        assert resp.get_json()["paused"] is False

        sm.processing_paused = True
        try:
            resp2 = client.get("/api/processing/state", headers=_api_headers())
            assert resp2.status_code == 200
            assert resp2.get_json()["paused"] is True
        finally:
            sm.processing_paused = False

    def test_processing_pause_resume(self, client):
        """POST /api/processing/pause and resume set and return global state."""
        pause_resp = client.post("/api/processing/pause", headers=_api_headers())
        assert pause_resp.status_code == 200
        assert pause_resp.get_json()["paused"] is True

        state_resp = client.get("/api/processing/state", headers=_api_headers())
        assert state_resp.get_json()["paused"] is True

        resume_resp = client.post("/api/processing/resume", headers=_api_headers())
        assert resume_resp.status_code == 200
        assert resume_resp.get_json()["paused"] is False

        state_resp2 = client.get("/api/processing/state", headers=_api_headers())
        assert state_resp2.get_json()["paused"] is False

    def test_job_not_started_when_processing_paused(self, client):
        """When global processing is paused, new job remains pending (not started)."""
        import time

        from media_preview_generator.web.settings_manager import get_settings_manager

        get_settings_manager().processing_paused = True
        try:
            create_resp = client.post("/api/jobs", headers=_api_headers(), json={})
            assert create_resp.status_code == 201
            job_id = create_resp.get_json()["id"]
            time.sleep(0.3)
            job_resp = client.get(f"/api/jobs/{job_id}", headers=_api_headers())
            assert job_resp.status_code == 200
            assert job_resp.get_json()["status"] == "pending"
        finally:
            get_settings_manager().processing_paused = False

    def test_scale_workers_add_remove(self, client):
        from media_preview_generator.web.jobs import get_job_manager
        from media_preview_generator.web.settings_manager import get_settings_manager

        group = _save_test_worker_group()
        job = get_job_manager().create_job(library_name="x")
        get_job_manager().start_job(job.id)
        with patch("media_preview_generator.web.routes.api_worker_groups.reconcile_group_settings") as reconcile:
            reconcile.return_value = None
            for action, expected in (("add", 3), ("remove", 1)):
                response = client.post(
                    f"/api/jobs/{job.id}/workers/{action}",
                    headers=_api_headers(),
                    json={"worker_type": "CPU", "count": 2},
                )
                assert response.status_code == 200
                assert response.get_json()["group_id"] == group["id"]
                assert get_settings_manager().worker_groups[0]["members"][0]["count"] == expected
            assert reconcile.call_count == 2
            assert all(call.args == (get_settings_manager(),) for call in reconcile.call_args_list)

    def test_scale_workers_remove_busy_workers_returns_scheduled_removal(self, client):
        """The route reports newly draining slots while saving the reduced group."""
        from media_preview_generator.web.jobs import get_job_manager
        from media_preview_generator.web.settings_manager import get_settings_manager

        group = _save_test_worker_group(resource="gpu", count=2)
        job = get_job_manager().create_job(library_name="x")
        get_job_manager().start_job(job.id)
        pool = MagicMock()
        pool.member_snapshots.side_effect = [
            [{"group_id": group["id"], "member_id": "m1", "finishing": 0}],
            [{"group_id": group["id"], "member_id": "m1", "finishing": 2}],
        ]
        with (
            patch("media_preview_generator.web.routes.api_jobs._get_shared_worker_pool", return_value=pool),
            patch("media_preview_generator.web.routes.api_worker_groups.reconcile_group_settings", return_value=None),
        ):
            response = client.post(
                f"/api/jobs/{job.id}/workers/remove",
                headers=_api_headers(),
                json={"worker_type": "GPU", "count": 2},
            )
        assert response.status_code == 200
        data = response.get_json()
        assert (data["removed"], data["scheduled_removal"], data["unavailable"]) == (0, 2, 0)
        assert get_settings_manager().worker_groups[0]["enabled"] is False
        assert get_settings_manager().worker_groups[0]["members"][0]["count"] == 2

    def test_scale_workers_remove_returns_unavailable_when_fewer_workers_exist(self, client):
        """Remove endpoint returns unavailable when requesting more than existing workers."""
        with patch("media_preview_generator.web.routes.api_jobs._start_job_async"):
            create_resp = client.post("/api/jobs", headers=_api_headers(), json={})
        job_id = create_resp.get_json()["id"]

        from media_preview_generator.web.jobs import get_job_manager

        jm = get_job_manager()
        jm.start_job(job_id)
        pool = MagicMock()
        pool.remove_workers.return_value = {
            "removed": 1,
            "scheduled": 0,
            "unavailable": 1,
        }
        jm.set_active_worker_pool(job_id, pool)

        with patch(
            "media_preview_generator.web.routes.api_jobs._change_saved_cpu_worker_count",
            return_value=({"removed": 1, "deferred": 0}, 1, 0),
        ):
            remove_resp = client.post(
                f"/api/jobs/{job_id}/workers/remove",
                headers=_api_headers(),
                json={"worker_type": "CPU", "count": 2},
            )
        assert remove_resp.status_code == 200
        pool.remove_workers.assert_not_called()
        data = remove_resp.get_json()
        assert data["removed"] == 1
        assert data["scheduled_removal"] == 0
        assert data["unavailable"] == 1

    def test_workers_add_global_no_pool_updates_saved_group(self, client):
        """POST /api/workers/add persists the group even before a pool exists."""
        resp = client.post(
            "/api/workers/add",
            headers=_api_headers(),
            json={"worker_type": "CPU", "count": 1},
        )
        assert resp.status_code == 200
        from media_preview_generator.web.settings_manager import get_settings_manager

        group = get_settings_manager().worker_groups[0]
        assert group["enabled"] is True
        assert group["members"][0]["count"] == 2

    def test_workers_remove_global_no_pool_updates_saved_group(self, client):
        """POST /api/workers/remove persists the group even before a pool exists."""
        resp = client.post(
            "/api/workers/remove",
            headers=_api_headers(),
            json={"worker_type": "CPU", "count": 1},
        )
        assert resp.status_code == 200
        from media_preview_generator.web.settings_manager import get_settings_manager

        group = get_settings_manager().worker_groups[0]
        assert group["enabled"] is False
        assert group["members"][0]["count"] == 1

    def test_workers_add_global_success(self, client):
        """GPU scaling persists the chosen group and applies it to the shared pool."""
        from media_preview_generator.web.settings_manager import get_settings_manager

        group = _save_test_worker_group(resource="gpu", count=1)
        with patch(
            "media_preview_generator.web.routes.api_worker_groups.reconcile_group_settings", return_value=None
        ) as reconcile:
            response = client.post("/api/workers/add", headers=_api_headers(), json={"worker_type": "GPU", "count": 2})
        assert response.status_code == 200
        assert response.get_json()["added"] == 2
        assert response.get_json()["group_id"] == group["id"]
        assert get_settings_manager().worker_groups[0]["members"][0]["count"] == 3
        reconcile.assert_called_once_with(get_settings_manager())

    def test_workers_remove_global_success(self, client):
        """CPU scaling persists the lower group count and requests reconciliation."""
        from media_preview_generator.web.settings_manager import get_settings_manager

        group = _save_test_worker_group(count=3)
        with patch(
            "media_preview_generator.web.routes.api_worker_groups.reconcile_group_settings", return_value=None
        ) as reconcile:
            response = client.post(
                "/api/workers/remove", headers=_api_headers(), json={"worker_type": "CPU", "count": 1}
            )
        assert response.status_code == 200
        assert response.get_json()["removed"] == 1
        assert response.get_json()["group_id"] == group["id"]
        assert get_settings_manager().worker_groups[0]["members"][0]["count"] == 2
        assert get_settings_manager().cpu_threads == 2
        reconcile.assert_called_once_with(get_settings_manager())


# ---------------------------------------------------------------------------
# Manual Trigger API
# ---------------------------------------------------------------------------


class TestManualTriggerAPI:
    """Test POST /api/jobs/manual endpoint."""

    def test_manual_trigger_valid_path(self, client, tmp_path):
        """Valid file path creates a job and returns 201."""
        test_file = tmp_path / "movie.mkv"
        test_file.touch()

        with patch("media_preview_generator.web.routes.api_jobs._start_job_async") as mock_start:
            with patch("media_preview_generator.web.routes.api_jobs.MEDIA_ROOT", str(tmp_path)):
                resp = client.post(
                    "/api/jobs/manual",
                    headers=_api_headers(),
                    json={"file_paths": [str(test_file)]},
                )
        assert resp.status_code == 201
        data = resp.get_json()
        assert "id" in data
        assert "Manual:" in data.get("library_name", "")
        mock_start.assert_called_once()
        config_overrides = mock_start.call_args[0][1]
        # Audit fix — also assert the override SHAPE the dispatcher
        # depends on, not just that webhook_paths contains the file.
        # A regression that flipped force_generate to True silently or
        # injected unexpected library filters would have passed.
        assert config_overrides["webhook_paths"] == [str(test_file)]
        # force_generate defaults to False unless caller passes regenerate=True
        assert config_overrides.get("force_generate", False) is False, (
            "manual trigger must NOT silently force regeneration"
        )

    def test_manual_trigger_with_force_regenerate_propagates(self, client, tmp_path):
        """Audit fix — matrix cell missing: manual trigger with
        force_regenerate=True must surface as force_generate=True
        in the dispatcher overrides."""
        test_file = tmp_path / "movie.mkv"
        test_file.touch()

        with patch("media_preview_generator.web.routes.api_jobs._start_job_async") as mock_start:
            with patch("media_preview_generator.web.routes.api_jobs.MEDIA_ROOT", str(tmp_path)):
                resp = client.post(
                    "/api/jobs/manual",
                    headers=_api_headers(),
                    json={"file_paths": [str(test_file)], "force_regenerate": True},
                )
        assert resp.status_code == 201
        mock_start.assert_called_once()
        config_overrides = mock_start.call_args[0][1]
        assert config_overrides.get("force_generate") is True, (
            f"force_regenerate=True must propagate as force_generate=True; got {config_overrides!r}"
        )

    def test_manual_trigger_no_paths(self, client):
        """Empty file_paths returns 400."""
        resp = client.post(
            "/api/jobs/manual",
            headers=_api_headers(),
            json={"file_paths": []},
        )
        assert resp.status_code == 400
        assert "required" in resp.get_json()["error"].lower()

    def test_manual_trigger_missing_body(self, client):
        """Missing JSON body returns 400 with a meaningful error."""
        resp = client.post(
            "/api/jobs/manual",
            headers=_api_headers(),
            json={},
        )
        assert resp.status_code == 400
        # Pin the validation reason — bare 400 collides with any other
        # 400-emitting branch (auth, server inference, etc.).
        assert "file_paths is required" in resp.get_json()["error"]

    def test_manual_trigger_path_outside_media_root(self, client, tmp_path):
        """Path traversal outside MEDIA_ROOT returns 400."""
        media_root = tmp_path / "media"
        media_root.mkdir()

        with patch("media_preview_generator.web.routes.api_jobs._start_job_async"):
            with patch("media_preview_generator.web.routes.api_jobs.MEDIA_ROOT", str(media_root)):
                resp = client.post(
                    "/api/jobs/manual",
                    headers=_api_headers(),
                    json={"file_paths": ["/etc/passwd"]},
                )
        assert resp.status_code == 400
        assert "outside" in resp.get_json()["error"].lower()

    def test_manual_trigger_requires_auth(self, client):
        """Unauthenticated request returns 401."""
        resp = client.post(
            "/api/jobs/manual",
            json={"file_paths": ["/media/test.mkv"]},
        )
        assert resp.status_code == 401

    def test_manual_trigger_multiple_paths(self, client, tmp_path):
        """Multiple file paths produce a job labeled with file count, AND
        the dispatcher overrides carry BOTH paths through.

        Audit fix — previously only the label substring was checked, so a
        regression that dropped the second file (and the dispatcher
        therefore never processed it) would have passed silently.
        """
        f1 = tmp_path / "a.mkv"
        f2 = tmp_path / "b.mkv"
        f1.touch()
        f2.touch()

        with patch("media_preview_generator.web.routes.api_jobs._start_job_async") as mock_start:
            with patch("media_preview_generator.web.routes.api_jobs.MEDIA_ROOT", str(tmp_path)):
                resp = client.post(
                    "/api/jobs/manual",
                    headers=_api_headers(),
                    json={"file_paths": [str(f1), str(f2)]},
                )
        assert resp.status_code == 201
        data = resp.get_json()
        assert "2 files" in data.get("library_name", "")
        # Pin the dispatcher overrides shape — both files must appear in
        # webhook_paths in the order the caller supplied them.
        mock_start.assert_called_once()
        config_overrides = mock_start.call_args[0][1]
        assert config_overrides["webhook_paths"] == [str(f1), str(f2)], config_overrides


# ---------------------------------------------------------------------------
# Settings API
# ---------------------------------------------------------------------------


class TestSettingsAPI:
    """Test /api/settings endpoints."""

    def test_get_settings(self, client):
        resp = client.get("/api/settings", headers=_api_headers())
        assert resp.status_code == 200
        data = resp.get_json()
        # Pin the types that downstream UI math/widgets bind to —
        # bare key-presence let a regression returning None / "" pass.
        assert isinstance(data["gpu_threads"], int)
        assert isinstance(data["cpu_threads"], int)
        assert data["plex_verify_ssl"] is True

    def test_removed_max_concurrent_jobs_is_not_served_and_a_post_with_it_is_ignored(self, client):
        """The setting is gone: GET omits it, and an old client that still posts it is not refused or stored."""
        assert "max_concurrent_jobs" not in client.get("/api/settings", headers=_api_headers()).get_json()

        resp = client.post(
            "/api/settings",
            headers=_api_headers(),
            json={"max_concurrent_jobs": 99, "cpu_threads": 1},
        )

        assert resp.status_code == 200
        from media_preview_generator.web.settings_manager import get_settings_manager

        assert get_settings_manager().get("max_concurrent_jobs") is None
        assert "max_concurrent_jobs" not in client.get("/api/settings", headers=_api_headers()).get_json()

    def test_get_settings_returns_path_mappings(self, client):
        """GET /api/settings includes path_mappings when present."""
        path_mappings = [
            {
                "plex_prefix": "/data",
                "local_prefix": "/mnt/data",
                "webhook_prefixes": [],
            }
        ]
        client.post(
            "/api/settings",
            headers=_api_headers(),
            json={"path_mappings": path_mappings},
        )
        resp = client.get("/api/settings", headers=_api_headers())
        assert resp.status_code == 200
        assert resp.get_json().get("path_mappings") == path_mappings

    def test_get_settings_returns_exclude_paths(self, client):
        """GET /api/settings includes exclude_paths; save and load round-trip."""
        exclude_paths = [
            {"value": "/mnt/media/archive", "type": "path"},
            {"value": r".*\.iso$", "type": "regex"},
        ]
        client.post(
            "/api/settings",
            headers=_api_headers(),
            json={"exclude_paths": exclude_paths},
        )
        resp = client.get("/api/settings", headers=_api_headers())
        assert resp.status_code == 200
        assert resp.get_json().get("exclude_paths") == exclude_paths

    def test_save_settings_writes_plex_fields_into_media_servers(self, client):
        """Per-server Plex fields go into media_servers[0], not legacy keys.

        The Settings POST and Setup Wizard route plex_url /
        plex_token / plex_verify_ssl / plex_config_folder /
        selected_libraries / path_mappings / exclude_paths into the first
        Plex entry of ``media_servers``. The flat top-level keys should
        NOT be persisted alongside (avoids dual state).
        """
        from media_preview_generator.web.settings_manager import get_settings_manager

        client.post(
            "/api/settings",
            headers=_api_headers(),
            json={
                "plex_url": "http://plex.example:32400",
                "plex_token": "secret-token-123",
                "plex_verify_ssl": False,
                "plex_config_folder": "/srv/plex_data",
                "selected_libraries": ["1", "2"],
                "path_mappings": [{"plex_prefix": "/plex_data", "local_prefix": "/mnt/data", "webhook_prefixes": []}],
            },
        )

        sm = get_settings_manager()
        servers = sm.get("media_servers") or []
        assert len(servers) == 1
        plex = servers[0]
        assert plex["type"] == "plex"
        assert plex["url"] == "http://plex.example:32400"
        assert plex["auth"]["token"] == "secret-token-123"
        assert plex["verify_ssl"] is False
        assert plex["output"]["plex_config_folder"] == "/srv/plex_data"
        assert {lib["id"] for lib in plex["libraries"] if lib.get("enabled")} == {"1", "2"}
        assert plex["path_mappings"] == [
            {"plex_prefix": "/plex_data", "local_prefix": "/mnt/data", "webhook_prefixes": []}
        ]
        # Per-server fields must NOT be written as legacy top-level keys —
        # otherwise we'd have dual state and migrations get confused.
        raw = sm.get_all()
        assert "plex_url" not in raw
        assert "plex_token" not in raw
        assert "plex_config_folder" not in raw
        assert "selected_libraries" not in raw
        assert "path_mappings" not in raw

    def test_the_wizards_library_picks_are_saved_with_their_name_and_kind(self, client):
        """A Photo library ticked there stays on once its folders are read (``Library.enabled_as``)."""
        from media_preview_generator.web.settings_manager import get_settings_manager

        picks = [
            {"id": 1, "name": "Films", "type": "movie"},
            {"id": "2", "name": "Shows", "type": "show"},
            {"id": "5", "name": "Phone", "type": "photo"},
        ]
        plex = {"plex_url": "http://plex.example:32400", "plex_token": "secret-token-123"}
        response = client.post("/api/settings", headers=_api_headers(), json={**plex, "selected_libraries": picks})

        assert response.status_code == 200
        (server,) = get_settings_manager().get("media_servers")
        assert sorted(server["libraries"], key=lambda lib: lib["id"]) == [
            {"id": "1", "name": "Films", "remote_paths": [], "enabled": True, "kind": "movie"},
            {"id": "2", "name": "Shows", "remote_paths": [], "enabled": True, "kind": "episode"},
            {"id": "5", "name": "Phone", "remote_paths": [], "enabled": True, "kind": "photo"},
        ]
        assert sorted(client.get("/api/settings", headers=_api_headers()).get_json()["selected_libraries"]) == [
            "1",
            "2",
            "5",
        ]

        # Going back and picking others switches the saved ones and adds the new one.
        again = [picks[0], {"id": "7", "name": "Drone", "type": "photo"}]
        client.post("/api/settings", headers=_api_headers(), json={"selected_libraries": again})

        (server,) = get_settings_manager().get("media_servers")
        saved = {lib["id"]: (lib["name"], lib["kind"], lib["enabled"]) for lib in server["libraries"]}
        assert saved == {
            "1": ("Films", "movie", True),
            "2": ("Shows", "episode", False),
            "5": ("Phone", "photo", False),
            "7": ("Drone", "photo", True),
        }

    def test_picking_a_library_saved_without_its_kind_adds_the_kind(self, client):
        from media_preview_generator.web.settings_manager import get_settings_manager

        plex = {"plex_url": "http://plex.example:32400", "plex_token": "secret-token-123"}
        client.post("/api/settings", headers=_api_headers(), json={**plex, "selected_libraries": ["5"]})
        pick = {"id": "5", "name": "Phone", "type": "photo"}
        client.post("/api/settings", headers=_api_headers(), json={"selected_libraries": [pick]})

        (server,) = get_settings_manager().get("media_servers")
        assert [(lib["id"], lib["kind"], lib["enabled"]) for lib in server["libraries"]] == [("5", "photo", True)]

    def test_save_settings_preserves_existing_token_when_redacted(self, client):
        """POSTing token='****' (the placeholder GET returns) keeps the existing token."""
        from media_preview_generator.web.settings_manager import get_settings_manager

        # Set an initial token
        client.post(
            "/api/settings",
            headers=_api_headers(),
            json={"plex_url": "http://plex:32400", "plex_token": "real-token"},
        )
        # Re-save with the placeholder — token should NOT be wiped
        client.post(
            "/api/settings",
            headers=_api_headers(),
            json={"plex_token": "****", "plex_verify_ssl": True},
        )
        sm = get_settings_manager()
        plex = (sm.get("media_servers") or [{}])[0]
        assert plex["auth"]["token"] == "real-token"

    def test_save_settings_preserves_webhook_secret_when_redacted(self, client):
        """POSTing webhook_secret='****' (the placeholder GET returns) must not poison the secret.

        Without this guard, a UI that reads settings and re-saves them
        wholesale would silently overwrite the actual secret with the
        masked sentinel — turning '****' into a valid auth token.
        """
        from media_preview_generator.web.settings_manager import get_settings_manager

        sm = get_settings_manager()
        sm.set("webhook_secret", "real-secret-xyz")

        # POST '****' (what GET returns when secret is set)
        resp = client.post(
            "/api/settings",
            headers=_api_headers(),
            json={"webhook_secret": "****"},
        )
        assert resp.status_code == 200
        assert sm.get("webhook_secret") == "real-secret-xyz"

        # POST empty string also a no-op
        resp = client.post(
            "/api/settings",
            headers=_api_headers(),
            json={"webhook_secret": ""},
        )
        assert resp.status_code == 200
        assert sm.get("webhook_secret") == "real-secret-xyz"

        # POST a real new value still rotates
        resp = client.post(
            "/api/settings",
            headers=_api_headers(),
            json={"webhook_secret": "rotated-secret"},
        )
        assert resp.status_code == 200
        assert sm.get("webhook_secret") == "rotated-secret"

    def test_get_settings_projects_from_media_servers(self, client):
        """GET /api/settings returns plex_url derived from media_servers[0]."""
        from media_preview_generator.web.settings_manager import get_settings_manager

        sm = get_settings_manager()
        sm.update(
            {
                "media_servers": [
                    {
                        "id": "plex-default",
                        "type": "plex",
                        "name": "Plex",
                        "enabled": True,
                        "url": "http://from-media-servers:32400",
                        "auth": {"token": "abc"},
                        "verify_ssl": False,
                        "libraries": [{"id": "5", "name": "Movies", "enabled": True}],
                        "path_mappings": [],
                        "exclude_paths": [],
                        "output": {"plex_config_folder": "/x"},
                    }
                ],
            }
        )
        resp = client.get("/api/settings", headers=_api_headers())
        data = resp.get_json()
        assert data["plex_url"] == "http://from-media-servers:32400"
        assert data["plex_token"] == "****"
        assert data["plex_verify_ssl"] is False
        assert data["plex_config_folder"] == "/x"
        assert data["selected_libraries"] == ["5"]

    def test_get_settings_never_leaks_real_credentials_anywhere_in_response(self, client):
        """GET /api/settings must never echo a real credential value in
        any field of the response — masked sentinel only.

        Defense-in-depth contract: prior tests check ``plex_token`` and
        ``webhook_secret`` are masked individually. This test seeds the
        store with sentinel values that should NEVER appear in the wire
        response (e.g. ``"SECRET-TOKEN-DO-NOT-LEAK"``) and scans the
        full JSON payload for them. A regression that adds a new
        response field forwarding the raw token would be caught here
        even if no individual-field assertion was written for it.
        """
        from media_preview_generator.web.settings_manager import get_settings_manager

        sm = get_settings_manager()
        sentinels = {
            "plex_token": "SECRET-PLEX-TOKEN-DO-NOT-LEAK",
            "webhook_secret": "SECRET-WEBHOOK-DO-NOT-LEAK",
        }
        sm.update(
            {
                "media_servers": [
                    {
                        "id": "plex-default",
                        "type": "plex",
                        "name": "Plex",
                        "enabled": True,
                        "url": "http://plex:32400",
                        "auth": {"token": sentinels["plex_token"]},
                        "verify_ssl": True,
                        "libraries": [],
                        "path_mappings": [],
                        "exclude_paths": [],
                        "output": {"plex_config_folder": "/plex"},
                    }
                ],
                "webhook_secret": sentinels["webhook_secret"],
            }
        )

        resp = client.get("/api/settings", headers=_api_headers())
        assert resp.status_code == 200
        # Scan the raw bytes — robust against any nesting depth or
        # field name. If a future field forwards the secret in any form
        # (string, JSON-encoded, base64), the substring check still
        # catches the plaintext leak.
        body = resp.data
        for label, secret in sentinels.items():
            assert secret.encode() not in body, f"GET /api/settings leaked {label}: secret appeared in response body"

    def test_save_settings(self, client):
        # Pre-seed gpu_config so gpu_threads setter can distribute workers
        client.post(
            "/api/settings",
            headers=_api_headers(),
            json={
                "gpu_config": [
                    {
                        "device": "/dev/gpu0",
                        "name": "GPU 0",
                        "type": "vaapi",
                        "enabled": True,
                        "workers": 1,
                        "ffmpeg_threads": 2,
                    },
                ]
            },
        )
        resp = client.post(
            "/api/settings",
            headers=_api_headers(),
            json={
                "gpu_threads": 2,
                "cpu_threads": 4,
                "plex_verify_ssl": False,
            },
        )
        assert resp.status_code == 200
        assert resp.get_json()["success"] is True

        # Verify setting persisted
        resp2 = client.get("/api/settings", headers=_api_headers())
        data = resp2.get_json()
        assert data["gpu_threads"] == 2
        assert data["cpu_threads"] == 4
        assert data["plex_verify_ssl"] is False

    def test_save_settings_ignores_unknown_fields(self, client):
        # The route must silently drop unrecognised keys (forward-compat
        # against future UI fields) — but the previous test only asserted
        # 200, which is bug-blind to a regression that PERSISTED the
        # unknown field into settings.json (creating dual-state pollution).
        resp = client.post(
            "/api/settings",
            headers=_api_headers(),
            json={
                "unknown_field": "ignored",
                "plex_verify_ssl": False,
            },
        )
        assert resp.status_code == 200

        # GET back and assert the unknown field never lands in the response.
        get_resp = client.get("/api/settings", headers=_api_headers())
        assert get_resp.status_code == 200
        body = get_resp.get_json()
        assert "unknown_field" not in body, f"unknown field leaked into settings: {body!r}"
        # Sanity: the legitimate fields DID persist.
        assert body["plex_verify_ssl"] is False

    def test_save_settings_warns_zero_cpu_and_zero_gpu(self, client):
        """Saving with both CPU and GPU workers at zero succeeds with a warning."""
        resp = client.post(
            "/api/settings",
            headers=_api_headers(),
            json={
                "cpu_threads": 0,
                "gpu_config": [
                    {
                        "device": "/dev/dri/renderD128",
                        "name": "Test GPU",
                        "type": "vaapi",
                        "enabled": True,
                        "workers": 0,
                        "ffmpeg_threads": 2,
                    },
                ],
            },
        )
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["success"] is True
        assert "warning" in data
        assert "wait" in data["warning"].lower()

    def test_save_gpu_config_validates_list(self, client):
        """gpu_config must be a list; non-list values are rejected."""
        resp = client.post(
            "/api/settings",
            headers=_api_headers(),
            json={"gpu_config": "not_a_list"},
        )
        assert resp.status_code == 400
        # Pin the error reason — bare 400 collides with other settings
        # validators that return 400 for unrelated reasons.
        assert "gpu_config must be a list" in resp.get_json()["error"]

    def test_save_gpu_config_filters_invalid_entries(self, client):
        """gpu_config entries without device key are filtered out."""
        resp = client.post(
            "/api/settings",
            headers=_api_headers(),
            json={
                "gpu_config": [
                    {
                        "device": "cuda",
                        "name": "GPU",
                        "type": "nvidia",
                        "enabled": True,
                        "workers": 1,
                        "ffmpeg_threads": 2,
                    },
                    {"name": "no_device"},
                    "string_entry",
                    None,
                ],
            },
        )
        assert resp.status_code == 200
        get_resp = client.get("/api/settings", headers=_api_headers())
        saved = get_resp.get_json()["gpu_config"]
        assert len(saved) == 1
        assert saved[0]["device"] == "cuda"

    def test_save_log_settings(self, client):
        """Test that log_level, log_rotation_size, log_retention_count are persisted.

        Save-without-readback is the documented anti-pattern that hid the
        a dispatcher bug for months — assert the GET round-trip matches
        the POSTed values, not just that the POST returned ``success=True``.
        """
        resp = client.post(
            "/api/settings",
            headers=_api_headers(),
            json={
                "log_level": "DEBUG",
                "log_rotation_size": "5 MB",
                "log_retention_count": 4,
            },
        )
        assert resp.status_code == 200
        assert resp.get_json()["success"] is True

        # Round-trip: GET back and verify each value persisted.
        get_resp = client.get("/api/settings", headers=_api_headers())
        assert get_resp.status_code == 200
        body = get_resp.get_json()
        assert body["log_level"] == "DEBUG"
        assert body["log_rotation_size"] == "5 MB"
        assert body["log_retention_count"] == 4

    @patch("media_preview_generator.logging_config.setup_logging")
    def test_update_log_level(self, mock_setup_logging, client):
        """Test PUT /api/settings/log-level hot-reloads logging."""
        resp = client.put(
            "/api/settings/log-level",
            headers=_api_headers(),
            json={"log_level": "DEBUG"},
        )
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["success"] is True
        assert data["log_level"] == "DEBUG"
        mock_setup_logging.assert_called_once()

    def test_update_log_level_invalid(self, client):
        """Test invalid log level returns 400."""
        resp = client.put(
            "/api/settings/log-level",
            headers=_api_headers(),
            json={"log_level": "INVALID"},
        )
        assert resp.status_code == 400
        # Pin the validation reason — production returns the list of
        # valid levels in the message; a regression that 400s for an
        # unrelated reason (e.g. shape validation) would have passed.
        assert "Invalid log level" in resp.get_json()["error"]

    def test_get_settings_returns_webhook_retry_defaults(self, client):
        """GET /api/settings returns default webhook_retry_count and webhook_retry_delay."""
        resp = client.get("/api/settings", headers=_api_headers())
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["webhook_retry_count"] == 5
        assert data["webhook_retry_delay"] == 30

    def test_save_webhook_retry_settings(self, client):
        """POST /api/settings persists webhook_retry_count and webhook_retry_delay."""
        resp = client.post(
            "/api/settings",
            headers=_api_headers(),
            json={"webhook_retry_count": 5, "webhook_retry_delay": 60},
        )
        assert resp.status_code == 200
        assert resp.get_json()["success"] is True

        resp2 = client.get("/api/settings", headers=_api_headers())
        data = resp2.get_json()
        assert data["webhook_retry_count"] == 5
        assert data["webhook_retry_delay"] == 60

    def test_get_settings_defaults_incoming_priority_to_high(self, client):
        """Issue #285 — a fresh install must default to High.

        The whole point of the feature is that webhook/Recently Added
        work overtakes a full scan without the user configuring anything;
        a Normal default would ship the plumbing and none of the benefit.
        """
        resp = client.get("/api/settings", headers=_api_headers())
        assert resp.status_code == 200
        assert resp.get_json()["incoming_job_priority"] == 1

    @pytest.mark.parametrize(
        ("sent", "expected"),
        [
            (1, 1),
            (2, 2),
            (3, 3),
            ("high", 1),
            ("normal", 2),
            ("low", 3),
            ("HIGH", 1),
        ],
    )
    def test_save_incoming_priority_accepts_ints_and_labels(self, client, sent, expected):
        """Both wire forms round-trip, and both land as an int.

        The UI posts an int; a hand-written settings.json or a script is
        far more likely to use the label. Downstream readers (create_job,
        the gate) compare against ints, so normalisation has to happen
        here rather than at each call site.
        """
        resp = client.post(
            "/api/settings",
            headers=_api_headers(),
            json={"incoming_job_priority": sent},
        )
        assert resp.status_code == 200, resp.get_json()
        assert client.get("/api/settings", headers=_api_headers()).get_json()["incoming_job_priority"] == expected

    def test_loudness_nice_level_defaults_to_10(self, client):
        resp = client.get("/api/settings", headers=_api_headers())
        assert resp.get_json()["loudness_nice_level"] == 10

    @pytest.mark.parametrize("level", [0, 7, 19])
    def test_save_loudness_nice_level_round_trips(self, client, level):
        resp = client.post("/api/settings", headers=_api_headers(), json={"loudness_nice_level": level})
        assert resp.status_code == 200, resp.get_json()
        assert client.get("/api/settings", headers=_api_headers()).get_json()["loudness_nice_level"] == level

    @pytest.mark.parametrize("bad", [20, -1, "x"])
    def test_save_loudness_nice_level_rejects_out_of_range_or_non_numbers(self, client, bad):
        resp = client.post("/api/settings", headers=_api_headers(), json={"loudness_nice_level": bad})
        assert resp.status_code == 400, resp.get_json()
        assert "loudness_nice_level" in resp.get_json()["error"]
        assert client.get("/api/settings", headers=_api_headers()).get_json()["loudness_nice_level"] == 10

    @staticmethod
    def _two_routing_rules(monkeypatch) -> None:
        from media_preview_generator.jobs import routing

        def never(media_info):
            return None

        monkeypatch.setattr(
            routing,
            "RULES",
            (
                routing.Rule("av1", "AV1 on GPUs", "AV1 files need a GPU.", routing.NEEDS, False, never),
                routing.Rule("vc1", "VC-1 on GPUs", "VC-1 files need a GPU.", routing.NEEDS, False, never),
            ),
        )

    def test_every_routing_rule_starts_on_its_default(self, client):
        resp = client.get("/api/settings", headers=_api_headers())

        assert resp.get_json()["routing_rules"] == {"dolby_vision": True, "hdr": False}

    def test_save_routing_rules_round_trips_and_a_partial_post_keeps_the_other_rules(self, client, monkeypatch):
        from media_preview_generator.web.settings_manager import get_settings_manager

        self._two_routing_rules(monkeypatch)
        for posted, expected in (
            ({"av1": True}, {"av1": True, "vc1": False}),
            ({"vc1": True}, {"av1": True, "vc1": True}),
            ({"av1": False}, {"av1": False, "vc1": True}),
        ):
            resp = client.post("/api/settings", headers=_api_headers(), json={"routing_rules": posted})
            assert resp.status_code == 200, resp.get_json()
            assert get_settings_manager().get("routing_rules") == expected
            assert client.get("/api/settings", headers=_api_headers()).get_json()["routing_rules"] == expected

    @pytest.mark.parametrize("bad", [{"nope": True}, {"av1": "true"}, {"av1": 1}, {"av1": None}, "av1", ["av1"]])
    def test_save_routing_rules_rejects_unknown_rules_and_anything_but_booleans(self, client, monkeypatch, bad):
        self._two_routing_rules(monkeypatch)

        resp = client.post("/api/settings", headers=_api_headers(), json={"routing_rules": bad})

        assert resp.status_code == 400, resp.get_json()
        assert "routing_rules" in resp.get_json()["error"]
        assert client.get("/api/settings", headers=_api_headers()).get_json()["routing_rules"] == {
            "av1": False,
            "vc1": False,
        }

    def test_a_hand_edited_non_boolean_or_a_rule_since_removed_reads_as_off(self, client, monkeypatch):
        from media_preview_generator.web.settings_manager import get_settings_manager

        self._two_routing_rules(monkeypatch)
        get_settings_manager().set("routing_rules", {"av1": "true", "gone": True})

        assert client.get("/api/settings", headers=_api_headers()).get_json()["routing_rules"] == {
            "av1": False,
            "vc1": False,
        }

    @pytest.mark.parametrize("bad", [0, 4, -1, "urgent", "", None, True, 1.5])
    def test_save_incoming_priority_rejects_unknown_values(self, client, bad):
        """Reject rather than silently coerce to Normal.

        ``True`` is in the list deliberately: ``True in {1: "high"}`` is
        True in Python, so a stray JSON ``true`` would validate as High
        unless bools are excluded explicitly.
        """
        resp = client.post(
            "/api/settings",
            headers=_api_headers(),
            json={"incoming_job_priority": bad},
        )
        assert resp.status_code == 400, f"{bad!r} must be rejected, got {resp.get_json()!r}"
        assert "incoming_job_priority" in resp.get_json()["error"]
        # And nothing was persisted — the default still stands.
        assert client.get("/api/settings", headers=_api_headers()).get_json()["incoming_job_priority"] == 1


# ---------------------------------------------------------------------------
# Job config / path_mappings (settings vs config_overrides)
# ---------------------------------------------------------------------------


@pytest.mark.real_job_async
class TestJobConfigPathMappings:
    """Test _start_job_async applies settings path_mappings and config_overrides correctly."""

    def test_start_job_applies_settings_path_mappings(self, client, tmp_path):
        """Settings-provided path_mappings are applied to config when starting a job."""
        settings_path_mappings = [
            {
                "plex_prefix": "/plex",
                "local_prefix": "/local",
                "webhook_prefixes": ["/webhook"],
            }
        ]
        client.post(
            "/api/settings",
            headers=_api_headers(),
            json={"path_mappings": settings_path_mappings},
        )

        captured_configs = []
        done = threading.Event()

        def capture_run_processing(config, *args, **kwargs):
            captured_configs.append(config)
            done.set()

        mock_config = MagicMock()
        mock_config.path_mappings = []
        mock_config.tmp_folder = str(tmp_path)
        mock_config.plex_url = "http://test"
        mock_config.plex_token = "token"

        with (
            patch(
                "media_preview_generator.jobs.orchestrator.run_processing",
                side_effect=capture_run_processing,
            ),
            patch("media_preview_generator.config.load_config", return_value=mock_config),
            patch(
                "media_preview_generator.processing.generator._verify_tmp_folder_health",
                return_value=(True, []),
            ),
            patch(
                "media_preview_generator.utils.setup_working_directory",
                return_value=str(tmp_path / "work"),
            ),
            patch("media_preview_generator.gpu.detect.detect_all_gpus", return_value=[]),
        ):
            resp = client.post("/api/jobs", headers=_api_headers(), json={})
            assert resp.status_code == 201
            assert done.wait(timeout=2.0), "run_processing was not called"
        assert len(captured_configs) == 1
        expected = normalize_path_mappings({"path_mappings": settings_path_mappings})
        assert captured_configs[0].path_mappings == expected

    def test_worker_callback_carries_the_cpu_fallback_state_to_the_workers_api(self, client, tmp_path):
        """Mid-job the Workers panel reads ``job_manager`` rows, not the dispatcher's
        dicts. Dropping the fallback fields there meant the browser first saw
        ``fallback_active`` after the job ended, when the title was already blank.
        """
        from media_preview_generator.web.jobs import get_job_manager

        other_job = get_job_manager().create_job(kind="loudness")
        get_job_manager().request_pause(other_job.id)
        seen: list[dict] = []
        done = threading.Event()

        def capture_run_processing(config, *args, **kwargs):
            kwargs["worker_callback"](
                [
                    {
                        "worker_id": 1,
                        "worker_type": "GPU",
                        "worker_name": "GPU Worker 1 (Test GPU)",
                        "status": "processing",
                        "job_id": other_job.id,
                        "current_file": "/media/AV1 Clip 3.mkv",
                        "current_title": "AV1 Clip 3 (2019)",
                        "fallback_active": True,
                        "fallback_reason": "GPU processing failed (exit code 255)",
                        "fallback_title": "AV1 Clip 3 (2019)",
                    }
                ]
            )
            seen.extend(w.to_dict() for w in get_job_manager().get_worker_statuses())
            done.set()

        mock_config = MagicMock()
        mock_config.path_mappings = []
        mock_config.tmp_folder = str(tmp_path)
        mock_config.plex_url = "http://test"
        mock_config.plex_token = "token"

        with (
            patch(
                "media_preview_generator.jobs.orchestrator.run_processing",
                side_effect=capture_run_processing,
            ),
            patch("media_preview_generator.config.load_config", return_value=mock_config),
            patch(
                "media_preview_generator.processing.generator._verify_tmp_folder_health",
                return_value=(True, []),
            ),
            patch(
                "media_preview_generator.utils.setup_working_directory",
                return_value=str(tmp_path / "work"),
            ),
            patch("media_preview_generator.gpu.detect.detect_all_gpus", return_value=[]),
        ):
            resp = client.post("/api/jobs", headers=_api_headers(), json={})
            assert resp.status_code == 201
            assert done.wait(timeout=2.0), "run_processing was not called"

        assert len(seen) == 1, seen
        assert seen[0]["worker_name"] == "GPU Worker 1 (Test GPU)"
        assert seen[0]["fallback_active"] is True
        assert seen[0]["fallback_reason"] == "GPU processing failed (exit code 255)"
        assert seen[0]["fallback_title"] == "AV1 Clip 3 (2019)"
        assert seen[0]["job_id"] == other_job.id
        assert seen[0]["job_kind"] == "loudness"
        assert seen[0]["current_file"] == "/media/AV1 Clip 3.mkv"
        assert seen[0]["job_paused"] is True
        assert seen[0]["paused"] is False

    def test_start_job_does_NOT_accept_path_mappings_override(self, client, tmp_path):
        """``path_mappings`` is a Settings-level concept, not a per-job override.

        Originally this test asserted that ``path_mappings`` posted via
        ``/api/jobs`` overrode Settings' path_mappings. That permissive
        surface is closed by the credential-stripping allow-list — see
        ``test_create_job_ignores_credential_overrides``. ``path_mappings``
        is now stripped along with credentials. Production callers that
        legitimately need per-server mappings configure them in Settings
        (Settings page → Path Mappings) which Config picks up through
        ``load_config()``.
        """
        settings_mappings = [
            {
                "plex_prefix": "/from_settings",
                "local_prefix": "/local",
                "webhook_prefixes": [],
            }
        ]
        client.post(
            "/api/settings",
            headers=_api_headers(),
            json={"path_mappings": settings_mappings},
        )

        with patch("media_preview_generator.web.routes.api_jobs._start_job_async") as mock_start:
            resp = client.post(
                "/api/jobs",
                headers=_api_headers(),
                json={
                    "library_name": "Movies",
                    "config": {
                        "path_mappings": [{"plex_prefix": "/evil", "local_prefix": "/exfil"}],
                    },
                },
            )
        assert resp.status_code == 201
        mock_start.assert_called_once()
        overrides = mock_start.call_args[0][1]
        assert "path_mappings" not in overrides, (
            f"path_mappings leaked through /api/jobs override surface — settings is the only source. overrides={overrides!r}"
        )

    def test_create_job_does_NOT_accept_webhook_paths_override(self, client):
        """``webhook_paths`` is a webhook-only field, not a /api/jobs override.

        Production webhook jobs are created by ``create_vendor_webhook_job``
        / ``_execute_webhook_job`` which call ``_start_job_async`` directly
        with a pre-validated path list. Manual file-list jobs use
        ``/api/jobs/manual`` (which validates paths against MEDIA_ROOT).
        Neither flow goes through ``/api/jobs`` with a config-block
        ``webhook_paths`` field — accepting it there bypasses path
        validation and lets a caller trigger processing of arbitrary
        files. Audit fix — assert it's stripped.
        """
        with patch("media_preview_generator.web.routes.api_jobs._start_job_async") as mock_start:
            resp = client.post(
                "/api/jobs",
                headers=_api_headers(),
                json={
                    "library_name": "Movies",
                    "config": {"webhook_paths": ["/etc/passwd", "/data/secrets/key.pem"]},
                },
            )
        assert resp.status_code == 201
        mock_start.assert_called_once()
        overrides = mock_start.call_args[0][1]
        assert "webhook_paths" not in overrides, (
            f"webhook_paths leaked through /api/jobs — use /api/jobs/manual or webhook routes. overrides={overrides!r}"
        )

    def test_start_job_library_ids_override_sets_plex_library_ids(self, client, tmp_path):
        """library_ids request field should filter by Plex section IDs."""
        captured_configs = []
        done = threading.Event()

        def capture_run_processing(config, *args, **kwargs):
            captured_configs.append(config)
            done.set()

        mock_config = MagicMock()
        mock_config.path_mappings = []
        mock_config.tmp_folder = str(tmp_path)
        mock_config.plex_url = "http://test"
        mock_config.plex_token = "token"
        mock_config.plex_library_ids = None
        mock_config.plex_libraries = []

        with (
            patch(
                "media_preview_generator.jobs.orchestrator.run_processing",
                side_effect=capture_run_processing,
            ),
            patch("media_preview_generator.config.load_config", return_value=mock_config),
            patch(
                "media_preview_generator.processing.generator._verify_tmp_folder_health",
                return_value=(True, []),
            ),
            patch(
                "media_preview_generator.utils.setup_working_directory",
                return_value=str(tmp_path / "work"),
            ),
            patch("media_preview_generator.gpu.detect.detect_all_gpus", return_value=[]),
        ):
            resp = client.post(
                "/api/jobs",
                headers=_api_headers(),
                json={"library_ids": ["1", "2"]},
            )
            assert resp.status_code == 201
            assert done.wait(timeout=2.0), "run_processing was not called"
        assert len(captured_configs) == 1
        cfg = captured_configs[0]
        assert cfg.plex_library_ids == ["1", "2"]
        assert cfg.plex_libraries == []

    def test_start_job_libraries_override_sets_library_ids_by_server(self, client, tmp_path):
        """A multi-server job's ``libraries`` pairs reach the Config grouped per server, with no Plex id filter."""
        captured_configs = []
        done = threading.Event()

        def capture_run_processing(config, *args, **kwargs):
            captured_configs.append(config)
            done.set()

        mock_config = MagicMock()
        mock_config.path_mappings = []
        mock_config.tmp_folder = str(tmp_path)
        mock_config.plex_url = "http://test"
        mock_config.plex_token = "token"
        mock_config.plex_library_ids = None
        mock_config.plex_libraries = []

        from media_preview_generator.web.settings_manager import get_settings_manager

        get_settings_manager().set(
            "media_servers",
            [
                {"id": sid, "type": "plex", "name": sid, "enabled": True, "url": "http://x", "auth": {"token": "t"}}
                for sid in ("plex-1", "plex-2")
            ],
        )
        pairs = [
            {"server_id": "plex-1", "library_id": "1"},
            {"server_id": "plex-2", "library_id": "f1"},
            {"server_id": "plex-2", "library_id": "f2"},
        ]
        with (
            patch("media_preview_generator.jobs.orchestrator.run_processing", side_effect=capture_run_processing),
            patch("media_preview_generator.config.load_config", return_value=mock_config),
            patch(
                "media_preview_generator.processing.generator._verify_tmp_folder_health",
                return_value=(True, []),
            ),
            patch("media_preview_generator.utils.setup_working_directory", return_value=str(tmp_path / "work")),
            patch("media_preview_generator.gpu.detect.detect_all_gpus", return_value=[]),
        ):
            resp = client.post("/api/jobs", headers=_api_headers(), json={"libraries": pairs})
            assert resp.status_code == 201
            assert done.wait(timeout=2.0), "run_processing was not called"
        cfg = captured_configs[0]
        assert cfg.library_ids_by_server == {"plex-1": ["1"], "plex-2": ["f1", "f2"]}
        assert cfg.plex_library_ids is None

    def test_run_processing_returning_none_marks_job_failed(self, client, tmp_path):
        """When orchestrator returns None (e.g. ConnectionError to Plex), the
        job must land as FAILED with an actionable error — not silently as
        a green 'completed' that masks the upstream outage."""
        done = threading.Event()

        def boom(*args, **kwargs):
            done.set()
            return None  # mirrors run_processing's ConnectionError path

        mock_config = MagicMock()
        mock_config.path_mappings = []
        mock_config.tmp_folder = str(tmp_path)
        mock_config.plex_url = "http://test"
        mock_config.plex_token = "token"
        mock_config.working_tmp_folder = str(tmp_path / "work")

        with (
            patch(
                "media_preview_generator.jobs.orchestrator.run_processing",
                side_effect=boom,
            ),
            patch("media_preview_generator.config.load_config", return_value=mock_config),
            patch(
                "media_preview_generator.processing.generator._verify_tmp_folder_health",
                return_value=(True, []),
            ),
            patch(
                "media_preview_generator.utils.setup_working_directory",
                return_value=str(tmp_path / "work"),
            ),
            patch("media_preview_generator.gpu.detect.detect_all_gpus", return_value=[]),
        ):
            resp = client.post("/api/jobs", headers=_api_headers(), json={})
            assert resp.status_code == 201
            job_id = resp.get_json()["id"]
            assert done.wait(timeout=2.0), "run_processing was not called"
            # Allow job_runner's post-call code to update job state.
            for _ in range(20):
                state = client.get(f"/api/jobs/{job_id}", headers=_api_headers()).get_json()
                if state["status"] in ("failed", "completed"):
                    break
                time.sleep(0.05)

        assert state["status"] == "failed", state
        assert "stopped before it processed any file" in (state.get("error") or "").lower()

    def test_start_job_selected_libraries_ids_map_to_id_scope(self, client, tmp_path):
        """selected_libraries values that are IDs should populate plex_library_ids."""
        captured_configs = []
        done = threading.Event()

        def capture_run_processing(config, *args, **kwargs):
            captured_configs.append(config)
            done.set()

        mock_config = MagicMock()
        mock_config.path_mappings = []
        mock_config.tmp_folder = str(tmp_path)
        mock_config.plex_url = "http://test"
        mock_config.plex_token = "token"
        mock_config.plex_library_ids = None
        mock_config.plex_libraries = []

        with (
            patch(
                "media_preview_generator.jobs.orchestrator.run_processing",
                side_effect=capture_run_processing,
            ),
            patch("media_preview_generator.config.load_config", return_value=mock_config),
            patch(
                "media_preview_generator.processing.generator._verify_tmp_folder_health",
                return_value=(True, []),
            ),
            patch(
                "media_preview_generator.utils.setup_working_directory",
                return_value=str(tmp_path / "work"),
            ),
            patch("media_preview_generator.gpu.detect.detect_all_gpus", return_value=[]),
        ):
            resp = client.post(
                "/api/jobs",
                headers=_api_headers(),
                json={"library_names": ["1", "2"]},
            )
            assert resp.status_code == 201
            assert done.wait(timeout=2.0), "run_processing was not called"
        assert len(captured_configs) == 1
        cfg = captured_configs[0]
        assert cfg.plex_library_ids == ["1", "2"]
        assert cfg.plex_libraries == []


# ---------------------------------------------------------------------------
# Setup Wizard API
# ---------------------------------------------------------------------------


class TestSetupWizardAPI:
    """Test /api/setup/* endpoints."""

    def test_get_setup_status_no_auth(self, client):
        """Setup status should be accessible without auth + carry typed values.

        Audit fix — original asserted only key presence ("configured" in data,
        "setup_complete" in data). A regression returning all-False or
        all-True garbage would have passed. Assert TYPES + values match
        the actual setup state.
        """
        resp = client.get("/api/setup/status")
        assert resp.status_code == 200
        data = resp.get_json()
        # Both fields must be present and typed bool, not strings/ints/None.
        assert isinstance(data.get("configured"), bool), (
            f"configured must be a bool, got {type(data.get('configured')).__name__}"
        )
        assert isinstance(data.get("setup_complete"), bool), (
            f"setup_complete must be a bool, got {type(data.get('setup_complete')).__name__}"
        )

    def test_get_setup_state(self, client):
        # Seed step=2 first so we can verify the GET surfaces the value
        # — key-presence alone never proved the route reads from storage.
        client.post(
            "/api/setup/state",
            headers=_api_headers(),
            json={"step": 2, "data": {"plex_url": "http://seeded:32400"}},
        )
        resp = client.get("/api/setup/state", headers=_api_headers())
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["step"] == 2
        # Also pin the data shape — it must always be a dict, not None.
        assert isinstance(data.get("data"), dict)
        assert data["data"].get("plex_url") == "http://seeded:32400"

    def test_save_setup_state(self, client):
        resp = client.post(
            "/api/setup/state",
            headers=_api_headers(),
            json={"step": 2, "data": {"plex_url": "http://plex:32400"}},
        )
        assert resp.status_code == 200
        assert resp.get_json()["success"] is True

        # Verify persistence
        resp2 = client.get("/api/setup/state", headers=_api_headers())
        assert resp2.get_json()["step"] == 2

    def test_setup_state_save_and_load_path_mappings(self, client):
        """Setup wizard state persists path_mappings in step data."""
        path_mappings = [
            {
                "plex_prefix": "/plex",
                "local_prefix": "/local",
                "webhook_prefixes": ["/webhook"],
            }
        ]
        resp = client.post(
            "/api/setup/state",
            headers=_api_headers(),
            json={"step": 3, "data": {"path_mappings": path_mappings}},
        )
        assert resp.status_code == 200
        assert resp.get_json()["success"] is True

        resp2 = client.get("/api/setup/state", headers=_api_headers())
        assert resp2.status_code == 200
        state = resp2.get_json()
        assert state["step"] == 3
        assert state.get("data", {}).get("path_mappings") == path_mappings

    def test_complete_setup(self, client):
        from media_preview_generator.web.settings_manager import get_settings_manager

        sm = get_settings_manager()
        # Fixture pre-marks setup complete; clear it so we can assert the
        # endpoint actually flips it (not just returns success while the
        # underlying state stays whatever it was).
        sm.set("setup_complete", False)
        assert sm.is_setup_complete() is False

        resp = client.post("/api/setup/complete", headers=_api_headers())
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["success"] is True
        assert data["redirect"] == "/"
        assert sm.is_setup_complete() is True

    def test_set_setup_token_mismatch(self, client):
        resp = client.post(
            "/api/setup/set-token",
            headers=_api_headers(),
            json={"token": "new-token-1234", "confirm_token": "different"},
        )
        assert resp.status_code == 400
        assert "match" in resp.get_json()["error"].lower()

    def test_set_setup_token_too_short(self, client, monkeypatch):
        # The fixture sets WEB_AUTH_TOKEN, so the env-control gate would
        # otherwise short-circuit with a different error. Bypass it so
        # we exercise the real length-validation branch.
        monkeypatch.setattr(
            "media_preview_generator.web.auth.is_token_env_controlled",
            lambda: False,
        )
        resp = client.post(
            "/api/setup/set-token",
            headers=_api_headers(),
            json={"token": "short", "confirm_token": "short"},
        )
        assert resp.status_code == 400
        # Pin the reason — bare 400 collides with the mismatch / env paths.
        assert "8 characters" in resp.get_json()["error"]


# ---------------------------------------------------------------------------
# Schedules API
# ---------------------------------------------------------------------------


class TestQuietHoursAPI:
    """/api/quiet-hours GET + POST (multi-window)."""

    def test_get_returns_default_when_unset(self, client):
        resp = client.get("/api/quiet-hours", headers=_api_headers())
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["enabled"] is False
        assert body["windows"] == []
        # With no windows configured the dashboard badge MUST report False
        # (key-presence let a regression returning True here pass — the
        # badge would mis-render as "in quiet window" while no window was
        # actually defined).
        assert body["currently_in_quiet_window"] is False

    def test_post_legacy_single_window_body_still_accepted(self, client):
        # Backwards-compat: older front-ends posting {start, end} at the
        # top level get migrated server-side to a single all-week window.
        resp = client.post(
            "/api/quiet-hours",
            headers=_api_headers(),
            json={"enabled": True, "start": "08:00", "end": "01:00"},
        )
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["enabled"] is True
        assert len(body["windows"]) == 1
        assert body["windows"][0]["start"] == "08:00"
        assert body["windows"][0]["end"] == "01:00"
        assert len(body["windows"][0]["days"]) == 7

        get = client.get("/api/quiet-hours", headers=_api_headers()).get_json()
        assert get["enabled"] is True
        assert len(get["windows"]) == 1

    def test_post_multi_window_persists_and_round_trips(self, client):
        body = {
            "enabled": True,
            "windows": [
                {"start": "08:00", "end": "17:00", "days": ["mon", "tue", "wed", "thu", "fri"]},
                {"start": "22:00", "end": "06:00", "days": ["sat", "sun"]},
            ],
        }
        resp = client.post("/api/quiet-hours", headers=_api_headers(), json=body)
        assert resp.status_code == 200
        out = resp.get_json()
        assert len(out["windows"]) == 2
        assert out["windows"][0]["days"] == ["mon", "tue", "wed", "thu", "fri"]
        assert out["windows"][1]["days"] == ["sat", "sun"]

        get = client.get("/api/quiet-hours", headers=_api_headers()).get_json()
        assert len(get["windows"]) == 2
        assert get["windows"][1]["start"] == "22:00"

    def test_post_invalid_window_time_returns_400(self, client):
        resp = client.post(
            "/api/quiet-hours",
            headers=_api_headers(),
            json={"enabled": True, "windows": [{"start": "25:00", "end": "01:00"}]},
        )
        assert resp.status_code == 400
        assert "Window #1" in resp.get_json().get("error", "")

    def test_post_invalid_day_name_returns_400(self, client):
        resp = client.post(
            "/api/quiet-hours",
            headers=_api_headers(),
            json={
                "enabled": True,
                "windows": [{"start": "08:00", "end": "17:00", "days": ["mon", "moonday"]}],
            },
        )
        assert resp.status_code == 400
        assert "moonday" in resp.get_json().get("error", "")

    def test_post_legacy_invalid_start_time_returns_400(self, client):
        resp = client.post(
            "/api/quiet-hours",
            headers=_api_headers(),
            json={"enabled": True, "start": "25:00", "end": "01:00"},
        )
        assert resp.status_code == 400
        # Pin error substring — legacy single-window POSTs route through
        # the same validator as the multi-window form, so the response
        # uses the "Window #1: ..." prefix.
        assert "Window #1" in resp.get_json().get("error", "")


class TestSchedulesAPI:
    """Test /api/schedules/* endpoints."""

    def test_get_schedules_empty(self, client):
        resp = client.get("/api/schedules", headers=_api_headers())
        assert resp.status_code == 200
        assert resp.get_json()["schedules"] == []

    def test_create_schedule_missing_name(self, client):
        resp = client.post(
            "/api/schedules",
            headers=_api_headers(),
            json={"cron_expression": "0 */6 * * *"},
        )
        assert resp.status_code == 400
        # Pin reason — bare 400 collides with the missing-trigger branch.
        assert "Name is required" in resp.get_json()["error"]

    def test_create_schedule_missing_trigger(self, client):
        resp = client.post("/api/schedules", headers=_api_headers(), json={"name": "Test"})
        assert resp.status_code == 400
        # Pin reason — both validators 400, so without this assert a
        # regression that always fired the name validator would pass.
        body = resp.get_json()
        assert "cron_expression" in body["error"] or "interval_minutes" in body["error"]

    def test_update_schedule_invalid_cron_returns_400(self, client):
        """PUT /api/schedules/<id> with malformed cron must surface 400, not 500.

        Regression: APScheduler's CronTrigger.from_crontab raises ValueError
        on bad cron syntax, which previously bubbled to the framework's
        generic 500. Schedule updates must mirror create_schedule's contract
        so the UI can show an inline error instead of a stack trace.
        """
        # Create a valid schedule first
        create_resp = client.post(
            "/api/schedules",
            headers=_api_headers(),
            json={"name": "valid", "cron_expression": "0 3 * * *"},
        )
        assert create_resp.status_code == 201
        schedule_id = create_resp.get_json()["id"]

        # Update with malformed cron — must return 400, not 500
        bad = client.put(
            f"/api/schedules/{schedule_id}",
            headers=_api_headers(),
            json={"cron_expression": "not a cron"},
        )
        assert bad.status_code == 400
        assert "error" in bad.get_json()

    @pytest.mark.parametrize(
        "libraries",
        [
            "plex-1:1",
            [{"server_id": "plex-1"}],
            [{"server_id": "", "library_id": "1"}],
            [{"server_id": 1, "library_id": "1"}],
            ["x"],
        ],
    )
    def test_schedule_libraries_must_be_server_library_pairs(self, client, libraries):
        resp = client.post(
            "/api/schedules",
            headers=_api_headers(),
            json={"name": "bad", "cron_expression": "0 3 * * *", "config": {"libraries": libraries}},
        )

        assert resp.status_code == 400
        assert "libraries must be a list of {server_id, library_id}" in resp.get_json()["error"]

    def test_schedule_keeps_exact_library_picks_and_a_put_without_them_drops_them(self, client):
        pairs = [{"server_id": "plex-1", "library_id": "1"}, {"server_id": "jf-1", "library_id": "1"}]
        created = client.post(
            "/api/schedules",
            headers=_api_headers(),
            json={"name": "two", "cron_expression": "0 3 * * *", "config": {"libraries": pairs}},
        )
        assert created.status_code == 201
        assert created.get_json()["config"]["libraries"] == pairs

        updated = client.put(
            f"/api/schedules/{created.get_json()['id']}",
            headers=_api_headers(),
            json={"config": {"job_kinds": ["previews"]}, "server_id": ""},
        )

        assert updated.status_code == 200
        assert "libraries" not in updated.get_json()["config"]
        assert updated.get_json()["server_id"] is None


# ---------------------------------------------------------------------------
# System API
# ---------------------------------------------------------------------------


class TestSystemAPI:
    """Test /api/system/* endpoints."""

    @pytest.mark.parametrize("kind", ["previews", "intro_credits", "loudness"])
    def test_pending_status_matches_visible_stats_with_retry_children(self, client, kind):
        """Retry attempts belong to their visible head, while active work still appears in system status."""
        from media_preview_generator.web.jobs import get_job_manager

        manager = get_job_manager()
        manager.create_job(kind=kind)
        head = manager.create_job(kind=kind, config={"is_retry": True, "is_retry_chain": True})
        manager.create_job(kind=kind, config={"is_retry": True, "parent_job_id": head.id})
        manager.create_job(kind=kind, config={"is_retry_attempt": True, "parent_chain_id": head.id})
        running = manager.create_job(kind=kind, config={"is_retry": True, "parent_job_id": head.id})
        manager.start_job(running.id)

        with patch("media_preview_generator.gpu.detect.detect_all_gpus", return_value=[]):
            response = client.get("/api/system/status", headers=_api_headers())
        stats = client.get("/api/jobs/stats", headers=_api_headers())

        assert response.status_code == stats.status_code == 200
        assert response.get_json()["pending_jobs"] == stats.get_json()["pending"] == 2
        assert response.get_json()["running_job"]["id"] == running.id

    def test_get_system_status(self, client):
        with patch("media_preview_generator.gpu.detect.detect_all_gpus", return_value=[]):
            resp = client.get("/api/system/status", headers=_api_headers())
        assert resp.status_code == 200
        data = resp.get_json()
        # Empty GPU list flows through unchanged; running_job + pending_jobs
        # populated from the (empty) job manager so the dashboard renders 0/none.
        assert data["gpus"] == []
        assert data["gpu_stats"] == []
        assert data["running_job"] is None
        assert data["pending_jobs"] == 0

    def test_get_config(self, client):
        from media_preview_generator.web.settings_manager import get_settings_manager

        sm = get_settings_manager()
        sm.set("plex_url", "http://plex.example:32400")
        sm.set("plex_token", "secret-tok")
        sm.set("plex_config_folder", "/config/plex")
        sm.set("plex_verify_ssl", False)

        with patch("media_preview_generator.config.load_config", return_value=None):
            resp = client.get("/api/system/config", headers=_api_headers())
        assert resp.status_code == 200
        data = resp.get_json()
        # Endpoint must echo settings + mask the token; key presence alone
        # would let a regression that returns "" for everything pass silently.
        assert data["plex_url"] == "http://plex.example:32400"
        assert data["plex_token"] == "****"
        assert data["plex_config_folder"] == "/config/plex"
        assert data["plex_verify_ssl"] is False
        assert isinstance(data["gpu_threads"], int)
        assert isinstance(data["cpu_threads"], int)
        assert "config_error" in data

    @pytest.mark.parametrize("on_node", [True, False], ids=["on-a-node", "none-anywhere"])
    def test_the_no_workers_warning_counts_workers_on_nodes(self, client, on_node):
        from types import SimpleNamespace

        from media_preview_generator.web.settings_manager import get_settings_manager

        member = {"id": "g", "resource": "gpu", "device": "cuda:0", "count": 2, "node": "nuc1"}
        group = {
            "id": "n",
            "name": "NUC",
            "enabled": True,
            "availability": {"mode": "always", "windows": []},
            "members": [{**member, "job_types": ["previews"]}],
        }
        node = {"id": "nuc1", "node_uid": None, "name": "NUC", "url": "http://nuc:9494", "key": "k", "enabled": True,
                "path_mappings": [], "added_at": "2026-10-15T00:00:00+00:00"}  # fmt: skip
        get_settings_manager().apply_changes(updates={"nodes": [node], "worker_groups": [group] if on_node else []})
        # What load_config() returns for that setup: this app's own totals are 0.
        loaded = SimpleNamespace(
            plex_url="http://plex:32400", plex_token="t", plex_config_folder="/plex", plex_verify_ssl=True,
            plex_local_videos_path_mapping="", plex_videos_path_mapping="", plex_bif_frame_interval=5,
            thumbnail_quality=4, regenerate_thumbnails=False, gpu_config=[], gpu_threads=0, cpu_threads=0,
            ffmpeg_threads=2, log_level="INFO",
        )  # fmt: skip

        with patch("media_preview_generator.config.get_cached_config", return_value=loaded):
            body = client.get("/api/system/config", headers=_api_headers()).get_json()

        assert "error" not in body
        assert ("config_warning" in body) is not on_node

    def test_media_servers_status_empty_when_unconfigured(self, client):
        from media_preview_generator.web.routes import api_system as _api_system

        with _api_system._media_server_status_lock:
            _api_system._media_server_status_cache["result"] = None
            _api_system._media_server_status_cache["fetched_at"] = 0.0

        with patch("media_preview_generator.web.settings_manager.get_settings_manager") as mock_get_sm:
            sm = MagicMock()
            sm.get.return_value = []
            mock_get_sm.return_value = sm
            resp = client.get("/api/system/media-servers", headers=_api_headers())
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["servers"] == []
        assert body["cached"] is False
        assert body["ttl"] == 30

    def test_media_servers_status_summarises_each_entry(self, client):
        from media_preview_generator.web.routes import api_system as _api_system

        with _api_system._media_server_status_lock:
            _api_system._media_server_status_cache["result"] = None
            _api_system._media_server_status_cache["fetched_at"] = 0.0

        entries = [
            {
                "id": "p1",
                "name": "Home Plex",
                "type": "plex",
                "url": "http://plex:32400",
                "enabled": True,
                "auth": {"method": "token", "token": "abc"},
            },
            {
                "id": "e1",
                "name": "Living Room Emby",
                "type": "emby",
                "url": "http://emby:8096",
                "enabled": False,
                "auth": {"method": "api_key", "api_key": "k"},
            },
        ]

        ok = MagicMock(ok=True, server_id="srv-uuid-1", error=None)
        live = MagicMock()
        live.test_connection.return_value = ok

        with (
            patch("media_preview_generator.web.settings_manager.get_settings_manager") as mock_get_sm,
            patch(
                "media_preview_generator.web.routes.api_servers._instantiate_for_probe",
                return_value=live,
            ),
        ):
            sm = MagicMock()
            sm.get.return_value = entries
            mock_get_sm.return_value = sm
            resp = client.get("/api/system/media-servers", headers=_api_headers())
        assert resp.status_code == 200
        body = resp.get_json()
        assert len(body["servers"]) == 2
        plex_row = next(s for s in body["servers"] if s["id"] == "p1")
        emby_row = next(s for s in body["servers"] if s["id"] == "e1")
        assert plex_row["status"] == "connected"
        assert plex_row["server_id"] == "srv-uuid-1"
        assert emby_row["status"] == "disabled"
        # Disabled servers don't get probed.
        live.test_connection.assert_called_once()

    def test_media_servers_status_uses_30s_cache(self, client):
        from media_preview_generator.web.routes import api_system as _api_system

        with _api_system._media_server_status_lock:
            _api_system._media_server_status_cache["result"] = [
                {"id": "p1", "status": "connected", "name": "X", "type": "plex"}
            ]
            _api_system._media_server_status_cache["fetched_at"] = time.time()

        try:
            resp = client.get("/api/system/media-servers", headers=_api_headers())
            body = resp.get_json()
            assert body["cached"] is True
            assert body["servers"][0]["id"] == "p1"
        finally:
            with _api_system._media_server_status_lock:
                _api_system._media_server_status_cache["result"] = None
                _api_system._media_server_status_cache["fetched_at"] = 0.0

    def test_media_servers_status_classifies_401_as_unauthorised(self, client):
        """ConnectionResult uses .message (not .error). The unauthorised
        classification used to read result.error which doesn't exist on the
        dataclass, so every auth failure was silently bucketed as
        'unreachable' — masking misconfig in the dashboard badge."""
        from media_preview_generator.servers import ConnectionResult
        from media_preview_generator.web.routes import api_system as _api_system

        with _api_system._media_server_status_lock:
            _api_system._media_server_status_cache["result"] = None
            _api_system._media_server_status_cache["fetched_at"] = 0.0

        live = MagicMock()
        live.test_connection.return_value = ConnectionResult(ok=False, message="HTTP 401 Unauthorized — token rejected")

        with (
            patch("media_preview_generator.web.settings_manager.get_settings_manager") as mock_get_sm,
            patch(
                "media_preview_generator.web.routes.api_servers._instantiate_for_probe",
                return_value=live,
            ),
        ):
            sm = MagicMock()
            sm.get.return_value = [
                {
                    "id": "e1",
                    "name": "Emby",
                    "type": "emby",
                    "url": "http://emby:8096",
                    "enabled": True,
                    "auth": {"method": "api_key", "api_key": "bad"},
                }
            ]
            mock_get_sm.return_value = sm
            resp = client.get("/api/system/media-servers", headers=_api_headers())
        body = resp.get_json()
        row = body["servers"][0]
        assert row["status"] == "unauthorised", row
        assert "401" in row["error"]


# ---------------------------------------------------------------------------
# Path Validation
# ---------------------------------------------------------------------------


class TestPathValidation:
    """Test /api/setup/validate-paths endpoint."""

    def test_validate_paths_empty(self, client):
        resp = client.post(
            "/api/setup/validate-paths",
            headers=_api_headers(),
            json={"plex_config_folder": ""},
        )
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["valid"] is False
        # Pin error reason — bare valid=False would fail for ANY reason
        # and the test would pass even if the route rejected for the
        # wrong cause (e.g. a coincidental sandbox failure).
        assert any("Plex config folder is required" in e for e in data["errors"]), data["errors"]

    def test_validate_paths_requires_auth_after_setup(self, client):
        """When setup is complete, validate_paths requires authentication."""
        resp = client.post(
            "/api/setup/validate-paths",
            headers={"Content-Type": "application/json"},
            json={"plex_config_folder": "/plex"},
        )
        assert resp.status_code == 401

    def test_validate_paths_path_mappings_new_format_local_not_found(self, client, tmp_path, monkeypatch):
        """New-format path_mappings: invalid local_prefix returns validation error."""
        (tmp_path / "Media" / "localhost").mkdir(parents=True)
        monkeypatch.setattr(
            "media_preview_generator.web.routes.api_settings.PLEX_DATA_ROOT",
            str(tmp_path),
        )
        resp = client.post(
            "/api/setup/validate-paths",
            headers=_api_headers(),
            json={
                "plex_config_folder": str(tmp_path),
                "path_mappings": [
                    {
                        "plex_prefix": "/plex",
                        "local_prefix": "/nonexistent_xyz_path_123",
                        "webhook_prefixes": [],
                    }
                ],
            },
        )
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["valid"] is False
        # MEDIA_ROOT defaults to "/" so the path is "inside" the sandbox;
        # the surfaced error is the existence check failing. Pin the
        # exact production string instead of the previous 3-way
        # disjunctive substring (which was bug-blind to a regression
        # that 200'd with a meaningless error label).
        joined = " ".join(data["errors"])
        assert "Row 1" in joined, joined
        assert "folder not found" in joined, joined
        # The user-supplied path must be visible in the error so it's
        # actionable in the UI.
        assert "/nonexistent_xyz_path_123" in joined, joined

    def test_validate_paths_path_mappings_null_byte_in_local(self, client, tmp_path, monkeypatch):
        """path_mappings row with null byte in local_prefix returns invalid path error."""
        (tmp_path / "Media" / "localhost").mkdir(parents=True)
        monkeypatch.setattr(
            "media_preview_generator.web.routes.api_settings.PLEX_DATA_ROOT",
            str(tmp_path),
        )
        resp = client.post(
            "/api/setup/validate-paths",
            headers=_api_headers(),
            json={
                "plex_config_folder": str(tmp_path),
                "path_mappings": [
                    {
                        "plex_prefix": "/p",
                        "local_prefix": "/local\x00evil",
                        "webhook_prefixes": [],
                    }
                ],
            },
        )
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["valid"] is False
        assert any("invalid path" in e for e in data["errors"])

    def test_validate_paths_legacy_plex_only_returns_error(self, client, tmp_path, monkeypatch):
        """Legacy: only plex_videos_path_mapping set returns Local Media Path required."""
        (tmp_path / "Media" / "localhost").mkdir(parents=True)
        monkeypatch.setattr(
            "media_preview_generator.web.routes.api_settings.PLEX_DATA_ROOT",
            str(tmp_path),
        )
        resp = client.post(
            "/api/setup/validate-paths",
            headers=_api_headers(),
            json={
                "plex_config_folder": str(tmp_path),
                "plex_videos_path_mapping": "/plex",
                "plex_local_videos_path_mapping": "",
            },
        )
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["valid"] is False
        assert any("Local Media Path is required" in e for e in data["errors"])

    def test_validate_paths_legacy_local_only_returns_error(self, client, tmp_path, monkeypatch):
        """Legacy: only plex_local_videos_path_mapping set returns Plex Media Path required."""
        (tmp_path / "Media" / "localhost").mkdir(parents=True)
        monkeypatch.setattr(
            "media_preview_generator.web.routes.api_settings.PLEX_DATA_ROOT",
            str(tmp_path),
        )
        resp = client.post(
            "/api/setup/validate-paths",
            headers=_api_headers(),
            json={
                "plex_config_folder": str(tmp_path),
                "plex_videos_path_mapping": "",
                "plex_local_videos_path_mapping": "/local",
            },
        )
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["valid"] is False
        assert any("Plex Media Path is required" in e for e in data["errors"])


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


# ---------------------------------------------------------------------------


# ---------------------------------------------------------------------------
# Schedule CRUD
# ---------------------------------------------------------------------------


class TestSchedulesCRUD:
    """Test schedule create, read, update, delete, enable, disable, run."""

    def test_create_schedule_cron(self, client):
        resp = client.post(
            "/api/schedules",
            headers=_api_headers(),
            json={"name": "Nightly", "cron_expression": "0 3 * * *"},
        )
        assert resp.status_code == 201
        data = resp.get_json()
        assert data["name"] == "Nightly"
        # Pin id is non-empty + the schedule actually appears in the list
        # — bare key-presence on "id" was bug-blind to id=None or "".
        assert isinstance(data["id"], str) and data["id"], data
        sched_id = data["id"]
        list_resp = client.get("/api/schedules", headers=_api_headers())
        assert list_resp.status_code == 200
        listed_ids = {s["id"] for s in list_resp.get_json()["schedules"]}
        assert sched_id in listed_ids, list_resp.get_json()

    def test_create_schedule_interval(self, client):
        resp = client.post(
            "/api/schedules",
            headers=_api_headers(),
            json={"name": "Every 6h", "interval_minutes": 360},
        )
        assert resp.status_code == 201
        # Pin response body — previously only status was checked, so a
        # regression returning {} or persisting nothing would have passed.
        body = resp.get_json()
        assert body["name"] == "Every 6h"
        assert body["id"]
        sched_id = body["id"]
        assert body["trigger_type"] == "interval"
        assert body["trigger_value"] == "360"

        # Confirm it really persisted by fetching it back.
        get_resp = client.get(f"/api/schedules/{sched_id}", headers=_api_headers())
        assert get_resp.status_code == 200
        got = get_resp.get_json()
        assert got["name"] == "Every 6h"
        assert got["trigger_type"] == "interval"
        assert got["trigger_value"] == "360"

    def test_get_specific_schedule(self, client):
        create_resp = client.post(
            "/api/schedules",
            headers=_api_headers(),
            json={"name": "Test", "cron_expression": "0 0 * * *"},
        )
        schedule_id = create_resp.get_json()["id"]
        resp = client.get(f"/api/schedules/{schedule_id}", headers=_api_headers())
        assert resp.status_code == 200
        assert resp.get_json()["id"] == schedule_id

    def test_get_nonexistent_schedule(self, client):
        resp = client.get("/api/schedules/nonexistent", headers=_api_headers())
        assert resp.status_code == 404

    def test_update_schedule(self, client):
        create_resp = client.post(
            "/api/schedules",
            headers=_api_headers(),
            json={"name": "Original", "cron_expression": "0 0 * * *"},
        )
        schedule_id = create_resp.get_json()["id"]
        resp = client.put(
            f"/api/schedules/{schedule_id}",
            headers=_api_headers(),
            json={"name": "Updated"},
        )
        assert resp.status_code == 200
        assert resp.get_json()["name"] == "Updated"

    def test_update_nonexistent_schedule(self, client):
        resp = client.put(
            "/api/schedules/nonexistent",
            headers=_api_headers(),
            json={"name": "Nope"},
        )
        assert resp.status_code == 404

    def test_create_schedule_without_priority_stores_no_pin(self, client):
        """Issue #285 — an unpinned schedule must persist as null, not 2.

        The recently-added dispatch path applies the global incoming
        priority only when the stored value is None; a schedule that
        silently records Normal can never inherit it.
        """
        resp = client.post(
            "/api/schedules",
            headers=_api_headers(),
            json={"name": "Unpinned", "cron_expression": "0 0 * * *"},
        )
        assert resp.status_code == 201
        assert resp.get_json()["priority"] is None

    def test_update_schedule_null_priority_clears_the_pin(self, client):
        """Switching the modal back to "Default (from Settings)" posts null
        and must actually unpin."""
        create_resp = client.post(
            "/api/schedules",
            headers=_api_headers(),
            json={"name": "Pinned", "cron_expression": "0 0 * * *", "priority": 1},
        )
        schedule_id = create_resp.get_json()["id"]
        assert create_resp.get_json()["priority"] == 1

        resp = client.put(
            f"/api/schedules/{schedule_id}",
            headers=_api_headers(),
            json={"name": "Pinned", "priority": None},
        )
        assert resp.status_code == 200
        assert resp.get_json()["priority"] is None
        assert client.get(f"/api/schedules/{schedule_id}", headers=_api_headers()).get_json()["priority"] is None

    def test_update_schedule_without_priority_key_keeps_the_pin(self, client):
        """A partial PUT (e.g. the enable/disable toggle) must not unpin.

        This is the other half of the null contract — if "absent" and
        "null" collapsed, every unrelated update would wipe the pin.
        """
        create_resp = client.post(
            "/api/schedules",
            headers=_api_headers(),
            json={"name": "Pinned", "cron_expression": "0 0 * * *", "priority": 3},
        )
        schedule_id = create_resp.get_json()["id"]

        resp = client.put(
            f"/api/schedules/{schedule_id}",
            headers=_api_headers(),
            json={"name": "Renamed"},
        )
        assert resp.status_code == 200
        assert resp.get_json()["priority"] == 3

    def test_delete_schedule(self, client):
        create_resp = client.post(
            "/api/schedules",
            headers=_api_headers(),
            json={"name": "ToDelete", "cron_expression": "0 0 * * *"},
        )
        schedule_id = create_resp.get_json()["id"]
        resp = client.delete(f"/api/schedules/{schedule_id}", headers=_api_headers())
        assert resp.status_code == 200
        assert resp.get_json()["success"] is True

    def test_delete_nonexistent_schedule(self, client):
        resp = client.delete("/api/schedules/nonexistent", headers=_api_headers())
        assert resp.status_code == 404

    def test_enable_schedule(self, client):
        create_resp = client.post(
            "/api/schedules",
            headers=_api_headers(),
            json={"name": "S", "cron_expression": "0 0 * * *", "enabled": False},
        )
        schedule_id = create_resp.get_json()["id"]
        resp = client.post(f"/api/schedules/{schedule_id}/enable", headers=_api_headers())
        assert resp.status_code == 200
        assert resp.get_json()["enabled"] is True

    def test_enable_nonexistent_schedule(self, client):
        resp = client.post("/api/schedules/nonexistent/enable", headers=_api_headers())
        assert resp.status_code == 404

    def test_disable_schedule(self, client):
        create_resp = client.post(
            "/api/schedules",
            headers=_api_headers(),
            json={"name": "S", "cron_expression": "0 0 * * *"},
        )
        schedule_id = create_resp.get_json()["id"]
        resp = client.post(f"/api/schedules/{schedule_id}/disable", headers=_api_headers())
        assert resp.status_code == 200
        assert resp.get_json()["enabled"] is False

    def test_disable_nonexistent_schedule(self, client):
        resp = client.post("/api/schedules/nonexistent/disable", headers=_api_headers())
        assert resp.status_code == 404

    @pytest.mark.real_job_async
    def test_run_now(self, client):
        create_resp = client.post(
            "/api/schedules",
            headers=_api_headers(),
            json={"name": "RunMe", "cron_expression": "0 0 * * *"},
        )
        schedule_id = create_resp.get_json()["id"]
        # Pre-state: schedule has never run yet.
        before = client.get(f"/api/schedules/{schedule_id}", headers=_api_headers()).get_json()
        assert before["last_run"] is None

        # Patch the run_job_callback at the boundary so the route reaches
        # ``execute_scheduled_job`` and we can verify it actually
        # dispatched (rather than no-opping with success=True).
        from media_preview_generator.web.scheduler import get_schedule_manager

        sm = get_schedule_manager()
        called: list[dict] = []

        def fake_run_job(**kwargs):
            called.append(kwargs)

        sm.run_job_callback = fake_run_job

        resp = client.post(f"/api/schedules/{schedule_id}/run", headers=_api_headers())
        assert resp.status_code == 200
        assert resp.get_json()["success"] is True

        # The route must have invoked the schedule's run_job_callback with
        # the expected schedule_id propagated as parent_schedule_id —
        # bare success=True was tautological because a no-op route
        # would have looked identical to a working one.
        assert len(called) == 1, called
        assert called[0]["parent_schedule_id"] == schedule_id

        # And schedule's last_run advanced.
        after = client.get(f"/api/schedules/{schedule_id}", headers=_api_headers()).get_json()
        assert after["last_run"] is not None, after

    def test_run_now_reports_paused_when_processing_is_paused(self, client):
        schedule_id = client.post(
            "/api/schedules", headers=_api_headers(), json={"name": "Held", "cron_expression": "0 0 * * *"}
        ).get_json()["id"]
        from media_preview_generator.web.scheduler import get_schedule_manager
        from media_preview_generator.web.settings_manager import get_settings_manager

        get_schedule_manager().run_job_callback = lambda **kwargs: None
        get_settings_manager().processing_paused = True

        body = client.post(f"/api/schedules/{schedule_id}/run", headers=_api_headers()).get_json()
        assert body == {"success": True, "paused": True}

    def test_run_now_nonexistent(self, client):
        resp = client.post("/api/schedules/nonexistent/run", headers=_api_headers())
        assert resp.status_code == 404


# ---------------------------------------------------------------------------
# Reprocess Job
# ---------------------------------------------------------------------------


class TestReprocessJob:
    """Test /api/jobs/<id>/reprocess endpoint."""

    @pytest.mark.parametrize("kind", ["previews", "intro_credits", "loudness"])
    @pytest.mark.parametrize("outcome", ["completed", "exhausted"])
    def test_explicit_head_rerun_dispatches_new_job_while_generic_resume_skips_head(self, client, kind, outcome):
        from media_preview_generator.markers import job_runner as marker_runner
        from media_preview_generator.web.jobs import get_job_manager
        from media_preview_generator.web.routes import job_runner as preview_runner
        from media_preview_generator.web.settings_manager import get_settings_manager

        jm = get_job_manager()
        get_settings_manager().processing_paused = False
        head = jm.create_job(kind=kind, config={"file_paths": ["/test/original.mkv"]})
        chain = dict(
            canonical_path="",
            basename="Original",
            attempt=1,
            max_attempts=3,
            next_run_at=None,
            wait_seconds=None,
            originating_job_id=head.id,
        )
        jm.upsert_retry_chain_job(**chain, outcome="scheduled")
        child = jm.create_job(kind=kind, config={"is_retry": True, "parent_job_id": head.id})
        assert jm.request_pause(child.id)
        with (
            patch.object(preview_runner, "threading") as previews,
            patch.object(marker_runner, "threading") as markers,
            patch.object(audio_runner, "threading") as loudness,
        ):
            preview_runner.resume_running_and_drain_pending()
            for runner in (previews, markers, loudness):
                runner.Thread.assert_not_called()
            jm.complete_job(child.id)
            jm.upsert_retry_chain_job(**chain, outcome=outcome)
            response = client.post(f"/api/jobs/{head.id}/reprocess", headers=_api_headers())
            assert response.status_code == 201
            new_id = response.get_json()["id"]
            new_job = jm.get_job(new_id)
            assert new_id != head.id
            assert new_job.kind == kind
            assert new_job.config["file_paths"] == ["/test/original.mkv"]
            assert "is_retry_chain" not in new_job.config
            expected = {"previews": previews, "intro_credits": markers, "loudness": loudness}[kind]
            expected.Thread.assert_called_once()
            expected.Thread.return_value.start.assert_called_once()
            for runner in (previews, markers, loudness):
                if runner is not expected:
                    runner.Thread.assert_not_called()
        preview_runner._inflight_jobs.discard(new_id)
        marker_runner._inflight_jobs.discard(new_id)
        audio_runner._inflight_jobs.discard(new_id)

    def test_reprocess_completed_job(self, client):
        from media_preview_generator.web.jobs import get_job_manager

        jm = get_job_manager()
        # Created the way the retry path creates a retry child (POST /api/jobs
        # only saves its allow-listed keys, so it can't seed these).
        job_id = jm.create_job(
            library_name="Movies",
            config={
                # Seed the per-firing retry markers a retry child
                # would carry. ``is_retry_chain`` and the rest of
                # the chain-head bookkeeping are set below via
                # ``upsert_retry_chain_job`` — production's only
                # path for writing them — so the test exercises
                # the same key set the bug exposed.
                "is_retry": True,
                "retry_attempt": 2,
                "max_retries": 3,
                "parent_job_id": "phantom-parent",
                "webhook_paths": ["/data/movie.mkv"],
            },
        ).id
        # Drive the job into the terminal chain-exhausted state through
        # the production API so the config carries every key
        # ``upsert_retry_chain_job`` writes — ``is_retry_chain``,
        # ``retry_chain_for``, ``retry_started_at``, ``retry_basename``,
        # ``retry_max_attempts``, ``last_outcome``. Bypassing this and
        # hand-seeding the keys was the original test's bug-blind spot.
        jm.upsert_retry_chain_job(
            canonical_path="/data/movie.mkv",
            basename="movie.mkv",
            attempt=3,
            max_attempts=3,
            next_run_at=None,
            wait_seconds=None,
            outcome="exhausted",
            originating_job_id=job_id,
            reason="Retry chain exhausted after 3 attempts",
        )

        with patch("media_preview_generator.web.routes.api_jobs._start_job_async"):
            resp = client.post(f"/api/jobs/{job_id}/reprocess", headers=_api_headers())
        assert resp.status_code == 201
        body = resp.get_json()
        new_id = body["id"]
        assert new_id != job_id

        # Audit fix — the whole point of the reprocess endpoint is the
        # config-cloning + retry-key-stripping. Bare id != old_id was
        # bug-blind to a regression that just emitted a fresh empty job.
        assert body["library_name"] == "Movies", body
        # Inspect the persisted new-job config — every chain-state key
        # written by ``upsert_retry_chain_job`` must be stripped so the
        # new run starts fresh. Asserting against the production
        # constant ``RETRY_STATE_CONFIG_KEYS`` (rather than a hand-typed
        # list) keeps the test and SUT pinned to the same source of
        # truth — adding a new chain-state key only requires updating
        # one place, and this test will automatically cover it.
        from media_preview_generator.web.jobs import RETRY_STATE_CONFIG_KEYS

        new_job = jm.get_job(new_id)
        assert new_job is not None
        for stripped_key in RETRY_STATE_CONFIG_KEYS:
            assert stripped_key not in new_job.config, (
                f"reprocess must strip {stripped_key!r}; left in {new_job.config!r}"
            )
        # And the non-retry config (webhook_paths) is preserved.
        assert new_job.config.get("webhook_paths") == ["/data/movie.mkv"]

    def test_reprocess_while_paused_resumes_and_drains_pending(self, client):
        """Reprocess clears the global pause (user's intent to run). Since pause
        now survives restarts, clearing it must drain the whole PENDING backlog
        (boot-revived jobs), not only the reprocessed one — so reprocess routes
        through the shared resume helper, not a bare single-job start."""
        from media_preview_generator.web.jobs import get_job_manager
        from media_preview_generator.web.settings_manager import get_settings_manager

        with patch("media_preview_generator.web.routes.api_jobs._start_job_async"):
            create_resp = client.post("/api/jobs", headers=_api_headers(), json={"library_name": "Movies"})
        job_id = create_resp.get_json()["id"]
        jm = get_job_manager()
        jm.complete_job(job_id)

        sm = get_settings_manager()
        sm.processing_paused = True
        try:
            with patch("media_preview_generator.web.routes.job_runner.resume_running_and_drain_pending") as mock_drain:
                resp = client.post(f"/api/jobs/{job_id}/reprocess", headers=_api_headers())
            assert resp.status_code == 201
            assert sm.processing_paused is False, "reprocess clears the global pause"
            mock_drain.assert_called_once_with()
        finally:
            sm.processing_paused = False

    def test_reprocess_of_chain_head_completes_normally(self, client):
        """Regression for issue #242: reprocess of a chain head must not hang.

        Reproduces the production symptom exactly: a chain-completed job
        is re-run, the new dispatch finds all outputs fresh (no retries
        needed), and ``complete_job`` fires. Pre-fix the inherited
        ``is_retry_chain=True`` routed this into the chain-active branch
        and the new job stayed RUNNING forever.
        """
        from media_preview_generator.web.jobs import JobStatus, get_job_manager

        with patch("media_preview_generator.web.routes.api_jobs._start_job_async"):
            create_resp = client.post(
                "/api/jobs",
                headers=_api_headers(),
                json={"library_name": "The Neighborhood", "config": {}},
            )
        old_id = create_resp.get_json()["id"]

        jm = get_job_manager()
        # Land the old job in the post-chain-exhaustion state through
        # the production API path (the only writer of ``is_retry_chain``).
        jm.upsert_retry_chain_job(
            canonical_path="",
            basename="The Neighborhood",
            attempt=3,
            max_attempts=3,
            next_run_at=None,
            wait_seconds=None,
            outcome="exhausted",
            originating_job_id=old_id,
            reason="Retry chain exhausted after 3 attempts",
        )

        with patch("media_preview_generator.web.routes.api_jobs._start_job_async"):
            resp = client.post(f"/api/jobs/{old_id}/reprocess", headers=_api_headers())
        assert resp.status_code == 201
        new_id = resp.get_json()["id"]

        # Simulate the new dispatch lifecycle: gate → RUNNING → all-fresh
        # → complete_job(). Pre-fix this last call no-ops and the job
        # never reaches COMPLETED.
        jm.start_job(new_id)
        jm.complete_job(new_id)

        new_job = jm.get_job(new_id)
        assert new_job is not None
        assert new_job.status == JobStatus.COMPLETED, (
            f"reprocess of a chain head must reach COMPLETED, got {new_job.status} "
            f"(inherited is_retry_chain → stuck-RUNNING bug, issue #242)"
        )

    @pytest.mark.parametrize("kind", ["previews", "intro_credits"])
    def test_reprocess_keeps_the_job_kind(self, client, kind):
        from media_preview_generator.web.jobs import get_job_manager

        jm = get_job_manager()
        job = jm.create_job(library_name="Movies", kind=kind)
        jm.complete_job(job.id)
        with patch("media_preview_generator.web.routes.api_jobs._start_job_async") as start:
            resp = client.post(f"/api/jobs/{job.id}/reprocess", headers=_api_headers())
        assert resp.status_code == 201
        new_id = resp.get_json()["id"]
        assert new_id != job.id
        assert resp.get_json()["kind"] == kind
        assert jm.get_job(new_id).kind == kind
        assert start.call_args.args[0] == new_id

    @pytest.mark.parametrize(
        "kept",
        [{"source": "sonarr", "follows_job_id": "prev-1"}, {"source": "season"}],
        ids=["webhook-follow-up", "season-job"],
    )
    def test_reprocess_of_a_sealed_intro_credits_follow_up_drops_the_seal(self, client, kept):
        from media_preview_generator.markers.job_runner import FILES_SEALED
        from media_preview_generator.web.jobs import get_job_manager

        jm = get_job_manager()
        config = {"file_paths": ["/data/tv/S01E01.mkv"], **kept, FILES_SEALED: True}
        job = jm.create_job(library_name="Intro & Credits · S01E01", kind="intro_credits", config=config)
        jm.complete_job(job.id)
        with patch("media_preview_generator.web.routes.api_jobs._start_job_async"):
            resp = client.post(f"/api/jobs/{job.id}/reprocess", headers=_api_headers())
        assert resp.status_code == 201
        new_config = jm.get_job(resp.get_json()["id"]).config
        assert FILES_SEALED not in new_config
        assert new_config == {"file_paths": ["/data/tv/S01E01.mkv"], **kept}

    def test_reprocess_nonexistent_job(self, client):
        resp = client.post("/api/jobs/nonexistent/reprocess", headers=_api_headers())
        assert resp.status_code == 404

    def test_reprocess_running_job_rejected(self, client):
        with patch("media_preview_generator.web.routes.api_jobs._start_job_async"):
            create_resp = client.post("/api/jobs", headers=_api_headers(), json={})
        job_id = create_resp.get_json()["id"]

        from media_preview_generator.web.jobs import get_job_manager

        jm = get_job_manager()
        jm.start_job(job_id)

        resp = client.post(f"/api/jobs/{job_id}/reprocess", headers=_api_headers())
        assert resp.status_code == 409
        # Pin error reason — bare 409 collides with any other 409 path.
        assert "running or pending" in resp.get_json()["error"]


# ---------------------------------------------------------------------------
# Worker Scaling Validation
# ---------------------------------------------------------------------------


class TestWorkerScalingValidation:
    """Test worker scaling edge cases and validation."""

    def test_add_workers_zero_count_rejected(self, client):
        with patch("media_preview_generator.web.routes.api_jobs._start_job_async"):
            create_resp = client.post("/api/jobs", headers=_api_headers(), json={})
        job_id = create_resp.get_json()["id"]

        from media_preview_generator.web.jobs import get_job_manager

        jm = get_job_manager()
        jm.start_job(job_id)

        resp = client.post(
            f"/api/jobs/{job_id}/workers/add",
            headers=_api_headers(),
            json={"worker_type": "CPU", "count": 0},
        )
        assert resp.status_code == 400
        # Pin reason — bare 400 collides with the worker_type / shape paths.
        assert "count must be greater than 0" in resp.get_json()["error"]

    def test_add_workers_invalid_type_rejected(self, client):
        with patch("media_preview_generator.web.routes.api_jobs._start_job_async"):
            create_resp = client.post("/api/jobs", headers=_api_headers(), json={})
        job_id = create_resp.get_json()["id"]

        from media_preview_generator.web.jobs import get_job_manager

        jm = get_job_manager()
        jm.start_job(job_id)

        resp = client.post(
            f"/api/jobs/{job_id}/workers/add",
            headers=_api_headers(),
            json={"worker_type": "INVALID", "count": 1},
        )
        assert resp.status_code == 400
        assert "Invalid worker_type" in resp.get_json()["error"]

    def test_add_workers_no_pool_updates_saved_group(self, client):
        with patch("media_preview_generator.web.routes.api_jobs._start_job_async"):
            create_resp = client.post("/api/jobs", headers=_api_headers(), json={})
        job_id = create_resp.get_json()["id"]

        from media_preview_generator.web.jobs import get_job_manager

        jm = get_job_manager()
        jm.start_job(job_id)

        resp = client.post(
            f"/api/jobs/{job_id}/workers/add",
            headers=_api_headers(),
            json={"worker_type": "CPU", "count": 1},
        )
        assert resp.status_code == 200
        from media_preview_generator.web.settings_manager import get_settings_manager

        group = get_settings_manager().worker_groups[0]
        assert group["enabled"] is True
        assert group["members"][0]["count"] == 2

    def test_remove_workers_zero_count_rejected(self, client):
        with patch("media_preview_generator.web.routes.api_jobs._start_job_async"):
            create_resp = client.post("/api/jobs", headers=_api_headers(), json={})
        job_id = create_resp.get_json()["id"]

        from media_preview_generator.web.jobs import get_job_manager

        jm = get_job_manager()
        jm.start_job(job_id)

        resp = client.post(
            f"/api/jobs/{job_id}/workers/remove",
            headers=_api_headers(),
            json={"worker_type": "CPU", "count": 0},
        )
        assert resp.status_code == 400
        assert "count must be greater than 0" in resp.get_json()["error"]

    def test_global_add_workers_invalid_type(self, client):
        with patch("media_preview_generator.web.routes.api_jobs._start_job_async"):
            create_resp = client.post("/api/jobs", headers=_api_headers(), json={})
        job_id = create_resp.get_json()["id"]

        from media_preview_generator.web.jobs import get_job_manager

        jm = get_job_manager()
        jm.start_job(job_id)
        pool = MagicMock()
        jm.set_active_worker_pool(job_id, pool)

        resp = client.post(
            "/api/workers/add",
            headers=_api_headers(),
            json={"worker_type": "BADTYPE", "count": 1},
        )
        assert resp.status_code == 400
        assert "Invalid worker_type" in resp.get_json()["error"]

    def test_global_remove_workers_zero_count(self, client):
        with patch("media_preview_generator.web.routes.api_jobs._start_job_async"):
            create_resp = client.post("/api/jobs", headers=_api_headers(), json={})
        job_id = create_resp.get_json()["id"]

        from media_preview_generator.web.jobs import get_job_manager

        jm = get_job_manager()
        jm.start_job(job_id)

        resp = client.post(
            "/api/workers/remove",
            headers=_api_headers(),
            json={"worker_type": "CPU", "count": 0},
        )
        assert resp.status_code == 400
        assert "count must be greater than 0" in resp.get_json()["error"]

    def test_add_workers_non_numeric_count_returns_400(self, client):
        """Non-numeric count must be rejected with 400, not crash with 500.

        Previously the route did `int(data.get("count", 1))` which raises
        ValueError for any non-numeric string and bubbled up as a generic
        500 — opaque error for a malformed UI POST.
        """
        with patch("media_preview_generator.web.routes.api_jobs._start_job_async"):
            create_resp = client.post("/api/jobs", headers=_api_headers(), json={})
        job_id = create_resp.get_json()["id"]

        from media_preview_generator.web.jobs import get_job_manager

        jm = get_job_manager()
        jm.start_job(job_id)
        jm.set_active_worker_pool(job_id, MagicMock())

        resp = client.post(
            f"/api/jobs/{job_id}/workers/add",
            headers=_api_headers(),
            json={"worker_type": "CPU", "count": "abc"},
        )
        assert resp.status_code == 400, resp.get_data(as_text=True)
        assert "integer" in resp.get_json()["error"].lower()


# ---------------------------------------------------------------------------
# Validate Paths - Additional Branches
# ---------------------------------------------------------------------------


class TestValidatePathsBranches:
    """Test additional validate_paths branches."""

    def test_validate_paths_valid_structure(self, client, tmp_path, monkeypatch):
        """Valid Plex directory structure succeeds."""
        media_dir = tmp_path / "Media" / "localhost"
        media_dir.mkdir(parents=True)
        for h in "0123456789abcdef":
            (media_dir / h).mkdir()
        monkeypatch.setattr(
            "media_preview_generator.web.routes.api_settings.PLEX_DATA_ROOT",
            str(tmp_path),
        )
        resp = client.post(
            "/api/setup/validate-paths",
            headers=_api_headers(),
            json={"plex_config_folder": str(tmp_path)},
        )
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["valid"] is True
        assert any("valid structure" in i for i in data["info"])

    def test_validate_paths_missing_media_subfolder(self, client, tmp_path, monkeypatch):
        """Plex directory missing Media subfolder."""
        monkeypatch.setattr(
            "media_preview_generator.web.routes.api_settings.PLEX_DATA_ROOT",
            str(tmp_path),
        )
        resp = client.post(
            "/api/setup/validate-paths",
            headers=_api_headers(),
            json={"plex_config_folder": str(tmp_path)},
        )
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["valid"] is False
        # Pin the exact production string — substring "Media" was so loose
        # that any unrelated error mentioning "Media" passed.
        assert any("no Media folder inside it" in e for e in data["errors"]), data["errors"]

    def test_validate_paths_missing_localhost(self, client, tmp_path, monkeypatch):
        """Plex directory has Media but missing localhost subfolder."""
        (tmp_path / "Media").mkdir()
        monkeypatch.setattr(
            "media_preview_generator.web.routes.api_settings.PLEX_DATA_ROOT",
            str(tmp_path),
        )
        resp = client.post(
            "/api/setup/validate-paths",
            headers=_api_headers(),
            json={"plex_config_folder": str(tmp_path)},
        )
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["valid"] is False
        # Pin the exact production string — same critique as above.
        assert any("no Media/localhost folder inside it" in e for e in data["errors"]), data["errors"]

    def test_validate_paths_incomplete_structure_warns(self, client, tmp_path, monkeypatch):
        """Plex directory with few hash dirs warns."""
        media_dir = tmp_path / "Media" / "localhost"
        media_dir.mkdir(parents=True)
        (media_dir / "a").mkdir()
        monkeypatch.setattr(
            "media_preview_generator.web.routes.api_settings.PLEX_DATA_ROOT",
            str(tmp_path),
        )
        resp = client.post(
            "/api/setup/validate-paths",
            headers=_api_headers(),
            json={"plex_config_folder": str(tmp_path)},
        )
        assert resp.status_code == 200
        data = resp.get_json()
        assert any("incomplete" in w for w in data["warnings"])

    def test_validate_paths_no_mapping_info(self, client, tmp_path, monkeypatch):
        """No path mapping gives informational message."""
        media_dir = tmp_path / "Media" / "localhost"
        media_dir.mkdir(parents=True)
        for h in "0123456789abcdef":
            (media_dir / h).mkdir()
        monkeypatch.setattr(
            "media_preview_generator.web.routes.api_settings.PLEX_DATA_ROOT",
            str(tmp_path),
        )
        resp = client.post(
            "/api/setup/validate-paths",
            headers=_api_headers(),
            json={"plex_config_folder": str(tmp_path)},
        )
        assert resp.status_code == 200
        data = resp.get_json()
        assert any("No path mapping" in i for i in data["info"])

    def test_validate_paths_traversal_rejected(self, client, tmp_path, monkeypatch):
        """Path traversal attempt is rejected with a meaningful error.

        Security-relevant — bare ``valid is False`` was bug-blind: would
        pass even if the route silently echoed the attacker-supplied
        traversal path back into the response. Pin both the rejection
        reason AND that the raw traversal token is not echoed verbatim.
        """
        (tmp_path / "Media" / "localhost").mkdir(parents=True)
        monkeypatch.setattr(
            "media_preview_generator.web.routes.api_settings.PLEX_DATA_ROOT",
            str(tmp_path),
        )
        traversal_input = str(tmp_path / ".." / ".." / "etc")
        resp = client.post(
            "/api/setup/validate-paths",
            headers=_api_headers(),
            json={"plex_config_folder": traversal_input},
        )
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["valid"] is False
        # The error must explain WHY (path is outside the allowed root) so
        # users can fix it — and so a regression that flips to a different
        # validation path (e.g. "Folder not found") is caught.
        joined_errors = " ".join(data["errors"])
        assert "must be inside" in joined_errors, joined_errors
        # Defence-in-depth: the raw "..//..//etc" token from the user
        # input should NOT round-trip into the response body — that
        # would let an attacker plant arbitrary text in a UI surface.
        assert "/../../etc" not in joined_errors, joined_errors

    def test_validate_paths_legacy_null_byte_in_local_media(self, client, tmp_path, monkeypatch):
        """Legacy local_media_path with null byte is rejected via the path_mappings branch."""
        (tmp_path / "Media" / "localhost").mkdir(parents=True)
        monkeypatch.setattr(
            "media_preview_generator.web.routes.api_settings.PLEX_DATA_ROOT",
            str(tmp_path),
        )
        resp = client.post(
            "/api/setup/validate-paths",
            headers=_api_headers(),
            json={
                "plex_config_folder": str(tmp_path),
                "plex_videos_path_mapping": "/plex",
                "plex_local_videos_path_mapping": "/local\x00evil",
            },
        )
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["valid"] is False
        assert any("invalid path" in e for e in data["errors"])

    def test_validate_paths_plex_data_path_null_byte_rejected(self, client, tmp_path, monkeypatch):
        """Null byte in plex_config_folder is rejected."""
        monkeypatch.setattr(
            "media_preview_generator.web.routes.api_settings.PLEX_DATA_ROOT",
            str(tmp_path),
        )
        resp = client.post(
            "/api/setup/validate-paths",
            headers=_api_headers(),
            json={"plex_config_folder": "/plex\x00evil"},
        )
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["valid"] is False
        assert any("Invalid Plex config folder" in e for e in data["errors"])


# ---------------------------------------------------------------------------
# Page Routes - Additional
# ---------------------------------------------------------------------------


class TestPageRoutesAdditional:
    """Test additional page routes."""

    def test_automation_page_requires_auth(self, client):
        resp = client.get("/automation", follow_redirects=False)
        assert resp.status_code == 302
        assert "/login" in resp.headers.get("Location", "")

    def test_automation_page_renders_with_both_panes(self, authed_client):
        resp = authed_client.get("/automation")
        assert resp.status_code == 200
        body = resp.get_data(as_text=True)
        assert 'id="pane-triggers"' in body
        assert 'id="pane-schedules"' in body
        assert 'id="sidebar-group-triggers"' in body
        assert 'id="sidebar-group-schedules"' in body

    def test_webhooks_route_redirects_to_automation(self, authed_client):
        resp = authed_client.get("/webhooks", follow_redirects=False)
        assert resp.status_code == 302
        assert resp.headers["Location"].endswith("/automation#webhooks")

    def test_schedules_route_redirects_to_automation(self, authed_client):
        resp = authed_client.get("/schedules", follow_redirects=False)
        assert resp.status_code == 302
        location = resp.headers["Location"]
        assert location.startswith("/automation?")
        assert "tab=schedules" in location
        assert location.endswith("#schedules")

    def test_schedules_route_redirect_preserves_edit_query(self, authed_client):
        resp = authed_client.get("/schedules?editSchedule=abc123", follow_redirects=False)
        assert resp.status_code == 302
        location = resp.headers["Location"]
        assert "editSchedule=abc123" in location
        assert "tab=schedules" in location
        assert location.endswith("#schedules")

    def test_webhooks_route_redirect_preserves_query(self, authed_client):
        resp = authed_client.get("/webhooks?foo=bar", follow_redirects=False)
        assert resp.status_code == 302
        location = resp.headers["Location"]
        assert "foo=bar" in location
        assert location.endswith("#webhooks")

    def test_logs_page_requires_auth(self, client):
        resp = client.get("/logs", follow_redirects=False)
        assert resp.status_code == 302
        assert "/login" in resp.headers.get("Location", "")

    def test_logs_page_accessible_when_authenticated(self, authed_client):
        resp = authed_client.get("/logs")
        assert resp.status_code == 200
        # Pin a stable logs-template marker — bare 200 was bug-blind to a
        # regression that rendered the wrong template (or an empty stub).
        body = resp.data
        assert b'id="logSearch"' in body, "logs page must include the live filter input"
        assert b"log-level-btn" in body, "logs page must include the level toggle row"

    def test_setup_wizard_page_redirects_when_configured(self, authed_client):
        # Authed + setup_complete (set by the `app` fixture) -> /setup must
        # redirect to / (302). Accepting 200 lets a regression that drops
        # the redirect slip past — that's exactly the bounce-loop bug
        # users hit after relogin.
        resp = authed_client.get("/setup", follow_redirects=False)
        assert resp.status_code == 302
        assert resp.headers.get("Location", "").endswith("/")

    def test_index_redirects_to_setup_when_not_configured(self, client, tmp_path):
        """When setup is incomplete, authenticated user is redirected to setup."""
        config_dir = str(tmp_path / "setup_test_config")
        os.makedirs(config_dir, exist_ok=True)
        auth_file = os.path.join(config_dir, "auth.json")
        with open(auth_file, "w") as f:
            json.dump({"token": "test-token-12345678"}, f)

        with patch.dict(
            os.environ,
            {"CONFIG_DIR": config_dir, "WEB_AUTH_TOKEN": "test-token-12345678"},
        ):
            from media_preview_generator.web.settings_manager import (
                reset_settings_manager,
            )

            reset_settings_manager()
            flask_app = create_app(config_dir=config_dir)
            flask_app.config["TESTING"] = True
            test_client = flask_app.test_client()
            with test_client.session_transaction() as sess:
                sess["authenticated"] = True

            resp = test_client.get("/", follow_redirects=False)
            # Setup not complete + authed -> index should 302 to /setup. A
            # 200 here would mean the dashboard rendered without setup, which
            # is the regression we're guarding against.
            assert resp.status_code == 302
            assert "/setup" in resp.headers.get("Location", "")
            reset_settings_manager()


# ---------------------------------------------------------------------------
# Log History API
# ---------------------------------------------------------------------------


class TestLogHistoryAPI:
    """Test /api/logs/history endpoint.

    Each test patches get_app_log_path to an isolated file so results
    are not polluted by the app's own startup logs.
    """

    def _write_log(self, path, entries):
        """Write JSONL entries to the given path."""
        import json as _json

        os.makedirs(os.path.dirname(path), exist_ok=True)
        with open(path, "w") as f:
            for e in entries:
                f.write(_json.dumps(e) + "\n")

    def test_log_history_requires_auth(self, client):
        # @setup_or_auth_required returns 401 (Unauthorized) — not 403 — when
        # setup is complete and no token is supplied. Pin to the actual code so
        # we don't silently accept a regression flipping to 403 (Forbidden) which
        # implies a different auth model (token present but insufficient).
        resp = client.get("/api/logs/history")
        assert resp.status_code == 401

    def test_log_history_empty_when_no_file(self, app, authed_client, tmp_path):
        fake = str(tmp_path / "nonexistent" / "app.log")
        with patch(
            "media_preview_generator.web.routes.api_system.get_app_log_path",
            return_value=fake,
        ):
            resp = authed_client.get("/api/logs/history", headers=_api_headers())
        assert resp.status_code == 200
        data = resp.get_json()
        assert data["lines"] == []
        assert data["has_more"] is False

    def test_log_history_returns_entries(self, app, authed_client, tmp_path):
        fake = str(tmp_path / "logs" / "app.log")
        entries = [
            {
                "ts": "2026-03-22 09:10:18.100",
                "level": "INFO",
                "msg": "first",
                "mod": "a",
                "func": "f",
                "line": 1,
            },
            {
                "ts": "2026-03-22 09:10:18.200",
                "level": "WARNING",
                "msg": "second",
                "mod": "b",
                "func": "g",
                "line": 2,
            },
            {
                "ts": "2026-03-22 09:10:18.300",
                "level": "ERROR",
                "msg": "third",
                "mod": "c",
                "func": "h",
                "line": 3,
            },
        ]
        self._write_log(fake, entries)

        with patch(
            "media_preview_generator.web.routes.api_system.get_app_log_path",
            return_value=fake,
        ):
            resp = authed_client.get("/api/logs/history", headers=_api_headers())
        data = resp.get_json()
        assert len(data["lines"]) == 3
        assert data["lines"][0]["msg"] == "first"
        assert data["lines"][2]["msg"] == "third"
        # Audit fix — the dashboard renders the level/mod/func/line per
        # entry. msg-only assertions were bug-blind to a regression that
        # dropped the surrounding fields.
        first = data["lines"][0]
        assert first["level"] == "INFO"
        assert first["mod"] == "a"
        assert first["func"] == "f"
        assert first["line"] == 1
        # And spot-check the WARNING-level middle entry too.
        assert data["lines"][1]["level"] == "WARNING"
        assert data["lines"][1]["mod"] == "b"

    def test_log_history_level_filter(self, app, authed_client, tmp_path):
        fake = str(tmp_path / "logs" / "app.log")
        entries = [
            {
                "ts": "2026-03-22 09:10:18.100",
                "level": "DEBUG",
                "msg": "debug",
                "mod": "a",
                "func": "f",
                "line": 1,
            },
            {
                "ts": "2026-03-22 09:10:18.200",
                "level": "INFO",
                "msg": "info",
                "mod": "a",
                "func": "f",
                "line": 2,
            },
            {
                "ts": "2026-03-22 09:10:18.300",
                "level": "ERROR",
                "msg": "error",
                "mod": "a",
                "func": "f",
                "line": 3,
            },
        ]
        self._write_log(fake, entries)

        with patch(
            "media_preview_generator.web.routes.api_system.get_app_log_path",
            return_value=fake,
        ):
            resp = authed_client.get("/api/logs/history?level=WARNING", headers=_api_headers())
        data = resp.get_json()
        assert len(data["lines"]) == 1
        assert data["lines"][0]["msg"] == "error"

    def test_log_history_before_cursor(self, app, authed_client, tmp_path):
        fake = str(tmp_path / "logs" / "app.log")
        entries = [
            {
                "ts": "2026-03-22 09:10:18.100",
                "level": "INFO",
                "msg": "old",
                "mod": "a",
                "func": "f",
                "line": 1,
            },
            {
                "ts": "2026-03-22 09:10:18.200",
                "level": "INFO",
                "msg": "mid",
                "mod": "a",
                "func": "f",
                "line": 2,
            },
            {
                "ts": "2026-03-22 09:10:18.300",
                "level": "INFO",
                "msg": "new",
                "mod": "a",
                "func": "f",
                "line": 3,
            },
        ]
        self._write_log(fake, entries)

        with patch(
            "media_preview_generator.web.routes.api_system.get_app_log_path",
            return_value=fake,
        ):
            resp = authed_client.get(
                "/api/logs/history?before=2026-03-22 09:10:18.200",
                headers=_api_headers(),
            )
        data = resp.get_json()
        assert len(data["lines"]) == 1
        assert data["lines"][0]["msg"] == "old"

    def test_log_history_rejects_malformed_before_cursor(self, app, authed_client, tmp_path):
        """A bogus `before` param used to silently filter every entry
        because the lexical ts compare put real timestamps before junk
        like "abc". Now returns 400 so the typo is visible to the user.
        """
        fake = str(tmp_path / "logs" / "app.log")
        self._write_log(fake, [{"ts": "2026-03-22 09:10:18.100", "level": "INFO", "msg": "x"}])
        with patch(
            "media_preview_generator.web.routes.api_system.get_app_log_path",
            return_value=fake,
        ):
            resp = authed_client.get("/api/logs/history?before=tomorrow", headers=_api_headers())
        assert resp.status_code == 400
        assert "before" in resp.get_json()["error"].lower()

    def test_log_history_limit(self, app, authed_client, tmp_path):
        fake = str(tmp_path / "logs" / "app.log")
        entries = [
            {
                "ts": f"2026-03-22 09:10:18.{i:03d}",
                "level": "INFO",
                "msg": f"line{i}",
                "mod": "a",
                "func": "f",
                "line": i,
            }
            for i in range(20)
        ]
        self._write_log(fake, entries)

        with patch(
            "media_preview_generator.web.routes.api_system.get_app_log_path",
            return_value=fake,
        ):
            resp = authed_client.get("/api/logs/history?limit=5", headers=_api_headers())
        data = resp.get_json()
        assert len(data["lines"]) == 5
        assert data["lines"][-1]["msg"] == "line19"
        # 20 entries on disk + limit=5 → has_more must be True so the UI
        # offers an "older logs" button. Audit fix — without this assert
        # a regression that always returned has_more=False would slip past.
        assert data["has_more"] is True, data


# ---------------------------------------------------------------------------
# Libraries API
# ---------------------------------------------------------------------------


class TestLibrariesAPI:
    """Test /api/libraries endpoint."""

    @patch("requests.get")
    def test_get_libraries_with_settings(self, mock_get, client):
        """Libraries are fetched via HTTP when plex_url/token are set in settings.

        Mock at the HTTP boundary (requests.get), NOT at _fetch_libraries_via_http.
        Mocking the helper itself was the anti-pattern: it would let URL/header/
        XML-parsing bugs inside the helper slip through unnoticed (exactly how the
        a doubled-prefix bug shipped). With the boundary mock, we verify the
        helper actually calls /library/sections with the correct URL+headers and
        parses the XML correctly.
        """
        from media_preview_generator.web.settings_manager import get_settings_manager

        sm = get_settings_manager()
        sm.set("plex_url", "http://plex:32400")
        sm.set("plex_token", "test-token")

        captured: list[tuple] = []

        def fake_requests_get(url, **kwargs):
            captured.append((url, kwargs))
            response = MagicMock()
            response.status_code = 200
            # Real Plex /library/sections returns JSON when Accept is JSON; the
            # helper parses MediaContainer.Directory entries.
            response.json.return_value = {
                "MediaContainer": {
                    "Directory": [
                        {
                            "key": "1",
                            "title": "Movies",
                            "type": "movie",
                            "agent": "tv.plex.agents.movie",
                        }
                    ]
                }
            }
            response.raise_for_status = MagicMock()
            return response

        mock_get.side_effect = fake_requests_get
        resp = client.get("/api/libraries", headers=_api_headers())

        assert resp.status_code == 200
        data = resp.get_json()
        assert len(data["libraries"]) == 1
        assert data["libraries"][0]["name"] == "Movies"
        # Verify the helper actually hit Plex at the right URL with the right token.
        # A regression that hit the wrong endpoint, omitted the token, or doubled
        # the URL prefix would now fail loudly here.
        assert any(url.endswith("/library/sections") for url, _ in captured), (
            f"_fetch_libraries_via_http didn't query /library/sections; called: {[u for u, _ in captured]}"
        )
        token_seen = any(kwargs.get("headers", {}).get("X-Plex-Token") == "test-token" for _, kwargs in captured)
        assert token_seen, f"_fetch_libraries_via_http didn't pass X-Plex-Token; calls: {captured!r}"

    def test_get_libraries_filters_out_disabled_libraries(self, client):
        """/api/libraries must hide libraries the user has disabled in
        Settings → Servers → Edit. Pre-fix the endpoint returned every
        library the live Plex API surfaced, so disabled ones showed up
        as tickable rows in the Start New Job picker. Ticking one then
        running the job silently produced "No libraries to scan"
        because the downstream enumerator (_shared.py:94) filters on
        ``lib.enabled``. The user expected disabled = hidden everywhere.
        """
        from media_preview_generator.servers.base import Library
        from media_preview_generator.web.settings_manager import get_settings_manager

        sm = get_settings_manager()
        sm.set(
            "media_servers",
            [
                {
                    "id": "plex-test",
                    "type": "plex",
                    "name": "Test Plex",
                    "enabled": True,
                    "url": "http://plex:32400",
                    "auth": {"token": "tok"},
                    "libraries": [
                        {"id": "1", "name": "Movies", "enabled": True, "kind": "movie"},
                        {"id": "2", "name": "TV", "enabled": False, "kind": "episode"},
                        {"id": "3", "name": "Audiobooks", "enabled": False, "kind": "track"},
                    ],
                }
            ],
        )

        fake_server = MagicMock()
        fake_server.list_libraries.return_value = [
            Library(id="1", name="Movies", enabled=True, kind="movie", remote_paths=()),
            Library(id="2", name="TV", enabled=False, kind="episode", remote_paths=()),
            Library(id="3", name="Audiobooks", enabled=False, kind="track", remote_paths=()),
        ]
        fake_registry = MagicMock()
        fake_registry.get.return_value = fake_server

        with patch(
            "media_preview_generator.servers.ServerRegistry.from_settings",
            return_value=fake_registry,
        ):
            resp = client.get("/api/libraries", headers=_api_headers())

        assert resp.status_code == 200
        data = resp.get_json()
        ids = [lib["id"] for lib in data["libraries"]]
        # Bug-blind guard: assert the disabled libraries are absent by id,
        # not just check the count — a future regression that swaps order
        # or renames libraries silently would pass a length check but
        # land disabled rows in the picker.
        assert "1" in ids, f"enabled library 'Movies' (id=1) must be in response; got {ids!r}"
        assert "2" not in ids, f"disabled library 'TV' (id=2) must be filtered; got {ids!r}"
        assert "3" not in ids, f"disabled library 'Audiobooks' (id=3) must be filtered; got {ids!r}"

    def test_get_libraries_no_config(self, client):
        """Libraries endpoint with no Plex AND no other media servers returns
        empty (multi-server world: 'no config' = no media servers configured,
        which is a clean empty list, not an error).
        """
        from media_preview_generator.web.settings_manager import get_settings_manager

        sm = get_settings_manager()
        sm.delete("plex_url")
        sm.delete("plex_token")
        sm.set("media_servers", [])
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("PLEX_URL", None)
            os.environ.pop("PLEX_TOKEN", None)
            with patch("media_preview_generator.config.get_cached_config", return_value=None):
                resp = client.get("/api/libraries", headers=_api_headers())
        assert resp.status_code == 200
        body = resp.get_json()
        assert "libraries" in body
        assert body["libraries"] == []


# ---------------------------------------------------------------------------
# Plex Test Connection
# ---------------------------------------------------------------------------


class TestPlexTestConnection:
    """Test /api/plex/test endpoint."""

    @patch("requests.get")
    def test_plex_test_success(self, mock_get, client):
        from media_preview_generator.web.settings_manager import get_settings_manager

        sm = get_settings_manager()
        sm.set("plex_url", "http://plex:32400")
        sm.set("plex_token", "test-token")
        mock_response = MagicMock()
        mock_response.json.return_value = {"MediaContainer": {"friendlyName": "My Plex"}}
        mock_response.raise_for_status = MagicMock()
        mock_get.return_value = mock_response
        resp = client.post(
            "/api/plex/test",
            headers=_api_headers(),
            json={
                "url": "http://plex:32400",
                "token": "test-token",
                "verify_ssl": False,
            },
        )
        assert resp.status_code == 200
        assert resp.get_json()["success"] is True
        assert resp.get_json()["server_name"] == "My Plex"
        assert mock_get.call_args.kwargs["verify"] is False

    def test_plex_test_no_url_returns_400(self, client):
        from media_preview_generator.web.settings_manager import get_settings_manager

        sm = get_settings_manager()
        sm.delete("plex_url")
        sm.delete("plex_token")
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("PLEX_URL", None)
            os.environ.pop("PLEX_TOKEN", None)
            resp = client.post("/api/plex/test", headers=_api_headers(), json={})
        assert resp.status_code == 400
        # Pin reason — bare 400 collides with any other 400 path.
        body = resp.get_json()
        assert body["success"] is False
        assert "Enter the Plex URL and token." in body["error"]

    @patch("requests.get")
    def test_plex_test_connection_failure(self, mock_get, client):
        import requests as req_mod

        mock_get.side_effect = req_mod.exceptions.ConnectionError("refused")
        from media_preview_generator.web.settings_manager import get_settings_manager

        sm = get_settings_manager()
        sm.set("plex_url", "http://plex:32400")
        sm.set("plex_token", "test-token")
        resp = client.post(
            "/api/plex/test",
            headers=_api_headers(),
            json={"url": "http://plex:32400", "token": "test-token"},
        )
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["success"] is False
        assert "Couldn't connect" in body["error"]
        assert "http://plex:32400" in body["error"]

    @patch("requests.get")
    def test_plex_test_timeout_returns_specific_message(self, mock_get, client):
        import requests as req_mod

        mock_get.side_effect = req_mod.exceptions.Timeout("timed out")
        from media_preview_generator.web.settings_manager import get_settings_manager

        sm = get_settings_manager()
        sm.set("plex_url", "http://plex:32400")
        sm.set("plex_token", "test-token")
        resp = client.post(
            "/api/plex/test",
            headers=_api_headers(),
            json={"url": "http://plex:32400", "token": "test-token"},
        )
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["success"] is False
        assert "timed out" in body["error"]

    @patch("requests.get")
    def test_plex_test_ssl_error_returns_specific_message(self, mock_get, client):
        mock_get.side_effect = tls_error("certificate verify failed", verify_message="self-signed certificate")
        from media_preview_generator.web.settings_manager import get_settings_manager

        sm = get_settings_manager()
        sm.set("plex_url", "https://plex:32400")
        sm.set("plex_token", "test-token")
        resp = client.post(
            "/api/plex/test",
            headers=_api_headers(),
            json={"url": "https://plex:32400", "token": "test-token"},
        )
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["success"] is False
        assert "SSL" in body["error"]
        assert "Verify SSL" in body["error"]

    @patch("requests.get")
    def test_plex_test_http_401_returns_auth_message(self, mock_get, client):
        import requests as req_mod

        mock_response = MagicMock()
        mock_response.status_code = 401
        err = req_mod.exceptions.HTTPError("401 Unauthorized")
        err.response = mock_response
        mock_response.raise_for_status.side_effect = err
        mock_get.return_value = mock_response

        from media_preview_generator.web.settings_manager import get_settings_manager

        sm = get_settings_manager()
        sm.set("plex_url", "http://plex:32400")
        sm.set("plex_token", "bad-token")
        resp = client.post(
            "/api/plex/test",
            headers=_api_headers(),
            json={"url": "http://plex:32400", "token": "bad-token"},
        )
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["success"] is False
        assert "401" in body["error"]
        assert "token" in body["error"].lower()

    @patch("requests.get")
    def test_plex_test_http_404_returns_not_plex_message(self, mock_get, client):
        import requests as req_mod

        mock_response = MagicMock()
        mock_response.status_code = 404
        err = req_mod.exceptions.HTTPError("404 Not Found")
        err.response = mock_response
        mock_response.raise_for_status.side_effect = err
        mock_get.return_value = mock_response

        from media_preview_generator.web.settings_manager import get_settings_manager

        sm = get_settings_manager()
        sm.set("plex_url", "http://example.com")
        sm.set("plex_token", "test-token")
        resp = client.post(
            "/api/plex/test",
            headers=_api_headers(),
            json={"url": "http://example.com", "token": "test-token"},
        )
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["success"] is False
        assert "404" in body["error"]
        # Production: "URL reachable but did not return Plex server identity (404). Check ..."
        # Pin the "did not return Plex" guidance phrase the docstring promises;
        # bare "404" substring would let a regression returning a generic
        # HTTP error pass with no actionable hint.
        assert "did not return Plex" in body["error"]

    @patch("requests.get")
    def test_plex_test_invalid_json_returns_not_plex_message(self, mock_get, client):
        mock_response = MagicMock()
        mock_response.raise_for_status = MagicMock()
        mock_response.json.side_effect = ValueError("not json")
        mock_get.return_value = mock_response

        from media_preview_generator.web.settings_manager import get_settings_manager

        sm = get_settings_manager()
        sm.set("plex_url", "http://example.com")
        sm.set("plex_token", "test-token")
        resp = client.post(
            "/api/plex/test",
            headers=_api_headers(),
            json={"url": "http://example.com", "token": "test-token"},
        )
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["success"] is False
        assert "not a Plex server" in body["error"] or "Plex server" in body["error"]
        assert "valid Plex data" in body["error"]


# ---------------------------------------------------------------------------
# Plex Webhook Test Reachability — loopback-in-Docker guard
# ---------------------------------------------------------------------------


class TestPlexWebhookTestEndpointRemoved:
    """The ``/api/settings/plex_webhook/test`` endpoint was removed.

    Same rationale as the Emby/Jellyfin equivalents: a loopback POST
    only proved auth + route worked locally, not that Plex Media Server
    could reach this app from its own network. The button shipped a
    "Reachable" success message in scenarios where webhooks would
    still fail in production, so it was misleading more than helpful.

    The ``_loopback_in_docker_warning`` helper is still used by the
    status endpoint to surface a "this is a loopback URL, Plex can't
    reach it from outside the container" warning at probe time — that
    coverage is ``TestPlexWebhookStatusLoopbackWarning`` below.
    """

    def test_test_endpoint_404s(self, client):
        from media_preview_generator.web.settings_manager import get_settings_manager

        sm = get_settings_manager()
        sm.set("plex_token", "plex-token")
        sm.set("webhook_secret", "secret-value")

        resp = client.post(
            "/api/settings/plex_webhook/test",
            headers=_api_headers(),
            json={"public_url": "http://localhost:9191/api/webhooks/server/plex-default"},
        )
        assert resp.status_code == 404, (
            "Plex Test reachability endpoint was removed because it only proved loopback worked. "
            "Re-introducing it would re-introduce 'webhook test passes but real events fail' support."
        )


class TestPlexWebhookStatusLoopbackWarning:
    """``_loopback_in_docker_warning`` warns only for loopback URLs inside Docker."""

    def test_loopback_url_in_docker_warns(self):
        from media_preview_generator.web.routes.api_settings import _loopback_in_docker_warning

        with patch("media_preview_generator.web.routes.api_settings.is_docker_environment", return_value=True):
            warning = _loopback_in_docker_warning("http://localhost:9191/api/webhooks/incoming")
        assert warning and "http://localhost:9191/api/webhooks/incoming" in warning

    def test_loopback_url_outside_docker_is_fine(self):
        from media_preview_generator.web.routes.api_settings import _loopback_in_docker_warning

        with patch("media_preview_generator.web.routes.api_settings.is_docker_environment", return_value=False):
            assert _loopback_in_docker_warning("http://localhost:9191/x") is None

    def test_lan_url_in_docker_is_fine(self):
        from media_preview_generator.web.routes.api_settings import _loopback_in_docker_warning

        with patch("media_preview_generator.web.routes.api_settings.is_docker_environment", return_value=True):
            assert _loopback_in_docker_warning("http://192.168.1.50:9191/x") is None


# ---------------------------------------------------------------------------
# Plex Libraries API
# ---------------------------------------------------------------------------


class TestPlexLibrariesAPI:
    """Test /api/plex/libraries endpoint."""

    @patch("requests.get")
    def test_get_plex_libraries(self, mock_get, client):
        # Mock at the HTTP boundary (requests.get) instead of the in-module
        # _fetch_libraries_via_http helper. Mocking the helper lets a real bug
        # in the helper slip past — the webhook double-prefix regression
        # is exactly what this rule guards against.
        from media_preview_generator.web.settings_manager import get_settings_manager

        sm = get_settings_manager()
        sm.set("plex_url", "http://plex:32400")
        sm.set("plex_token", "test-token")

        mock_response = MagicMock()
        mock_response.json.return_value = {
            "MediaContainer": {
                "Directory": [
                    {"key": "1", "title": "Movies", "type": "movie"},
                ]
            }
        }
        mock_response.raise_for_status = MagicMock()
        mock_get.return_value = mock_response

        resp = client.get("/api/plex/libraries", headers=_api_headers())
        assert resp.status_code == 200
        libs = resp.get_json()["libraries"]
        assert len(libs) == 1
        assert libs[0]["name"] == "Movies"
        assert libs[0]["type"] == "movie"
        # Verify the route really called Plex with the expected URL/token.
        call = mock_get.call_args
        assert call.args[0].startswith("http://plex:32400")
        assert call.kwargs["headers"]["X-Plex-Token"] == "test-token"

    def test_get_plex_libraries_no_creds(self, client):
        from media_preview_generator.web.settings_manager import get_settings_manager

        sm = get_settings_manager()
        sm.delete("plex_url")
        sm.delete("plex_token")
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("PLEX_URL", None)
            os.environ.pop("PLEX_TOKEN", None)
            resp = client.get("/api/plex/libraries", headers=_api_headers())
        assert resp.status_code == 400
        # Pin reason — bare 400 collides with shape errors / sandbox failures.
        body = resp.get_json()
        assert "Enter the Plex URL and token." in body["error"]
        assert body["libraries"] == []

    @patch("requests.get")
    def test_get_plex_libraries_ssl_error_returns_specific_message(self, mock_get, client):
        """SSLError must surface as an SSL-specific message — it's a subclass
        of ConnectionError, so without an explicit handler it gets reported
        as a generic 'could not connect' error and the user has no clue
        the cert is the problem (regression: Plex's self-signed cert on
        direct-IP HTTPS URLs)."""

        from media_preview_generator.web.settings_manager import get_settings_manager

        sm = get_settings_manager()
        sm.set("plex_url", "https://192.168.1.10:32400")
        sm.set("plex_token", "tok")
        # Mock the HTTP boundary — requests.get raises, the in-module helper
        # propagates, and the route's SSLError handler converts to 502.
        mock_get.side_effect = tls_error("certificate verify failed", verify_message="self-signed certificate")

        resp = client.get("/api/plex/libraries", headers=_api_headers())
        assert resp.status_code == 502
        body = resp.get_json()
        assert "SSL" in body["error"]
        assert "Verify SSL" in body["error"] or "verify" in body["error"].lower()


# ---------------------------------------------------------------------------
# Fetch Libraries Via HTTP (unit)
# ---------------------------------------------------------------------------


class TestFetchLibrariesViaHTTP:
    """Test _fetch_libraries_via_http helper."""

    @patch("requests.get")
    def test_fetch_libraries_lists_every_type_previews_are_made_for(self, mock_get):
        from media_preview_generator.web.routes import _fetch_libraries_via_http

        mock_response = MagicMock()
        mock_response.json.return_value = {
            "MediaContainer": {
                "Directory": [
                    {"key": "1", "title": "Movies", "type": "movie", "totalSize": 50},
                    {"key": "2", "title": "TV", "type": "show", "totalSize": 20},
                    {"key": "3", "title": "Phone", "type": "photo"},
                    {"key": "4", "title": "Music", "type": "artist"},
                ]
            }
        }
        mock_response.raise_for_status = MagicMock()
        mock_get.return_value = mock_response
        result = _fetch_libraries_via_http("http://plex:32400", "token")
        assert [lib["name"] for lib in result] == ["Movies", "TV", "Phone"]
        assert (result[2]["type"], result[2]["display_type"]) == ("photo", "photo")
        assert result[0]["name"] == "Movies"
        assert result[0]["type"] == "movie"
        assert result[1]["name"] == "TV"
        assert result[1]["type"] == "show"
        assert "count" not in result[0]
        assert mock_get.call_args.kwargs["verify"] is True

    @patch("requests.get")
    def test_fetch_libraries_can_disable_ssl_verification(self, mock_get):
        from media_preview_generator.web.routes import _fetch_libraries_via_http

        mock_response = MagicMock()
        mock_response.json.return_value = {"MediaContainer": {"Directory": []}}
        mock_response.raise_for_status = MagicMock()
        mock_get.return_value = mock_response

        _fetch_libraries_via_http(
            "https://plex.example:32400",
            "token",
            verify_ssl=False,
        )
        assert mock_get.call_args.kwargs["verify"] is False


class TestParamToBool:
    """Test _param_to_bool uses the same truthy set as config.py."""

    def test_none_returns_default(self):
        from media_preview_generator.web.routes import _param_to_bool

        assert _param_to_bool(None, True) is True
        assert _param_to_bool(None, False) is False

    def test_bool_passthrough(self):
        from media_preview_generator.web.routes import _param_to_bool

        assert _param_to_bool(True, False) is True
        assert _param_to_bool(False, True) is False

    def test_truthy_strings(self):
        from media_preview_generator.web.routes import _param_to_bool

        for val in ("true", "1", "yes", "True", "YES", " true "):
            assert _param_to_bool(val, False) is True, f"Expected True for {val!r}"

    def test_falsy_strings(self):
        from media_preview_generator.web.routes import _param_to_bool

        for val in ("false", "0", "no", "off", "anything", ""):
            assert _param_to_bool(val, False) is False, f"Expected False for {val!r}"

    @patch("requests.get")
    def test_get_plex_libraries_passes_verify_ssl_override(self, mock_get, client):
        """verify_ssl query param flows through to requests.get."""
        from media_preview_generator.web.settings_manager import get_settings_manager

        sm = get_settings_manager()
        sm.set("plex_url", "https://plex:32400")
        sm.set("plex_token", "tok")

        mock_response = MagicMock()
        mock_response.json.return_value = {"MediaContainer": {"Directory": []}}
        mock_response.raise_for_status = MagicMock()
        mock_get.return_value = mock_response

        resp = client.get("/api/plex/libraries?verify_ssl=false", headers=_api_headers())
        assert resp.status_code == 200
        assert mock_get.call_args.kwargs["verify"] is False


# ---------------------------------------------------------------------------
# Library cache
# ---------------------------------------------------------------------------


class TestLibraryCache:
    """Test Plex library caching behaviour."""

    @staticmethod
    def _plex_directory_response():
        resp = MagicMock()
        resp.json.return_value = {"MediaContainer": {"Directory": [{"key": "1", "title": "Movies", "type": "movie"}]}}
        resp.raise_for_status = MagicMock()
        return resp

    @patch("requests.get")
    def test_libraries_cached_on_second_call(self, mock_get, client):
        """Second call to /api/libraries returns cached data without re-fetching."""
        from media_preview_generator.web.settings_manager import get_settings_manager

        sm = get_settings_manager()
        sm.set("plex_url", "http://plex:32400")
        sm.set("plex_token", "test-token")
        mock_get.return_value = self._plex_directory_response()

        resp1 = client.get("/api/libraries", headers=_api_headers())
        resp2 = client.get("/api/libraries", headers=_api_headers())

        assert resp1.status_code == 200
        assert resp2.status_code == 200
        assert resp2.get_json()["libraries"][0]["name"] == "Movies"
        # Only one HTTP fetch — second call served from cache.
        assert mock_get.call_count == 1

    @patch("requests.get")
    def test_cache_bypassed_with_explicit_url(self, mock_get, client):
        """Explicit url/token query params bypass the library cache."""
        from media_preview_generator.web.settings_manager import get_settings_manager

        sm = get_settings_manager()
        sm.set("plex_url", "http://plex:32400")
        sm.set("plex_token", "test-token")
        mock_get.side_effect = lambda *a, **kw: self._plex_directory_response()

        # First call populates cache
        client.get("/api/libraries", headers=_api_headers())
        # Second call with explicit overrides should bypass cache
        client.get(
            "/api/libraries?url=http://other:32400&token=tok",
            headers=_api_headers(),
        )
        assert mock_get.call_count == 2
        # Second call should have hit the override URL, not the cached one.
        assert mock_get.call_args_list[1].args[0].startswith("http://other:32400")

    @patch("requests.get")
    def test_cache_invalidated_on_plex_url_change(self, mock_get, client):
        """Saving a new plex_url clears the library cache.

        Uses the explicit ``?url=&token=`` path so we exercise the cached
        Plex HTTP fetch (the no-args path now aggregates across all
        configured servers — see api_system.py:1579 — so it doesn't go
        through ``_fetch_libraries_via_http`` at all).
        """
        from media_preview_generator.web.settings_manager import get_settings_manager

        sm = get_settings_manager()
        sm.set("plex_url", "http://plex:32400")
        sm.set("plex_token", "test-token")
        mock_get.side_effect = lambda *a, **kw: self._plex_directory_response()

        client.get(
            "/api/libraries?url=http://plex:32400&token=test-token",
            headers=_api_headers(),
        )
        assert mock_get.call_count == 1

        # Changing plex_url should invalidate the cache
        client.post(
            "/api/settings",
            headers=_api_headers(),
            json={"plex_url": "http://new-plex:32400"},
        )
        client.get(
            "/api/libraries?url=http://new-plex:32400&token=test-token",
            headers=_api_headers(),
        )
        assert mock_get.call_count == 2
        assert mock_get.call_args_list[1].args[0].startswith("http://new-plex:32400")


# ---------------------------------------------------------------------------
# Library type classification (pure function)
# ---------------------------------------------------------------------------


class TestClassifyLibraryType:
    """Test classify_library_type() library-type derivation."""

    def test_movie_section_returns_movie(self):
        from media_preview_generator.web.routes.api_libraries import classify_library_type

        assert classify_library_type("movie", "tv.plex.agents.movie") == "movie"

    def test_movie_with_none_agent_returns_other_videos(self):
        from media_preview_generator.web.routes.api_libraries import classify_library_type

        assert classify_library_type("movie", "com.plexapp.agents.none") == "other_videos"

    def test_show_section_returns_show(self):
        from media_preview_generator.web.routes.api_libraries import classify_library_type

        assert classify_library_type("show", "tv.plex.agents.series") == "show"

    def test_show_with_sportarr_agent_returns_sports(self):
        from media_preview_generator.web.routes.api_libraries import classify_library_type

        assert classify_library_type("show", "dev.sportarr.agents.sports") == "sports"

    def test_show_with_sportscanner_agent_returns_sports(self):
        from media_preview_generator.web.routes.api_libraries import classify_library_type

        assert classify_library_type("show", "com.plexapp.agents.sportscanner") == "sports"

    def test_show_sports_pattern_is_case_insensitive(self):
        from media_preview_generator.web.routes.api_libraries import classify_library_type

        assert classify_library_type("show", "SportArr.Main") == "sports"

    def test_show_with_none_agent_falls_through_to_show(self):
        from media_preview_generator.web.routes.api_libraries import classify_library_type

        # agent=None should not crash and should fall through to plain "show"
        assert classify_library_type("show", None) == "show"

    def test_unknown_section_type_passes_through(self):
        from media_preview_generator.web.routes.api_libraries import classify_library_type

        assert classify_library_type("photo", "agent.photos") == "photo"


# ---------------------------------------------------------------------------
# Version info helper (_get_version_info) — install-type + TTL cache
# ---------------------------------------------------------------------------


class TestGetVersionInfo:
    """Test _get_version_info() install-type detection and TTL caching."""

    @pytest.fixture(autouse=True)
    def _reset_version_cache(self):
        """Reset module-level version cache around every test."""
        from media_preview_generator.web.routes import api_system as api_sys

        api_sys._version_cache["result"] = None
        api_sys._version_cache["fetched_at"] = 0.0
        yield
        api_sys._version_cache["result"] = None
        api_sys._version_cache["fetched_at"] = 0.0

    def test_local_docker_when_git_env_is_unknown(self, monkeypatch):
        """GIT_BRANCH=unknown + GIT_SHA=unknown → local_docker install_type."""
        monkeypatch.setenv("GIT_BRANCH", "unknown")
        monkeypatch.setenv("GIT_SHA", "unknown")
        monkeypatch.setattr(
            "media_preview_generator.version_check.get_latest_github_release",
            lambda: "3.4.1",
        )

        from media_preview_generator.web.routes.api_system import _get_version_info

        result = _get_version_info()

        assert result["install_type"] == "local_docker"
        assert result["current_version"] == "local build"
        assert result["latest_version"] == "3.4.1"
        assert result["update_available"] is False

    def test_docker_release_with_update_available(self, monkeypatch):
        """GIT_BRANCH=3.4.0 + newer release on GitHub → update_available=True."""
        monkeypatch.setenv("GIT_BRANCH", "3.4.0")
        monkeypatch.setenv("GIT_SHA", "abc1234")
        monkeypatch.setattr(
            "media_preview_generator.version_check.get_latest_github_release",
            lambda: "3.4.1",
        )

        from media_preview_generator.web.routes.api_system import _get_version_info

        result = _get_version_info()

        assert result["install_type"] == "docker"
        assert result["current_version"] == "3.4.0"
        assert result["latest_version"] == "3.4.1"
        assert result["update_available"] is True

    def test_docker_release_no_update_when_current_is_latest(self, monkeypatch):
        """GIT_BRANCH equal to latest release → update_available=False."""
        monkeypatch.setenv("GIT_BRANCH", "3.4.1")
        monkeypatch.setenv("GIT_SHA", "def5678")
        monkeypatch.setattr(
            "media_preview_generator.version_check.get_latest_github_release",
            lambda: "3.4.1",
        )

        from media_preview_generator.web.routes.api_system import _get_version_info

        result = _get_version_info()

        assert result["install_type"] == "docker"
        assert result["update_available"] is False
        # Audit fix — pin current_version too so the matrix matches the
        # sibling test_docker_release_with_update_available. A regression
        # that returned wrong current_version (but happened to also flip
        # update_available correctly) would have passed.
        assert result["current_version"] == "3.4.1"

    def test_dev_docker_when_branch_is_not_a_version(self, monkeypatch):
        """Non-version GIT_BRANCH + GIT_SHA → dev_docker, update when head differs."""
        monkeypatch.setenv("GIT_BRANCH", "dev")
        monkeypatch.setenv("GIT_SHA", "abc1234")
        monkeypatch.setattr(
            "media_preview_generator.version_check.get_branch_head_sha",
            lambda _branch: "def5678901",
        )

        from media_preview_generator.web.routes.api_system import _get_version_info

        result = _get_version_info()

        assert result["install_type"] == "dev_docker"
        assert result["current_version"] == "dev@abc1234"
        assert result["update_available"] is True

    def test_dev_docker_no_update_when_sha_matches_head(self, monkeypatch):
        """dev branch + current SHA is a prefix of head SHA → update_available=False."""
        monkeypatch.setenv("GIT_BRANCH", "dev")
        monkeypatch.setenv("GIT_SHA", "abc1234")
        # head starts with git_sha → already at HEAD
        monkeypatch.setattr(
            "media_preview_generator.version_check.get_branch_head_sha",
            lambda _branch: "abc1234567890",
        )

        from media_preview_generator.web.routes.api_system import _get_version_info

        result = _get_version_info()

        assert result["install_type"] == "dev_docker"
        assert result["update_available"] is False
        # Audit fix — pin current_version (matrix complete with sibling test).
        assert result["current_version"] == "dev@abc1234"

    def test_dev_docker_when_branch_is_main(self, monkeypatch):
        """GIT_BRANCH=main routes through dev_docker, same as other non-version branches."""
        monkeypatch.setenv("GIT_BRANCH", "main")
        monkeypatch.setenv("GIT_SHA", "4078c5d")
        monkeypatch.setattr(
            "media_preview_generator.version_check.get_branch_head_sha",
            lambda _branch: "ed07876fedcba",
        )

        from media_preview_generator.web.routes.api_system import _get_version_info

        result = _get_version_info()

        assert result["install_type"] == "dev_docker"
        assert result["current_version"] == "main@4078c5d"
        assert result["latest_version"] == "main@ed07876"
        assert result["update_available"] is True

    def test_pr_build_when_branch_starts_with_pr(self, monkeypatch):
        """GIT_BRANCH=pr-123 routes through pr_build: PR-123 vs latest release, no update banner."""
        monkeypatch.setenv("GIT_BRANCH", "pr-123")
        monkeypatch.setenv("GIT_SHA", "abc1234")
        monkeypatch.setattr(
            "media_preview_generator.version_check.get_latest_github_release",
            lambda: "3.7.2",
        )

        branch_head_calls: list[str] = []

        def _unexpected_branch_head(branch: str) -> str | None:
            branch_head_calls.append(branch)
            return None

        monkeypatch.setattr(
            "media_preview_generator.version_check.get_branch_head_sha",
            _unexpected_branch_head,
        )

        from media_preview_generator.web.routes.api_system import _get_version_info

        result = _get_version_info()

        assert result["install_type"] == "pr_build"
        assert result["current_version"] == "PR-123"
        assert result["latest_version"] == "3.7.2"
        assert result["update_available"] is False
        assert branch_head_calls == []

    def test_source_install_when_no_git_env(self, monkeypatch):
        """No GIT_BRANCH/GIT_SHA + not a docker env → source install_type."""
        monkeypatch.delenv("GIT_BRANCH", raising=False)
        monkeypatch.delenv("GIT_SHA", raising=False)
        monkeypatch.setattr(
            "media_preview_generator.utils.is_docker_environment",
            lambda: False,
        )
        monkeypatch.setattr(
            "media_preview_generator.version_check.get_current_version",
            lambda: "3.4.0",
        )
        monkeypatch.setattr(
            "media_preview_generator.version_check.get_latest_github_release",
            lambda: "3.4.1",
        )

        from media_preview_generator.web.routes.api_system import _get_version_info

        result = _get_version_info()

        assert result["install_type"] == "source"
        assert result["current_version"] == "3.4.0"
        assert result["update_available"] is True

    def test_cache_hit_returns_memoized_result(self, monkeypatch):
        """Second call within TTL returns cached result without re-invoking helpers."""
        monkeypatch.setenv("GIT_BRANCH", "unknown")
        monkeypatch.setenv("GIT_SHA", "unknown")

        call_count = [0]

        def counting_release():
            call_count[0] += 1
            return "3.4.1"

        monkeypatch.setattr(
            "media_preview_generator.version_check.get_latest_github_release",
            counting_release,
        )

        from media_preview_generator.web.routes.api_system import _get_version_info

        first = _get_version_info()
        second = _get_version_info()

        assert first == second
        assert call_count[0] == 1


# ---------------------------------------------------------------------------
# /api/plex/servers — connection-list transformation
# ---------------------------------------------------------------------------


class TestGetPlexServersConnectionList:
    """Test /api/plex/servers resource filtering and connection normalization."""

    def _configure_token(self):
        from media_preview_generator.web.settings_manager import get_settings_manager

        sm = get_settings_manager()
        sm.set("plex_token", "test-plex-token")

    def _mock_resources(self, mock_get, resources):
        mock_response = MagicMock()
        mock_response.json.return_value = resources
        mock_response.raise_for_status = MagicMock()
        mock_get.return_value = mock_response

    @patch("requests.get")
    def test_multi_connection_server_builds_normalized_list(self, mock_get, client):
        self._configure_token()
        self._mock_resources(
            mock_get,
            [
                {
                    "name": "Home Plex",
                    "clientIdentifier": "abc123",
                    "provides": "server",
                    "owned": True,
                    "connections": [
                        {
                            "protocol": "https",
                            "address": "192.168.1.10",
                            "port": 32400,
                            "uri": "https://192-168-1-10.hash.plex.direct:32400",
                            "local": True,
                            "relay": False,
                        },
                        {
                            "protocol": "https",
                            "address": "plex.example.com",
                            "port": 443,
                            "uri": "https://plex.example.com",
                            "local": False,
                            "relay": True,
                        },
                    ],
                }
            ],
        )

        resp = client.get("/api/plex/servers", headers=_api_headers())

        assert resp.status_code == 200
        data = resp.get_json()
        assert len(data["servers"]) == 1
        server = data["servers"][0]
        # Best connection is the local one
        assert server["host"] == "192.168.1.10"
        assert server["local"] is True
        assert server["ssl"] is True
        # All connections are preserved in the normalized list
        assert len(server["connections"]) == 2
        assert server["connections"][0]["local"] is True
        assert server["connections"][1]["relay"] is True

    @patch("requests.get")
    def test_missing_uri_falls_back_to_protocol_host_port(self, mock_get, client):
        self._configure_token()
        self._mock_resources(
            mock_get,
            [
                {
                    "name": "Plex",
                    "clientIdentifier": "xyz",
                    "provides": "server",
                    "owned": True,
                    "connections": [
                        {
                            "protocol": "http",
                            "address": "10.0.0.5",
                            "port": 32400,
                            "local": True,
                            "relay": False,
                        }
                    ],
                }
            ],
        )

        resp = client.get("/api/plex/servers", headers=_api_headers())

        data = resp.get_json()
        conn = data["servers"][0]["connections"][0]
        assert conn["uri"] == "http://10.0.0.5:32400"
        assert conn["ssl"] is False

    @patch("requests.get")
    def test_non_server_resources_are_filtered_out(self, mock_get, client):
        self._configure_token()
        self._mock_resources(
            mock_get,
            [
                {"name": "MyTV", "provides": "player", "connections": []},
                {
                    "name": "Plex",
                    "clientIdentifier": "xyz",
                    "provides": "server",
                    "connections": [
                        {
                            "protocol": "http",
                            "address": "10.0.0.5",
                            "port": 32400,
                            "uri": "http://10.0.0.5:32400",
                        }
                    ],
                },
            ],
        )

        resp = client.get("/api/plex/servers", headers=_api_headers())

        data = resp.get_json()
        assert len(data["servers"]) == 1
        assert data["servers"][0]["name"] == "Plex"

    @patch("requests.get")
    def test_server_with_no_connections_is_skipped(self, mock_get, client):
        self._configure_token()
        self._mock_resources(
            mock_get,
            [{"name": "Offline", "provides": "server", "connections": []}],
        )

        resp = client.get("/api/plex/servers", headers=_api_headers())

        assert resp.get_json()["servers"] == []

    @patch("requests.get")
    def test_protocol_inferred_from_uri_when_absent(self, mock_get, client):
        self._configure_token()
        self._mock_resources(
            mock_get,
            [
                {
                    "name": "Plex",
                    "clientIdentifier": "xyz",
                    "provides": "server",
                    "connections": [
                        {
                            "address": "host.example.com",
                            "port": 32400,
                            "uri": "https://host.example.com",
                            "local": False,
                            "relay": False,
                        }
                    ],
                }
            ],
        )

        resp = client.get("/api/plex/servers", headers=_api_headers())

        conn = resp.get_json()["servers"][0]["connections"][0]
        assert conn["protocol"] == "https"
        assert conn["ssl"] is True

    def test_missing_token_returns_401(self, client):
        from media_preview_generator.web.settings_manager import get_settings_manager

        sm = get_settings_manager()
        sm.delete("plex_token")
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("PLEX_TOKEN", None)
            resp = client.get("/api/plex/servers", headers=_api_headers())

        assert resp.status_code == 401


# ---------------------------------------------------------------------------
# /api/bif/search — multi-phase assembly
# ---------------------------------------------------------------------------


class TestBifSearchPhases:
    """Test /api/bif/search phase 1 (show expansion) and phase 2 (direct hits).

    Mocks at the HTTP boundary (``requests.get``) — patching the
    intra-module helpers ``_item_to_result`` / ``_fetch_show_episodes``
    would let bugs in those helpers slip past the test.
    """

    def _configure_plex(self):
        from media_preview_generator.web.settings_manager import get_settings_manager

        sm = get_settings_manager()
        sm.set("plex_url", "http://plex:32400")
        sm.set("plex_token", "test-plex-token")
        sm.set("plex_config_folder", "/config/plex")

    @staticmethod
    def _json_resp(payload):
        resp = MagicMock()
        resp.json.return_value = payload
        resp.raise_for_status = MagicMock()
        return resp

    @staticmethod
    def _xml_tree_resp():
        """Return an empty Plex XML tree response so _resolve_bif_for_item
        completes without finding a BIF (which is what we want for search
        result tests — they assert keys, not bif_path content)."""
        resp = MagicMock()
        resp.content = b"<MediaContainer></MediaContainer>"
        resp.raise_for_status = MagicMock()
        return resp

    def _build_dispatcher(self, hubs, episodes_by_show_key=None):
        """Return a side_effect that dispatches requests.get by URL.

        - ``/hubs/search`` -> hub list
        - ``/library/metadata/<id>/allLeaves`` -> episode list (per show)
        - ``/library/metadata/<id>/tree`` -> empty XML (no BIF)
        """
        episodes_by_show_key = episodes_by_show_key or {}

        def _dispatch(url, *args, **kwargs):
            if "/hubs/search" in url:
                return self._json_resp({"MediaContainer": {"Hub": hubs}})
            if url.endswith("/allLeaves"):
                # url is "<plex_url><show_key>/allLeaves"; strip the suffix.
                show_key = url[len("http://plex:32400") : -len("/allLeaves")]
                eps = episodes_by_show_key.get(show_key, [])
                return self._json_resp({"MediaContainer": {"Metadata": eps}})
            if url.endswith("/tree"):
                return self._xml_tree_resp()
            raise AssertionError(f"unexpected URL: {url}")

        return _dispatch

    @patch("requests.get")
    def test_season_filter_skips_phase_2_and_passes_filters_to_fetch(self, mock_get, client):
        """Query with ``S01E02`` expands the show hub but ignores episode/movie hubs.

        Filters are verified by feeding /allLeaves a 3-episode list spanning
        two seasons and asserting only the matching one is returned in the
        response — that's a real behaviour assertion, not "the helper got the
        right kwargs".
        """
        self._configure_plex()

        all_eps = [
            {
                "key": "/library/metadata/200",
                "title": "S1E1",
                "parentIndex": 1,
                "index": 1,
                "type": "episode",
                "grandparentTitle": "Show",
            },
            {
                "key": "/library/metadata/201",
                "title": "S1E2",
                "parentIndex": 1,
                "index": 2,
                "type": "episode",
                "grandparentTitle": "Show",
            },
            {
                "key": "/library/metadata/202",
                "title": "S2E1",
                "parentIndex": 2,
                "index": 1,
                "type": "episode",
                "grandparentTitle": "Show",
            },
        ]
        mock_get.side_effect = self._build_dispatcher(
            hubs=[
                {"type": "show", "Metadata": [{"ratingKey": "100", "title": "Show"}]},
                # episode hub must be ignored because season_filter is set.
                {
                    "type": "episode",
                    "Metadata": [
                        {"key": "/library/metadata/999", "title": "Skipped", "type": "episode"},
                    ],
                },
            ],
            episodes_by_show_key={"/library/metadata/100": all_eps},
        )

        resp = client.get("/api/bif/search?q=Show S01E02", headers=_api_headers())

        assert resp.status_code == 200
        # Only the S01E02 episode survives the filter; phase-2 episode hub is skipped.
        # Result dict has no "key" field, so identify by display title.
        titles = [r["title"] for r in resp.get_json()["results"]]
        assert titles == ["Show S01E02 - S1E2"]
        # Confirm the route did call /allLeaves for the show key (i.e. phase 1 ran).
        called_urls = [call.args[0] for call in mock_get.call_args_list]
        assert any(u.endswith("/library/metadata/100/allLeaves") for u in called_urls)
        # Confirm phase 2 did NOT call /tree for the skipped episode key.
        assert not any("/library/metadata/999/tree" in u for u in called_urls), (
            "phase-2 episode hub must be skipped when a season filter is active"
        )

    @patch("requests.get")
    def test_plain_query_includes_movie_and_episode_hubs(self, mock_get, client):
        self._configure_plex()
        mock_get.side_effect = self._build_dispatcher(
            hubs=[
                {
                    "type": "movie",
                    "Metadata": [{"key": "/library/metadata/10", "title": "MovieA", "type": "movie"}],
                },
                {
                    "type": "episode",
                    "Metadata": [
                        {
                            "key": "/library/metadata/11",
                            "title": "EpA",
                            "type": "episode",
                            "grandparentTitle": "Show",
                            "parentIndex": 1,
                            "index": 3,
                        }
                    ],
                },
            ]
        )

        resp = client.get("/api/bif/search?q=Inception", headers=_api_headers())

        results = resp.get_json()["results"]
        titles = [r["title"] for r in results]
        # Both phase-2 hubs flow through when there's no season filter.
        assert "MovieA" in titles
        assert "Show S01E03 - EpA" in titles
        # Verify each item triggered a /tree resolution (the BIF lookup path).
        called_urls = [call.args[0] for call in mock_get.call_args_list]
        assert any(u.endswith("/library/metadata/10/tree") for u in called_urls)
        assert any(u.endswith("/library/metadata/11/tree") for u in called_urls)

    @patch("requests.get")
    def test_duplicate_keys_are_deduped(self, mock_get, client):
        self._configure_plex()
        mock_get.side_effect = self._build_dispatcher(
            hubs=[
                {
                    "type": "movie",
                    "Metadata": [
                        {"key": "/library/metadata/1", "title": "Alpha", "type": "movie"},
                        {"key": "/library/metadata/1", "title": "Alpha", "type": "movie"},  # duplicate
                        {"key": "/library/metadata/2", "title": "Beta", "type": "movie"},
                    ],
                }
            ]
        )

        resp = client.get("/api/bif/search?q=Movie", headers=_api_headers())

        results = resp.get_json()["results"]
        # Dedup is keyed off the Plex item key — only two distinct results.
        assert len(results) == 2
        assert [r["title"] for r in results] == ["Alpha", "Beta"]
        # Tree was called once per unique key, not three times.
        called_urls = [call.args[0] for call in mock_get.call_args_list]
        tree_calls = [u for u in called_urls if u.endswith("/tree")]
        assert sum(1 for u in tree_calls if u.endswith("/metadata/1/tree")) == 1
        assert sum(1 for u in tree_calls if u.endswith("/metadata/2/tree")) == 1

    def test_short_query_returns_400(self, client):
        resp = client.get("/api/bif/search?q=a", headers=_api_headers())
        assert resp.status_code == 400
        assert "2 characters" in resp.get_json()["error"]

    def test_missing_plex_config_returns_400(self, client):
        from media_preview_generator.web.settings_manager import get_settings_manager

        sm = get_settings_manager()
        sm.delete("plex_url")
        sm.delete("plex_token")
        with patch.dict(os.environ, {}, clear=False):
            os.environ.pop("PLEX_URL", None)
            os.environ.pop("PLEX_TOKEN", None)
            resp = client.get("/api/bif/search?q=Inception", headers=_api_headers())
        assert resp.status_code == 400
        # Pin reason — bare 400 collides with the short-query path.
        body = resp.get_json()
        assert "Plex isn't set up yet" in body["error"]
        assert body["results"] == []

    @patch("requests.get")
    def test_plex_network_failure_returns_502(self, mock_get, client):
        import requests as req_mod

        self._configure_plex()
        mock_get.side_effect = req_mod.exceptions.ConnectionError("refused")

        resp = client.get("/api/bif/search?q=Inception", headers=_api_headers())

        assert resp.status_code == 502
        # Pin upstream-failure substring AND verify the Plex token from
        # the seeded settings doesn't get echoed back into the response
        # body (defence-in-depth: the route formats the exception into
        # the error message and we want to be sure no auth secret leaks).
        body = resp.get_json()
        assert "Couldn't search Plex" in body["error"]
        assert body["results"] == []
        raw = resp.data
        assert b"test-plex-token" not in raw, "Plex token leaked in 502 response body"


# ---------------------------------------------------------------------------
# Folder browser endpoint
# ---------------------------------------------------------------------------


class TestFolderBrowse:
    """Verify /api/system/browse safety + behaviour."""

    def test_browse_lists_subdirectories(self, client, tmp_path, monkeypatch):
        _allow_dev_tmp_path(monkeypatch)
        # Use a private subdir so the test fixture's "config/" sibling
        # (created by the autouse temp-config fixture) doesn't pollute results.
        sandbox = tmp_path / "browse_sandbox"
        sandbox.mkdir()
        (sandbox / "movies").mkdir()
        (sandbox / "tv").mkdir()
        (sandbox / "readme.txt").write_text("ignored")

        resp = client.get(
            f"/api/system/browse?path={sandbox}",
            headers=_api_headers(),
        )
        assert resp.status_code == 200
        body = resp.get_json()
        names = {e["name"] for e in body["entries"]}
        assert names == {"movies", "tv"}  # files filtered out

    def test_browse_hides_dot_dirs_by_default(self, client, tmp_path, monkeypatch):
        _allow_dev_tmp_path(monkeypatch)
        sandbox = tmp_path / "dot_sandbox"
        sandbox.mkdir()
        (sandbox / ".secret").mkdir()
        (sandbox / "public").mkdir()

        resp = client.get(
            f"/api/system/browse?path={sandbox}",
            headers=_api_headers(),
        )
        assert {e["name"] for e in resp.get_json()["entries"]} == {"public"}

        resp = client.get(
            f"/api/system/browse?path={sandbox}&show_hidden=1",
            headers=_api_headers(),
        )
        assert {e["name"] for e in resp.get_json()["entries"]} == {".secret", "public"}

    def test_browse_includes_video_files_when_requested(self, client, tmp_path, monkeypatch):
        """``include_files=1`` (Manual Generation picker) surfaces video files
        alongside dirs and tags every entry with ``is_dir``. Non-video files
        (.nfo/.srt/artwork) stay filtered so the picker isn't drowned.
        """
        _allow_dev_tmp_path(monkeypatch)
        sandbox = tmp_path / "file_sandbox"
        sandbox.mkdir()
        (sandbox / "Season 01").mkdir()
        (sandbox / "episode.mkv").write_text("v")
        (sandbox / "movie.mp4").write_text("v")
        (sandbox / "poster.jpg").write_text("art")
        (sandbox / "subtitles.srt").write_text("sub")

        # Default: files omitted entirely.
        resp = client.get(f"/api/system/browse?path={sandbox}", headers=_api_headers())
        assert {e["name"] for e in resp.get_json()["entries"]} == {"Season 01"}

        # include_files=1: dirs + video files only, each carrying is_dir.
        resp = client.get(f"/api/system/browse?path={sandbox}&include_files=1", headers=_api_headers())
        assert resp.status_code == 200
        entries = resp.get_json()["entries"]
        by_name = {e["name"]: e for e in entries}
        assert set(by_name) == {"Season 01", "episode.mkv", "movie.mp4"}
        assert by_name["Season 01"]["is_dir"] is True
        assert by_name["episode.mkv"]["is_dir"] is False
        # Directories sort before files.
        assert entries[0]["name"] == "Season 01"

    def test_browse_rejects_relative_paths(self, client):
        resp = client.get("/api/system/browse?path=relative/dir", headers=_api_headers())
        assert resp.status_code == 400
        assert "absolute" in resp.get_json()["error"].lower()

    def test_browse_rejects_denylisted_paths(self, client):
        # /etc and /root added defence-in-depth — even with a valid
        # auth token, the folder picker shouldn't surface credential or
        # host-config dirs. /home is intentionally allowed (legitimate
        # mount target on many setups).
        for path in ("/proc", "/sys", "/dev", "/etc", "/root"):
            resp = client.get(
                f"/api/system/browse?path={path}",
                headers=_api_headers(),
            )
            assert resp.status_code == 403, f"{path} returned {resp.status_code}"

    def test_browse_404_on_missing_path(self, client):
        resp = client.get(
            "/api/system/browse?path=/nonexistent/path/zzz",
            headers=_api_headers(),
        )
        assert resp.status_code == 404
        # Pin reason — bare 404 collides with the denylist branch (403).
        body = resp.get_json()
        assert body["error"] == "Folder not found"
        assert body["entries"] == []


class TestMediaSearch:
    """/api/media/search — the Manual Generation typeahead backend.

    Fans ``search_suggestions`` across enabled servers, translates each hit's
    server-side paths to local container paths, and collapses identical hits
    that several servers report. Matrix: path mapping, multi-server dedup,
    server scope, disabled-server skipping, short-query guard.
    """

    @staticmethod
    def _cfg(server_id, name, *, enabled=True, mappings=None):
        from media_preview_generator.servers.base import ServerConfig, ServerType

        return ServerConfig(
            id=server_id,
            type=ServerType.PLEX,
            name=name,
            enabled=enabled,
            url=f"http://{name}:32400",
            auth={"token": "t"},
            path_mappings=mappings or [],
        )

    class _FakeServer:
        def __init__(self, server_id, suggestions, call_log):
            self._id = server_id
            self._suggestions = suggestions
            self._call_log = call_log

        def search_suggestions(self, query, limit=20):
            self._call_log.append(self._id)
            return self._suggestions

    @classmethod
    def _registry(cls, entries, call_log):
        """Build a fake ServerRegistry. ``entries`` = [(cfg, suggestions)]."""
        configs = [cfg for cfg, _ in entries]
        servers = {cfg.id: cls._FakeServer(cfg.id, sugg, call_log) for cfg, sugg in entries}

        class _FakeRegistry:
            def configs(self):
                return configs

            def get(self, server_id):
                return servers.get(server_id)

        return _FakeRegistry()

    def _patch_registry(self, registry):
        return patch(
            "media_preview_generator.servers.ServerRegistry.from_settings",
            return_value=registry,
        )

    def test_short_query_returns_400(self, client):
        resp = client.get("/api/media/search?q=a", headers=_api_headers())
        assert resp.status_code == 400
        assert resp.get_json()["results"] == []

    def test_maps_remote_paths_to_local(self, client):
        from media_preview_generator.servers.base import MediaSuggestion

        cfg = self._cfg(
            "plex-1",
            "Plex",
            mappings=[{"remote_prefix": "/remote", "local_prefix": "/local"}],
        )
        sugg = [
            MediaSuggestion(
                kind="show",
                title="Ben 10",
                year=2005,
                remote_paths=("/remote/TV/Ben 10", "/remote2/TV/Ben 10"),
                child_count=52,
            )
        ]
        call_log = []
        with self._patch_registry(self._registry([(cfg, sugg)], call_log)):
            resp = client.get("/api/media/search?q=ben 10", headers=_api_headers())

        assert resp.status_code == 200
        results = resp.get_json()["results"]
        assert len(results) == 1
        row = results[0]
        assert row["kind"] == "show"
        assert row["child_count"] == 52
        # First path mapped /remote→/local; second has no mapping so passes through.
        assert row["paths"] == ["/local/TV/Ben 10", "/remote2/TV/Ben 10"]
        assert [s["id"] for s in row["servers"]] == ["plex-1"]

    def test_dedups_identical_hits_across_servers(self, client):
        from media_preview_generator.servers.base import MediaSuggestion

        # Two servers expose the same disk, so both report the same local path.
        sugg = [
            MediaSuggestion(kind="movie", title="Inception", year=2010, remote_paths=("/data/Movies/Inception.mkv",))
        ]
        entries = [
            (self._cfg("plex-1", "PlexA"), list(sugg)),
            (self._cfg("plex-2", "PlexB"), list(sugg)),
        ]
        call_log = []
        with self._patch_registry(self._registry(entries, call_log)):
            resp = client.get("/api/media/search?q=inception", headers=_api_headers())

        results = resp.get_json()["results"]
        assert len(results) == 1, "identical hits from two servers must collapse to one row"
        assert sorted(s["id"] for s in results[0]["servers"]) == ["plex-1", "plex-2"]
        assert sorted(call_log) == ["plex-1", "plex-2"]

    def test_merges_same_show_despite_different_folder_granularity(self, client):
        """The real 3-vendor case (verified live): Plex returns a show with all
        disk folders in one row, while Jellyfin emits a separate row per folder.
        Keying on identity (not paths) must merge them into ONE row whose paths
        are the UNION, with the episode count back-filled from whichever vendor
        reported it.
        """
        from media_preview_generator.servers.base import MediaSuggestion

        plex_sugg = [
            MediaSuggestion(
                kind="show",
                title="Ben 10: Ultimate Alien",
                year=2010,
                remote_paths=("/disk/TV/Ben 10", "/disk2/TV/Ben 10", "/disk3/TV/Ben 10"),
                child_count=52,
            )
        ]
        # Jellyfin: three separate Series rows, one folder each, no child_count.
        jelly_sugg = [
            MediaSuggestion(kind="show", title="Ben 10: Ultimate Alien", year=2010, remote_paths=("/disk/TV/Ben 10",)),
            MediaSuggestion(kind="show", title="Ben 10: Ultimate Alien", year=2010, remote_paths=("/disk2/TV/Ben 10",)),
            MediaSuggestion(kind="show", title="Ben 10: Ultimate Alien", year=2010, remote_paths=("/disk3/TV/Ben 10",)),
        ]
        entries = [
            (self._cfg("plex-1", "Plex"), plex_sugg),
            (self._cfg("jelly-1", "Jelly"), jelly_sugg),
        ]
        call_log = []
        with self._patch_registry(self._registry(entries, call_log)):
            resp = client.get("/api/media/search?q=ben 10", headers=_api_headers())

        results = resp.get_json()["results"]
        shows = [r for r in results if r["kind"] == "show"]
        assert len(shows) == 1, f"one merged show row expected, got {len(shows)}: {shows}"
        row = shows[0]
        assert row["paths"] == ["/disk/TV/Ben 10", "/disk2/TV/Ben 10", "/disk3/TV/Ben 10"]
        assert sorted(s["id"] for s in row["servers"]) == ["jelly-1", "plex-1"]
        assert row["child_count"] == 52, "episode count must back-fill from Plex when Jellyfin omits it"

    def test_merges_same_show_when_one_vendor_omits_year(self, client):
        """Emby/Jellyfin frequently report ``year=None`` while Plex reports it.
        The merge must NOT key on year, or the same show splits into one row per
        vendor. Compatible-year merge collapses them and back-fills the year.
        """
        from media_preview_generator.servers.base import MediaSuggestion

        entries = [
            (
                self._cfg("plex-1", "Plex"),
                [
                    MediaSuggestion(
                        kind="show", title="Ben 10", year=2010, remote_paths=("/data/TV/Ben 10",), child_count=52
                    )
                ],
            ),
            (
                self._cfg("jelly-1", "Jelly"),
                [MediaSuggestion(kind="show", title="Ben 10", year=None, remote_paths=("/data/TV/Ben 10b",))],
            ),
        ]
        with self._patch_registry(self._registry(entries, [])):
            resp = client.get("/api/media/search?q=ben 10", headers=_api_headers())
        shows = [r for r in resp.get_json()["results"] if r["kind"] == "show"]
        assert len(shows) == 1, f"year=None must not split the row, got {shows}"
        assert shows[0]["year"] == 2010, "known year must back-fill the None side"
        assert sorted(s["id"] for s in shows[0]["servers"]) == ["jelly-1", "plex-1"]

    def test_keeps_distinct_items_with_same_title_different_known_years(self, client):
        """A remake (e.g. 1994 vs 2019) shares a title but is a different movie —
        when BOTH years are known and differ, the rows must stay separate.
        """
        from media_preview_generator.servers.base import MediaSuggestion

        entries = [
            (
                self._cfg("plex-1", "Plex"),
                [
                    MediaSuggestion(
                        kind="movie", title="The Lion King", year=1994, remote_paths=("/data/M/LK1994.mkv",)
                    ),
                    MediaSuggestion(
                        kind="movie", title="The Lion King", year=2019, remote_paths=("/data/M/LK2019.mkv",)
                    ),
                ],
            ),
        ]
        with self._patch_registry(self._registry(entries, [])):
            resp = client.get("/api/media/search?q=lion king", headers=_api_headers())
        movies = [r for r in resp.get_json()["results"] if r["kind"] == "movie"]
        assert {m["year"] for m in movies} == {1994, 2019}, f"distinct-year remakes must not merge, got {movies}"

    def test_each_clip_keeps_its_own_row_when_titles_repeat(self, client):
        """Every phone has an ``IMG_0001``. A clip merges only with the same file on another server."""
        from media_preview_generator.servers.base import MediaSuggestion

        def clip(path: str) -> MediaSuggestion:
            return MediaSuggestion(kind="clip", title="IMG_0001", year=2024, remote_paths=(path,))

        mum, dad = clip("/data/Photos/Mum/IMG_0001.MOV"), clip("/data/Photos/Dad/IMG_0001.MOV")
        film = MediaSuggestion(kind="movie", title="IMG_0001", year=2024, remote_paths=("/data/M/IMG_0001.mkv",))
        episode = MediaSuggestion(kind="episode", title="Img S01E01", remote_paths=("/data/TV/i.mkv",))
        entries = [
            (self._cfg("plex-1", "PlexA"), [episode, mum, dad, film]),
            (self._cfg("plex-2", "PlexB"), [mum]),
        ]
        with self._patch_registry(self._registry(entries, [])):
            resp = client.get("/api/media/search?q=IMG_0001", headers=_api_headers())

        rows = [(r["kind"], r["paths"], [s["id"] for s in r["servers"]]) for r in resp.get_json()["results"]]
        assert rows == [
            ("movie", list(film.remote_paths), ["plex-1"]),
            ("clip", list(mum.remote_paths), ["plex-1", "plex-2"]),
            ("clip", list(dad.remote_paths), ["plex-1"]),
            ("episode", list(episode.remote_paths), ["plex-1"]),
        ]

    def test_unions_all_local_candidates_from_path_mapping(self, client):
        """When a remote prefix maps to several local mounts, every candidate
        must reach the job — not just the first — or some episodes silently
        won't process on multi-mount setups.
        """
        from media_preview_generator.servers.base import MediaSuggestion

        cfg = self._cfg(
            "plex-1",
            "Plex",
            mappings=[
                {"remote_prefix": "/remote", "local_prefix": "/mnt/a"},
                {"remote_prefix": "/remote", "local_prefix": "/mnt/b"},
            ],
        )
        sugg = [MediaSuggestion(kind="show", title="Ben 10", year=2010, remote_paths=("/remote/TV/Ben 10",))]
        with self._patch_registry(self._registry([(cfg, sugg)], [])):
            resp = client.get("/api/media/search?q=ben 10", headers=_api_headers())
        row = resp.get_json()["results"][0]
        assert row["paths"] == ["/mnt/a/TV/Ben 10", "/mnt/b/TV/Ben 10"], (
            f"both mapped mounts must be kept, got {row['paths']}"
        )

    def test_plain_query_suppresses_episodes_whose_show_is_present(self, client):
        """Emby floods a plain show-name query with every episode (verified
        live). When the show itself is a result, those episode rows are noise —
        drop them. But an explicit S##E## query keeps the episode.
        """
        from media_preview_generator.servers.base import MediaSuggestion

        sugg = [
            MediaSuggestion(
                kind="show",
                title="Ben 10: Ultimate Alien",
                year=2010,
                remote_paths=("/data/TV/Ben 10",),
                child_count=52,
            ),
            MediaSuggestion(
                kind="episode", title="Ben 10: Ultimate Alien S01E01", remote_paths=("/data/TV/Ben 10/S01/E01.mkv",)
            ),
            MediaSuggestion(
                kind="episode", title="Ben 10: Ultimate Alien S01E02", remote_paths=("/data/TV/Ben 10/S01/E02.mkv",)
            ),
        ]
        cfg = self._cfg("emby-1", "Emby")

        # Plain query: only the show survives.
        with self._patch_registry(self._registry([(cfg, list(sugg))], [])):
            resp = client.get("/api/media/search?q=ben 10", headers=_api_headers())
        kinds = [r["kind"] for r in resp.get_json()["results"]]
        assert kinds == ["show"], f"episodes of a shown show must be suppressed, got {kinds}"

        # Explicit S##E##: the episode is what the user asked for, keep it.
        with self._patch_registry(self._registry([(cfg, list(sugg))], [])):
            resp = client.get("/api/media/search?q=ben 10 s01e01", headers=_api_headers())
        kinds = [r["kind"] for r in resp.get_json()["results"]]
        assert "episode" in kinds, f"explicit S##E## must keep the episode, got {kinds}"

    def test_server_scope_limits_search_to_one_server(self, client):
        from media_preview_generator.servers.base import MediaSuggestion

        entries = [
            (self._cfg("plex-1", "PlexA"), [MediaSuggestion(kind="movie", title="A", remote_paths=("/data/a.mkv",))]),
            (self._cfg("plex-2", "PlexB"), [MediaSuggestion(kind="movie", title="B", remote_paths=("/data/b.mkv",))]),
        ]
        call_log = []
        with self._patch_registry(self._registry(entries, call_log)):
            resp = client.get("/api/media/search?q=movie&server_id=plex-2", headers=_api_headers())

        results = resp.get_json()["results"]
        assert call_log == ["plex-2"], "scope must restrict the fan-out to the chosen server only"
        assert [s["id"] for row in results for s in row["servers"]] == ["plex-2"]

    def test_disabled_servers_are_skipped(self, client):
        from media_preview_generator.servers.base import MediaSuggestion

        entries = [
            (self._cfg("plex-1", "PlexA"), [MediaSuggestion(kind="movie", title="A", remote_paths=("/data/a.mkv",))]),
            (
                self._cfg("plex-2", "PlexB", enabled=False),
                [MediaSuggestion(kind="movie", title="B", remote_paths=("/data/b.mkv",))],
            ),
        ]
        call_log = []
        with self._patch_registry(self._registry(entries, call_log)):
            resp = client.get("/api/media/search?q=movie", headers=_api_headers())

        assert call_log == ["plex-1"], "disabled server must not be searched"
        results = resp.get_json()["results"]
        assert all(s["id"] != "plex-2" for row in results for s in row["servers"])

    def test_sorted_shows_then_movies_then_episodes(self, client):
        from media_preview_generator.servers.base import MediaSuggestion

        sugg = [
            MediaSuggestion(kind="episode", title="Ep", remote_paths=("/data/ep.mkv",)),
            MediaSuggestion(kind="show", title="Show", remote_paths=("/data/show",)),
            MediaSuggestion(kind="movie", title="Movie", remote_paths=("/data/movie.mkv",)),
        ]
        call_log = []
        with self._patch_registry(self._registry([(self._cfg("plex-1", "Plex"), sugg)], call_log)):
            resp = client.get("/api/media/search?q=anything", headers=_api_headers())

        kinds = [r["kind"] for r in resp.get_json()["results"]]
        assert kinds == ["show", "movie", "episode"]


# ---------------------------------------------------------------------------
# validate-plex-config-folder endpoint
# ---------------------------------------------------------------------------


class TestValidatePlexConfigFolder:
    """Validate the new structural check used by Servers > Edit Plex."""

    def test_valid_plex_structure_returns_shard_count(self, client, tmp_path, monkeypatch):
        plex_root = tmp_path / "plex"
        localhost = plex_root / "Media" / "localhost"
        localhost.mkdir(parents=True)
        for d in "0123456789abcdef":
            (localhost / d).mkdir()

        # PLEX_DATA_ROOT is captured into api_settings.py at import time;
        # rebinding the module-level attr there is what actually changes the
        # bound name the endpoint reads.
        from media_preview_generator.web.routes import api_settings

        monkeypatch.setattr(api_settings, "PLEX_DATA_ROOT", str(tmp_path))

        resp = client.post(
            "/api/settings/validate-plex-config-folder",
            headers=_api_headers(),
            json={"path": str(plex_root)},
        )
        body = resp.get_json()
        assert body["exists"] is True
        assert body["valid_plex_structure"] is True
        assert body["shard_count"] == 16
        assert "16 of 16" in body["detail"]

    def test_missing_media_folder_reports_clear_error(self, client, tmp_path, monkeypatch):
        not_plex = tmp_path / "random"
        not_plex.mkdir()
        from media_preview_generator.web.routes import api_settings

        monkeypatch.setattr(api_settings, "PLEX_DATA_ROOT", str(tmp_path))

        resp = client.post(
            "/api/settings/validate-plex-config-folder",
            headers=_api_headers(),
            json={"path": str(not_plex)},
        )
        body = resp.get_json()
        assert body["exists"] is True
        assert body["valid_plex_structure"] is False
        # Pin the exact production wording — substring "Media" was so
        # permissive that any error mentioning the word "media" passed.
        assert "No Media folder inside it" in body["error"], body["error"]
        assert "Is this the Plex config folder?" in body["error"], body["error"]

    def test_outside_root_existing_folder_suggests_docker_bind(self, client, tmp_path, monkeypatch):
        """When the typed path is a real folder but outside PLEX_DATA_ROOT,
        the error should explain the Docker mount instead of the previous
        confusing 'Path is outside the allowed Plex data root' line."""
        # PLEX_DATA_ROOT is somewhere ELSE; the typed path is a real
        # directory but cannot satisfy the root constraint.
        plex_root = tmp_path / "plex"
        plex_root.mkdir()
        outside = tmp_path / "config" / "plex"
        outside.mkdir(parents=True)

        from media_preview_generator.web.routes import api_settings

        monkeypatch.setattr(api_settings, "PLEX_DATA_ROOT", str(plex_root))

        resp = client.post(
            "/api/settings/validate-plex-config-folder",
            headers=_api_headers(),
            json={"path": str(outside)},
        )
        body = resp.get_json()
        # Folder *does* exist on disk (just not in the allowed root).
        assert body["exists"] is True
        assert body["valid_plex_structure"] is False
        # The error must surface the actual root path AND a Docker -v
        # example so the user knows how to fix it.
        assert str(plex_root) in body["error"]
        assert "-v" in body["error"]
        assert "outside the allowed" not in body["error"]  # old confusing wording

    def test_outside_root_nonexistent_folder_suggests_mount(self, client, tmp_path, monkeypatch):
        """Same constraint, different starting point: the typed path
        doesn't even exist on disk. Message should still tell the user
        the path must be inside PLEX_DATA_ROOT and how to mount it."""
        plex_root = tmp_path / "plex"
        plex_root.mkdir()

        from media_preview_generator.web.routes import api_settings

        monkeypatch.setattr(api_settings, "PLEX_DATA_ROOT", str(plex_root))

        resp = client.post(
            "/api/settings/validate-plex-config-folder",
            headers=_api_headers(),
            json={"path": "/definitely/not/a/real/path"},
        )
        body = resp.get_json()
        assert body["exists"] is False
        assert body["valid_plex_structure"] is False
        assert str(plex_root) in body["error"]
        assert "-v" in body["error"]


class TestValidateJellyfinConfigFolder:
    """Inline structural check used by Servers > Edit Jellyfin (off-media field).
    Mirrors the Plex validator; shares looks_like_jellyfin_config_dir."""

    def _post(self, client, path):
        return client.post(
            "/api/settings/validate-jellyfin-config-folder",
            headers=_api_headers(),
            json={"path": path},
        )

    def test_valid_jellyfin_config_dir(self, client, tmp_path):
        cfg = tmp_path / "jellyfin-config"
        (cfg / "data").mkdir(parents=True)  # the data/ marker
        body = self._post(client, str(cfg)).get_json()
        assert body["exists"] is True
        assert body["valid_jellyfin_structure"] is True
        assert body["writable"] is True
        assert body["error"] is None
        assert "Jellyfin config folder" in body["detail"]

    def test_valid_via_plugins_marker_only(self, client, tmp_path):
        cfg = tmp_path / "jf-cfg"
        (cfg / "plugins").mkdir(parents=True)  # leniency: plugins/ alone is enough
        body = self._post(client, str(cfg)).get_json()
        assert body["valid_jellyfin_structure"] is True

    def test_missing_folder_reports_not_found(self, client, tmp_path):
        body = self._post(client, str(tmp_path / "nope")).get_json()
        assert body["exists"] is False
        assert body["valid_jellyfin_structure"] is False
        assert "not found" in body["error"].lower()

    def test_wrong_folder_rejected_with_clear_error(self, client, tmp_path):
        """A real, writable dir that's a media folder (no Jellyfin markers) must
        be flagged — the exact mistake the user hit."""
        media = tmp_path / "Movies"
        media.mkdir()
        (media / "Movie.mkv").write_bytes(b"\x00")
        body = self._post(client, str(media)).get_json()
        assert body["exists"] is True
        assert body["valid_jellyfin_structure"] is False
        assert "doesn't look like Jellyfin's config folder" in body["error"]

    def test_empty_path_is_neutral(self, client):
        body = self._post(client, "").get_json()
        assert body["exists"] is False
        assert body["error"] is None  # neutral — no nag on an empty field

    @pytest.mark.skipif(
        hasattr(os, "geteuid") and os.geteuid() == 0,
        reason="root bypasses W_OK, so a read-only dir still reports writable",
    )
    def test_valid_structure_but_read_only_is_flagged(self, client, tmp_path):
        """The '/config mounted :ro' mistake: structure is right but not writable.
        Must report valid_structure=True, writable=False with a clear error."""
        cfg = tmp_path / "jf-ro"
        (cfg / "data").mkdir(parents=True)
        os.chmod(cfg, 0o555)
        try:
            body = self._post(client, str(cfg)).get_json()
        finally:
            os.chmod(cfg, 0o755)  # restore so tmp cleanup can remove it
        assert body["exists"] is True
        assert body["valid_jellyfin_structure"] is True
        assert body["writable"] is False
        assert "can't write to that folder" in body["error"].lower()


# ---------------------------------------------------------------------------
# Per-server Plex webhook endpoints
# ---------------------------------------------------------------------------


class TestPerServerPlexWebhook:
    """The status / register / unregister endpoints route by server_id."""

    def _seed_two_plex_servers(self):
        from media_preview_generator.web.settings_manager import get_settings_manager

        sm = get_settings_manager()
        sm.set(
            "media_servers",
            [
                {
                    "id": "plex-a",
                    "type": "plex",
                    "name": "Living Room",
                    "enabled": True,
                    "url": "http://a:32400",
                    "auth": {"method": "token", "token": "TOKEN-A"},
                    "output": {"adapter": "plex_bundle", "webhook_public_url": "https://a.example/api/webhooks/plex"},
                },
                {
                    "id": "plex-b",
                    "type": "plex",
                    "name": "Bedroom",
                    "enabled": True,
                    "url": "http://b:32400",
                    "auth": {"method": "token", "token": "TOKEN-B"},
                    "output": {"adapter": "plex_bundle"},
                },
            ],
        )

    def test_status_uses_per_server_token(self, client, monkeypatch):
        self._seed_two_plex_servers()
        seen = {}

        def fake_is_registered(token, url):
            seen["token"] = token
            seen["url"] = url
            return True

        from media_preview_generator.web import plex_webhook_registration as pwh

        monkeypatch.setattr(pwh, "is_registered", fake_is_registered)

        resp = client.get("/api/settings/plex_webhook/status?server_id=plex-a", headers=_api_headers())
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["server_id"] == "plex-a"
        assert body["server_name"] == "Living Room"
        assert body["registered_in_plex"] is True
        assert seen["token"] == "TOKEN-A"
        # The status probe runs against the recommended per-server URL
        # (path rebuilt; host preserved from the stored override). When
        # this probe succeeds we don't fall back to the legacy URL.
        assert seen["url"] == "https://a.example/api/webhooks/server/plex-a"

    def test_status_falls_back_to_legacy_url_for_registered_check(self, client, monkeypatch):
        """Legacy ``/api/webhooks/incoming`` registrations still show as Registered.

        The per-server URL is the *recommended* form going forward, but
        users who registered before this change have ``/incoming`` on
        plex.tv. We probe the recommended URL first (cheap) and fall
        back to the stored URL if the first probe says "no" — that way
        the badge stays accurate during the migration window.
        """
        self._seed_two_plex_servers()
        probes = []

        def fake_is_registered(token, url):
            probes.append(url)
            # First probe (recommended URL) fails; second (stored legacy) succeeds.
            return url.endswith("/api/webhooks/plex")

        from media_preview_generator.web import plex_webhook_registration as pwh

        monkeypatch.setattr(pwh, "is_registered", fake_is_registered)

        resp = client.get("/api/settings/plex_webhook/status?server_id=plex-a", headers=_api_headers())
        assert resp.status_code == 200
        assert resp.get_json()["registered_in_plex"] is True
        assert probes == [
            "https://a.example/api/webhooks/server/plex-a",
            "https://a.example/api/webhooks/plex",
        ], "must probe recommended URL first, then fall back to stored legacy URL"

    def test_register_persists_url_onto_target_server(self, client, monkeypatch):
        self._seed_two_plex_servers()
        from media_preview_generator.web import plex_webhook_registration as pwh
        from media_preview_generator.web.settings_manager import get_settings_manager

        seen = {}

        def fake_register(token, url, auth_token=None, *, server_id=None):
            seen["token"] = token
            seen["url"] = url
            seen["auth_token"] = auth_token
            seen["server_id"] = server_id
            return [url]

        monkeypatch.setattr(pwh, "register", fake_register)

        # The caller submits a legacy ``/api/webhooks/plex`` URL — the
        # path gets rebuilt to the per-server form on the backend while
        # the host (b.example) is preserved.
        resp = client.post(
            "/api/settings/plex_webhook/register",
            headers=_api_headers(),
            json={"server_id": "plex-b", "public_url": "https://b.example/api/webhooks/plex"},
        )
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["success"] is True
        assert body["server_id"] == "plex-b"
        assert seen["token"] == "TOKEN-B"
        # Path rebuilt to /api/webhooks/server/<id>; host preserved.
        assert seen["url"] == "https://b.example/api/webhooks/server/plex-b"
        # ``server_id`` kwarg dropped: the path encodes it. Passing it
        # would put a redundant ``&server_id=`` on the URL plex.tv stores.
        assert seen["server_id"] is None, (
            "server_id kwarg must NOT be passed to pwh.register — the per-server URL "
            "path already encodes it; query-param duplication is dead weight."
        )

        # Persisted URL matches what was registered on plex.tv (self-heal
        # to the per-server form). plex-a's untouched stored URL is the
        # legacy form because we only registered plex-b.
        servers = get_settings_manager().get("media_servers")
        plex_b = next(s for s in servers if s["id"] == "plex-b")
        assert plex_b["output"]["webhook_public_url"] == "https://b.example/api/webhooks/server/plex-b"
        plex_a = next(s for s in servers if s["id"] == "plex-a")
        assert plex_a["output"]["webhook_public_url"] == "https://a.example/api/webhooks/plex"

    def test_register_rebuilds_path_from_stored_url_when_input_empty(self, client, monkeypatch):
        """Empty ``public_url`` in the request → rebuild from stored URL's host.

        This is the self-heal path for existing installs: user opens
        the modal, the input is empty (or auto-filled with the
        recommended URL), they click Re-register. Backend must
        construct the per-server URL using the stored host so users
        with reverse proxies don't lose their custom DNS.
        """
        self._seed_two_plex_servers()
        from media_preview_generator.web import plex_webhook_registration as pwh

        seen = {}

        def fake_register(token, url, auth_token=None, *, server_id=None):
            seen["url"] = url
            return [url]

        monkeypatch.setattr(pwh, "register", fake_register)

        # No public_url in the payload — backend must pull host from stored
        # URL (which is the legacy ``/api/webhooks/plex`` form) and rebuild.
        resp = client.post(
            "/api/settings/plex_webhook/register",
            headers=_api_headers(),
            json={"server_id": "plex-a"},
        )
        assert resp.status_code == 200
        assert seen["url"] == "https://a.example/api/webhooks/server/plex-a"

    def test_register_falls_back_to_request_host_when_no_stored_url(self, client, monkeypatch):
        """No stored URL + no input → use the request host as the source.

        Covers freshly-added servers whose ``output.webhook_public_url``
        hasn't been written yet (plex-b in this fixture).
        """
        self._seed_two_plex_servers()
        from media_preview_generator.web import plex_webhook_registration as pwh

        seen = {}

        def fake_register(token, url, auth_token=None, *, server_id=None):
            seen["url"] = url
            return [url]

        monkeypatch.setattr(pwh, "register", fake_register)

        resp = client.post(
            "/api/settings/plex_webhook/register",
            headers=_api_headers(),
            json={"server_id": "plex-b"},
        )
        assert resp.status_code == 200
        # Flask test client request.host_url is "http://localhost/" by default.
        assert seen["url"].endswith("/api/webhooks/server/plex-b"), f"expected per-server path; got {seen['url']!r}"

    @pytest.mark.parametrize(
        ("setup_complete", "authenticated", "public_url", "expected"),
        [
            (False, False, "http://localhost/api/webhooks/plex", 200),
            (False, False, "https://evil.example/api/webhooks/plex", 403),
            (False, True, "https://other.example/api/webhooks/plex", 200),
        ],
    )
    def test_register_host_check_before_setup(
        self, client, monkeypatch, setup_complete, authenticated, public_url, expected
    ):
        self._seed_two_plex_servers()
        from media_preview_generator.web import plex_webhook_registration as pwh
        from media_preview_generator.web.routes import api_plex_webhook
        from media_preview_generator.web.settings_manager import get_settings_manager

        monkeypatch.setattr(pwh, "register", lambda token, url, auth_token=None, **kw: [url])
        monkeypatch.setattr(get_settings_manager(), "is_setup_complete", lambda: setup_complete)
        monkeypatch.setattr(api_plex_webhook, "is_authenticated", lambda: authenticated)

        resp = client.post(
            "/api/settings/plex_webhook/register",
            headers=_api_headers(),
            json={"server_id": "plex-b", "public_url": public_url},
        )
        assert resp.status_code == expected
        if expected == 403:
            assert resp.get_json()["reason"] == "untrusted_host"

    def test_register_rejects_unknown_server(self, client):
        resp = client.post(
            "/api/settings/plex_webhook/register",
            headers=_api_headers(),
            json={"server_id": "does-not-exist"},
        )
        assert resp.status_code == 404
        assert resp.get_json()["reason"] == "server_not_found"

    def test_register_rejects_non_plex_server(self, client):
        from media_preview_generator.web.settings_manager import get_settings_manager

        get_settings_manager().set(
            "media_servers",
            [{"id": "emby-1", "type": "emby", "name": "Emby", "enabled": True, "url": "http://e", "auth": {}}],
        )
        resp = client.post(
            "/api/settings/plex_webhook/register",
            headers=_api_headers(),
            json={"server_id": "emby-1"},
        )
        assert resp.status_code == 400
        assert "Plex-only" in resp.get_json()["error"]


class TestBackupRestore:
    """J6 — /api/settings/backups + /restore handle multi-history backup snapshots."""

    def test_lists_timestamped_backups_newest_first(self, client, monkeypatch, tmp_path):
        """GET returns each managed file's full backup list, newest first."""
        from media_preview_generator.web.settings_manager import get_settings_manager

        sm = get_settings_manager()
        monkeypatch.setattr(sm, "config_dir", tmp_path)

        live = tmp_path / "settings.json"
        live.write_text('{"v": "live"}')
        os.utime(live, (1000, 1000))

        # Two timestamped backups + one legacy single .bak, all coexisting.
        b1 = tmp_path / "settings.json.20260101-100000.bak"
        b2 = tmp_path / "settings.json.20260201-100000.bak"
        legacy = tmp_path / "settings.json.bak"
        b1.write_text('{"v": "old"}')
        b2.write_text('{"v": "newer"}')
        legacy.write_text('{"v": "legacy"}')
        os.utime(b1, (1500, 1500))
        os.utime(b2, (3000, 3000))  # newest
        os.utime(legacy, (500, 500))

        resp = client.get("/api/settings/backups", headers=_api_headers())
        assert resp.status_code == 200
        rows = {r["name"]: r for r in resp.get_json()["files"]}
        backups = rows["settings.json"]["backups"]
        # Newest first: b2, b1, legacy
        assert [b["filename"] for b in backups] == [
            "settings.json.20260201-100000.bak",
            "settings.json.20260101-100000.bak",
            "settings.json.bak",
        ]
        assert backups[0]["legacy"] is False
        assert backups[2]["legacy"] is True
        # Most recent backup (b2 mtime=3000) is newer than live (mtime=1000).
        assert rows["settings.json"]["bak_newer"] is True
        assert rows["schedules.json"]["has_bak"] is False

    def test_restore_named_backup_overwrites_live(self, client, monkeypatch, tmp_path):
        """POST /restore copies the named backup over the live file and snapshots
        the old live contents into a fresh timestamped backup."""
        from media_preview_generator.web.settings_manager import get_settings_manager

        sm = get_settings_manager()
        monkeypatch.setattr(sm, "config_dir", tmp_path)

        live = tmp_path / "settings.json"
        live.write_text('{"label": "current"}')
        target_bak = tmp_path / "settings.json.20260101-100000.bak"
        target_bak.write_text('{"label": "from-january"}')

        resp = client.post(
            "/api/settings/backups/restore",
            headers=_api_headers(),
            json={"file": "settings.json", "backup": "settings.json.20260101-100000.bak"},
        )
        assert resp.status_code == 200
        assert resp.get_json()["success"] is True
        # Live now holds the chosen backup's contents.
        assert live.read_text() == '{"label": "from-january"}'
        # The named backup is preserved (point-in-time stays restorable again).
        assert target_bak.exists()
        # A fresh snapshot of the prior live contents was taken before overwrite.
        snapshots = [
            p
            for p in tmp_path.iterdir()
            if p.name.startswith("settings.json.") and p.name.endswith(".bak") and p.name != target_bak.name
        ]
        assert any(p.read_text() == '{"label": "current"}' for p in snapshots)

    def test_restore_reloads_settings_so_the_next_save_keeps_it(self, client, monkeypatch, tmp_path):
        """The manager holds settings in memory: after a restore it must re-read the file, else the next save
        writes the pre-restore values back over it."""
        from media_preview_generator.web.settings_manager import get_settings_manager

        sm = get_settings_manager()
        monkeypatch.setattr(sm, "config_dir", tmp_path)
        monkeypatch.setattr(sm, "settings_file", tmp_path / "settings.json")
        (tmp_path / "settings.json").write_text('{"log_retention_count": 9}')
        sm._settings = {"log_retention_count": 9}
        (tmp_path / "settings.json.20260101-100000.bak").write_text('{"log_retention_count": 3}')

        resp = client.post(
            "/api/settings/backups/restore",
            headers=_api_headers(),
            json={"file": "settings.json", "backup": "settings.json.20260101-100000.bak"},
        )
        assert resp.status_code == 200
        assert sm.get("log_retention_count") == 3
        sm.set("some_other_key", 1)
        assert '"log_retention_count": 3' in (tmp_path / "settings.json").read_text()

    def test_restores_within_one_second_keep_the_file_as_it_was_before_the_first(self, client, monkeypatch, tmp_path):
        """Two restores in one second: the snapshot of that second is the file before either (``utils.backup_file``),
        not the first restore's result written over it."""
        from datetime import datetime as _real_datetime

        from media_preview_generator import utils
        from media_preview_generator.web.settings_manager import get_settings_manager

        class _FrozenClock:
            @staticmethod
            def now(tz=None):
                return _real_datetime(2026, 9, 1, 12, 0, 0, tzinfo=tz)

        monkeypatch.setattr(utils, "datetime", _FrozenClock)
        monkeypatch.setattr(get_settings_manager(), "config_dir", tmp_path)
        live = tmp_path / "settings.json"
        live.write_text('{"label": "current"}')
        january = tmp_path / "settings.json.20260101-100000.bak"
        february = tmp_path / "settings.json.20260201-100000.bak"
        january.write_text('{"label": "from-january"}')
        february.write_text('{"label": "from-february"}')

        for backup in (january.name, february.name):
            resp = client.post(
                "/api/settings/backups/restore",
                headers=_api_headers(),
                json={"file": "settings.json", "backup": backup},
            )
            assert resp.status_code == 200, resp.get_json()

        assert live.read_text() == '{"label": "from-february"}'
        assert (tmp_path / "settings.json.20260901-120000.bak").read_text() == '{"label": "current"}'

    @pytest.mark.parametrize("trimmed_by", ["count", "age"])
    def test_the_backup_the_pre_restore_snapshot_trims_is_still_restored(self, client, trimmed_by):
        """The snapshot of the live file trims the backups past the number kept, or older than the age kept: the
        oldest of a full list, or one past that age, is the backup trimmed, and it is the one being restored."""
        from media_preview_generator.utils import timestamped_backups
        from media_preview_generator.web.settings_manager import get_settings_manager

        sm = get_settings_manager()
        keep = 3
        sm.apply_changes(
            updates={
                "config_backup_keep": keep,
                "config_backup_max_age_days": 1 if trimmed_by == "age" else 0,
                "log_retention_count": 7,
            }
        )
        live = os.path.join(str(sm.config_dir), "settings.json")
        for path in timestamped_backups(live):
            os.remove(path)
        now = time.time()
        names = []
        for i in range(keep if trimmed_by == "count" else 2):
            name = f"settings.json.202601{i + 1:02d}-100000.bak"
            path = os.path.join(str(sm.config_dir), name)
            with open(path, "w") as f:
                json.dump({**sm.get_all(), "log_retention_count": 100 + i}, f)
            # The oldest is two days old: past the age kept in the "age" case, merely the oldest in the other.
            made = now - 2 * 86400 if i == 0 else now - 60 + i
            os.utime(path, (made, made))
            names.append(name)

        resp = client.post(
            "/api/settings/backups/restore",
            headers=_api_headers(),
            json={"file": "settings.json", "backup": names[0]},
        )

        assert resp.status_code == 200, resp.get_json()
        assert sm.get("log_retention_count") == 100
        with open(live) as f:
            assert json.load(f)["log_retention_count"] == 100
        backups = timestamped_backups(live)
        assert len(backups) <= keep
        contents = []
        for path in backups:
            with open(path) as f:
                contents.append(json.load(f)["log_retention_count"])
        assert 7 in contents  # The snapshot to undo the restore with.

    def test_a_settings_restore_takes_the_schedule_lock_before_the_settings_lock(self, client, monkeypatch):
        """A pre-v4 settings.json's upgrade creates a schedule (schedule lock) while the restore holds the settings
        lock; a schedule save takes them the other way round, so the two could wait on each other for good."""
        from contextlib import contextmanager

        from media_preview_generator.web.scheduler import get_schedule_manager
        from media_preview_generator.web.settings_manager import get_settings_manager

        sm, manager = get_settings_manager(), get_schedule_manager()
        order: list[str] = []

        def recording(name, original):
            @contextmanager
            def locked():
                order.append(name)
                with original():
                    yield

            return locked

        monkeypatch.setattr(manager, "locked", recording("schedules", manager.locked))
        monkeypatch.setattr(sm, "locked", recording("settings", sm.locked))
        backup = "settings.json.20260101-100000.bak"
        with open(os.path.join(str(sm.config_dir), backup), "w") as f:
            json.dump(sm.get_all(), f)

        resp = client.post(
            "/api/settings/backups/restore", headers=_api_headers(), json={"file": "settings.json", "backup": backup}
        )

        assert resp.status_code == 200, resp.get_json()
        assert order[:2] == ["schedules", "settings"]

    def test_a_restored_schedules_backup_is_what_the_scheduler_then_runs(self, client):
        """The schedule manager keeps the schedules and their crons in memory: after a restore it must list and run
        the restored set (crons added, moved and removed to match it), and the next save must keep that set."""
        from media_preview_generator.web.scheduler import get_schedule_manager

        def create(name: str, **body) -> str:
            resp = client.post("/api/schedules", headers=_api_headers(), json={"name": name, **body})
            assert resp.status_code == 201, resp.get_json()
            return resp.get_json()["id"]

        def names() -> list[str]:
            listed = client.get("/api/schedules", headers=_api_headers()).get_json()["schedules"]
            return sorted(s["name"] for s in listed)

        kept = create("Kept", cron_expression="0 3 * * *", stop_time="07:00")
        off_later = create("Off later", interval_minutes=60)
        on_later = create("On later", cron_expression="0 1 * * *", enabled=False)
        create("Oops", interval_minutes=30)
        manager = get_schedule_manager()
        with open(manager.schedules_file) as f:
            schedules = json.load(f)["schedules"]
        schedules[kept].update(trigger_value="0 2 * * *", stop_time="")
        schedules[off_later]["enabled"] = False
        schedules[on_later].update(enabled=True, stop_time="05:00")
        backup = "schedules.json.20260101-100000.bak"
        with open(os.path.join(manager.config_dir, backup), "w") as f:
            json.dump({"schedules": {k: schedules[k] for k in (kept, off_later, on_later)}}, f)

        resp = client.post(
            "/api/settings/backups/restore",
            headers=_api_headers(),
            json={"file": "schedules.json", "backup": backup},
        )

        assert resp.status_code == 200, resp.get_json()
        assert names() == ["Kept", "Off later", "On later"]
        jobs = {job.id: job for job in manager.scheduler.get_jobs() if not job.id.startswith("__")}
        assert set(jobs) == {kept, on_later, f"{on_later}__stop"}
        assert {field.name: str(field) for field in jobs[kept].trigger.fields}["hour"] == "2"
        create("After", interval_minutes=15)
        with open(manager.schedules_file) as f:
            saved = sorted(s["name"] for s in json.load(f)["schedules"].values())
        assert saved == ["After", "Kept", "Off later", "On later"]

    def test_a_restored_webhook_history_backup_is_what_the_webhooks_page_then_shows(self, client, monkeypatch):
        """The webhook history is read into memory once at start-up: after a restore it must show the restored
        events, and the next webhook must add to them, not write the replaced ones back."""
        from collections import deque

        from media_preview_generator.web import webhooks

        monkeypatch.setattr(webhooks, "_webhook_history", deque(maxlen=webhooks._HISTORY_MAX))
        webhooks._add_history_entry(source="sonarr", event_type="Download", title="Kept", status="queued")
        live = str(webhooks._history_file_path())
        backup = "webhook_history.json.20260101-100000.bak"
        with open(live) as src, open(os.path.join(os.path.dirname(live), backup), "w") as dst:
            dst.write(src.read())
        webhooks._add_history_entry(source="sonarr", event_type="Download", title="Oops", status="queued")

        resp = client.post(
            "/api/settings/backups/restore",
            headers=_api_headers(),
            json={"file": "webhook_history.json", "backup": backup},
        )

        assert resp.status_code == 200, resp.get_json()
        events = client.get("/api/webhooks/history", headers=_api_headers()).get_json()["events"]
        assert [e["title"] for e in events] == ["Kept"]
        webhooks._add_history_entry(source="sonarr", event_type="Download", title="Next", status="queued")
        with open(live) as f:
            assert [e["title"] for e in json.load(f)] == ["Kept", "Next"]

    HELPER_URL = "http://plex-host.lan:9494"
    HELPER_KEY = "helper-key-123456"

    def _write_backup_from_5_1_0(self, config_dir) -> str:
        """A settings backup 5.1.0 wrote (schema 23): its Plex helper's address and key sit on the server."""
        agent = {"enabled": True, "url": self.HELPER_URL, "token": self.HELPER_KEY}
        server = {
            "id": "s1",
            "type": "plex",
            "name": "Home Plex",
            "enabled": True,
            "url": "http://plex:32400",
            "auth": {"method": "token", "token": "t" * 20},
            "libraries": [],
            "markers": {
                "enabled": True,
                "library_ids": None,
                "plex": {"db_write_confirmed_at": "2026-10-01T00:00:00+00:00", "agent": agent},
            },
        }
        name = "settings.json.20261014-030000.bak"
        with open(os.path.join(config_dir, name), "w") as f:
            json.dump({"_schema_version": 23, "setup_complete": True, "media_servers": [server]}, f)
        return name

    def test_a_backup_from_before_an_upgrade_is_brought_up_to_this_version(self, client):
        """Run as it was, a 5.1.0 backup's Plex helper is refused "no Plex database node" until a restart, and a
        save of its server meanwhile drops the helper's address and key for good."""
        from media_preview_generator.markers.publishers.plex_remote import node_refusal
        from media_preview_generator.markers.settings import load_server
        from media_preview_generator.upgrade import _CURRENT_SCHEMA_VERSION, run_migrations
        from media_preview_generator.web.settings_manager import SettingsManager, get_settings_manager

        sm = get_settings_manager()
        backup = self._write_backup_from_5_1_0(sm.config_dir)

        resp = client.post(
            "/api/settings/backups/restore",
            headers=_api_headers(),
            json={"file": "settings.json", "backup": backup},
        )
        assert resp.status_code == 200, resp.get_json()
        assert sm.get("_schema_version") == _CURRENT_SCHEMA_VERSION
        assert node_refusal(load_server(sm.get("media_servers")[0]["markers"], "plex")) is None

        stored = client.get("/api/servers/s1", headers=_api_headers()).get_json()
        resp = client.put("/api/servers/s1", headers=_api_headers(), json={"markers": stored["markers"]})
        assert resp.status_code == 200, resp.get_json()
        restarted = SettingsManager(config_dir=str(sm.config_dir))
        run_migrations(restarted)
        (node,) = restarted.nodes
        assert (node["url"], node["key"]) == (self.HELPER_URL, self.HELPER_KEY)
        assert restarted.get("media_servers")[0]["markers"]["plex"]["agent"] == {"enabled": True, "node_id": node["id"]}

    def test_a_restore_with_the_same_nodes_revision_is_seen_by_the_registry(self, client):
        """Undoing a restore can bring back other nodes at the same ``nodes_revision``; the registry must not keep
        checking and sending tasks to the machine settings no longer name."""
        from media_preview_generator.nodes import registry as reg
        from media_preview_generator.web.settings_manager import get_settings_manager

        def node(url):
            return {"id": "n1", "name": "nuc", "url": url, "key": "node-key-123456", "enabled": True}

        sm = get_settings_manager()
        registry = reg.NodeRegistry(record_uid=lambda *a: None, attempt_gap_s=0.0)
        reg.set_registry(registry)
        try:
            backup = "settings.json.20261015-010000.bak"
            snapshot = dict(sm.get_all(), nodes=[node("http://machine-a:9494")], nodes_revision=1)
            with open(os.path.join(sm.config_dir, backup), "w") as f:
                json.dump(snapshot, f)
            sm.update_nodes([node("http://machine-c:9494")])
            assert sm.nodes_revision == 1 and registry.views()[0].url == "http://machine-c:9494"

            resp = client.post(
                "/api/settings/backups/restore",
                headers=_api_headers(),
                json={"file": "settings.json", "backup": backup},
            )
            assert resp.status_code == 200, resp.get_json()
            assert registry.views()[0].url == sm.nodes[0]["url"] == "http://machine-a:9494"
        finally:
            reg.set_registry(None)

    def test_a_restore_forgets_the_cached_intro_and_credits_checks(self, client):
        """A server's cached check names only its Plex database node, which the restored file can move elsewhere."""
        from media_preview_generator.markers import inspect
        from media_preview_generator.web.settings_manager import get_settings_manager

        sm = get_settings_manager()
        backup = "settings.json.20261015-040000.bak"
        with open(os.path.join(sm.config_dir, backup), "w") as f:
            json.dump(sm.get_all(), f)
        inspect._CAPABILITY_CACHE._entries[("s1", "status")] = (0.0, "fingerprint", {"state": "ready"})

        resp = client.post(
            "/api/settings/backups/restore",
            headers=_api_headers(),
            json={"file": "settings.json", "backup": backup},
        )

        assert resp.status_code == 200, resp.get_json()
        assert inspect._CAPABILITY_CACHE._entries == {}

    def test_a_nodes_editor_opened_before_a_restore_is_told_the_nodes_changed(self, client):
        """The backup can hold other nodes at the revision the open editor loaded: its save must not land on them."""
        from media_preview_generator.web.settings_manager import NodesConflict, get_settings_manager

        def node(url):
            return {"id": "n1", "name": "nuc", "url": url, "key": "node-key-123456", "enabled": True}

        sm = get_settings_manager()
        backup = "settings.json.20261015-030000.bak"
        with open(os.path.join(sm.config_dir, backup), "w") as f:
            json.dump(dict(sm.get_all(), nodes=[node("http://machine-a:9494")], nodes_revision=1), f)
        loaded = sm.update_nodes([node("http://machine-c:9494")])  # the editor loads revision 1

        resp = client.post(
            "/api/settings/backups/restore",
            headers=_api_headers(),
            json={"file": "settings.json", "backup": backup},
        )

        assert resp.status_code == 200, resp.get_json()
        with pytest.raises(NodesConflict):
            sm.update_nodes([node("http://machine-c:9494")], expected_revision=loaded)
        assert sm.nodes[0]["url"] == "http://machine-a:9494"

    def test_a_restore_whose_update_fails_is_still_read_by_everything_that_read_the_old_file(self, client, monkeypatch):
        """The restored file is in place even when its migration fails: the config cache and the node registry must
        not go on with the settings it replaced."""
        from media_preview_generator import config as config_mod
        from media_preview_generator import upgrade
        from media_preview_generator.nodes import registry as reg
        from media_preview_generator.web.settings_manager import get_settings_manager

        def node(url):
            return {"id": "n1", "name": "nuc", "url": url, "key": "node-key-123456", "enabled": True}

        def failing_migrations(settings, **kwargs):
            raise RuntimeError("a migration broke")

        sm = get_settings_manager()
        registry = reg.NodeRegistry(record_uid=lambda *a: None, attempt_gap_s=0.0)
        reg.set_registry(registry)
        try:
            backup = "settings.json.20261015-020000.bak"
            snapshot = dict(sm.get_all(), nodes=[node("http://machine-a:9494")], _schema_version=23)
            with open(os.path.join(sm.config_dir, backup), "w") as f:
                json.dump(snapshot, f)
            sm.update_nodes([node("http://machine-c:9494")])
            assert registry.views()[0].url == "http://machine-c:9494"
            monkeypatch.setattr(upgrade, "run_migrations", failing_migrations)
            monkeypatch.setattr(config_mod, "_cached_config", object())

            resp = client.post(
                "/api/settings/backups/restore",
                headers=_api_headers(),
                json={"file": "settings.json", "backup": backup},
            )

            assert resp.status_code == 500
            assert "couldn't update it to this version: a migration broke" in resp.get_json()["error"]
            assert config_mod._cached_config is None
            assert registry.views()[0].url == "http://machine-a:9494"
        finally:
            reg.set_registry(None)

    def test_restore_defaults_to_newest_when_backup_param_omitted(self, client, monkeypatch, tmp_path):
        """Backwards-compat: restore without `backup` picks the newest snapshot."""
        from media_preview_generator.web.settings_manager import get_settings_manager

        sm = get_settings_manager()
        monkeypatch.setattr(sm, "config_dir", tmp_path)

        live = tmp_path / "settings.json"
        live.write_text('{"v": "live"}')
        b1 = tmp_path / "settings.json.20260101-100000.bak"
        b2 = tmp_path / "settings.json.20260201-100000.bak"
        b1.write_text('{"v": "older"}')
        b2.write_text('{"v": "newer"}')
        os.utime(b1, (1500, 1500))
        os.utime(b2, (3000, 3000))

        resp = client.post(
            "/api/settings/backups/restore",
            headers=_api_headers(),
            json={"file": "settings.json"},
        )
        assert resp.status_code == 200
        assert live.read_text() == '{"v": "newer"}'

    def test_restore_rejects_unknown_file(self, client):
        resp = client.post(
            "/api/settings/backups/restore",
            headers=_api_headers(),
            json={"file": "/etc/passwd"},
        )
        assert resp.status_code == 400
        # Security-relevant: pin reason — bare 400 collides with shape errors.
        body = resp.get_json()
        assert body["success"] is False
        assert "Refusing to restore unknown file" in body["error"]

    def test_restore_rejects_unknown_backup_name(self, client, monkeypatch, tmp_path):
        """Can't be talked into copying an arbitrary file by passing its basename."""
        from media_preview_generator.web.settings_manager import get_settings_manager

        sm = get_settings_manager()
        monkeypatch.setattr(sm, "config_dir", tmp_path)

        (tmp_path / "settings.json").write_text("{}")
        # Need at least one real backup so the endpoint gets past the "no backups" 404.
        (tmp_path / "settings.json.20260101-100000.bak").write_text("{}")

        resp = client.post(
            "/api/settings/backups/restore",
            headers=_api_headers(),
            json={"file": "settings.json", "backup": "passwd"},
        )
        assert resp.status_code == 404
        # Pin reason — bare 404 collides with the no-backups branch.
        body = resp.get_json()
        assert body["success"] is False
        assert "No backup named" in body["error"]

    def test_restore_404_when_no_backups(self, client, monkeypatch, tmp_path):
        from media_preview_generator.web.settings_manager import get_settings_manager

        sm = get_settings_manager()
        monkeypatch.setattr(sm, "config_dir", tmp_path)
        # Live file but no backups (timestamped or legacy).
        (tmp_path / "settings.json").write_text("{}")
        resp = client.post(
            "/api/settings/backups/restore",
            headers=_api_headers(),
            json={"file": "settings.json"},
        )
        assert resp.status_code == 404
        # Pin reason — bare 404 collides with the unknown-name branch above.
        body = resp.get_json()
        assert body["success"] is False
        assert "No backups available" in body["error"]

    def test_a_backup_a_newer_version_saved_is_refused_and_nothing_changes(self, client):
        """Put back, its next save would drop the fields this version doesn't know and the next start would refuse
        the file; the live settings must stay as they were."""
        from media_preview_generator.upgrade import _CURRENT_SCHEMA_VERSION
        from media_preview_generator.web.settings_manager import get_settings_manager

        sm = get_settings_manager()
        live = os.path.join(sm.config_dir, "settings.json")
        sm.set("log_retention_count", 9)
        with open(live) as f:
            before = f.read()
        backup = "settings.json.20261101-100000.bak"
        with open(os.path.join(sm.config_dir, backup), "w") as f:
            json.dump({"_schema_version": _CURRENT_SCHEMA_VERSION + 1, "log_retention_count": 3, "future": 1}, f)

        resp = client.post(
            "/api/settings/backups/restore",
            headers=_api_headers(),
            json={"file": "settings.json", "backup": backup},
        )

        assert resp.status_code == 409
        assert "saved by a newer version of the app" in resp.get_json()["error"]
        with open(live) as f:
            assert f.read() == before
        assert sm.get("log_retention_count") == 9

    @staticmethod
    def _anonymous_settings_answer_after_a_restart(config_dir: str) -> int:
        """GET /api/settings without signing in, on the app started again from ``config_dir``."""
        reset_settings_manager()
        restarted = create_app(config_dir=config_dir)
        restarted.config["TESTING"] = True
        return restarted.test_client().get("/api/settings").status_code

    @pytest.mark.parametrize(
        "contents",
        [
            pytest.param(None, id="cut-short"),
            pytest.param("[]", id="a-list"),
            pytest.param('"settings"', id="text"),
            pytest.param("null", id="null"),
        ],
    )
    def test_a_settings_backup_that_cant_be_read_is_refused_and_sign_in_stays_required(self, client, contents):
        """A backup cut short by a full disk was restored as a new install: no ``setup_complete``, so after the next
        start the setup pages (and the settings they save) answered without signing in."""
        from media_preview_generator.web.settings_manager import get_settings_manager

        sm = get_settings_manager()
        sm.set("log_retention_count", 9)
        live = os.path.join(sm.config_dir, "settings.json")
        with open(live) as f:
            before = f.read()
        backup = "settings.json.20261101-100000.bak"
        with open(os.path.join(sm.config_dir, backup), "w") as f:
            f.write(before[: len(before) // 2] if contents is None else contents)

        resp = client.post(
            "/api/settings/backups/restore", headers=_api_headers(), json={"file": "settings.json", "backup": backup}
        )

        assert resp.status_code == 409
        assert "can't be read" in resp.get_json()["error"]
        with open(live) as f:
            assert f.read() == before
        assert sm.get("log_retention_count") == 9
        assert client.application.test_client().get("/api/settings").status_code == 401
        assert self._anonymous_settings_answer_after_a_restart(str(sm.config_dir)) == 401

    @pytest.mark.parametrize(
        "contents",
        [
            pytest.param({"_env_migrated": True}, id="an-installs-first-backup"),
            pytest.param({}, id="empty"),
            pytest.param({"setup_complete": False, "_schema_version": _CURRENT_SCHEMA_VERSION}, id="setup-unfinished"),
        ],
    )
    def test_a_settings_restore_never_starts_setup_again(self, client, contents):
        """Until setup is finished its pages, and the settings they save, answer without signing in. Every install's
        first backup holds nothing but ``_env_migrated``, and the Backups list offers it."""
        from media_preview_generator.web.settings_manager import get_settings_manager

        sm = get_settings_manager()
        assert sm.is_setup_complete()
        backup = "settings.json.20260101-100000.bak"
        with open(os.path.join(sm.config_dir, backup), "w") as f:
            json.dump(contents, f)

        resp = client.post(
            "/api/settings/backups/restore", headers=_api_headers(), json={"file": "settings.json", "backup": backup}
        )

        assert resp.status_code == 200, resp.get_json()
        assert sm.is_setup_complete()
        with open(os.path.join(sm.config_dir, "settings.json")) as f:
            assert json.load(f)["setup_complete"] is True
        assert client.application.test_client().get("/api/settings").status_code == 401
        assert self._anonymous_settings_answer_after_a_restart(str(sm.config_dir)) == 401

    def test_a_restored_settings_file_that_cant_be_read_back_is_not_written_over(self, client, monkeypatch):
        """Migrated and saved, the nothing a failed read leaves would replace the restored file with a new install
        (no ``setup_complete``), open without signing in after the next start."""
        from media_preview_generator.web.settings_manager import get_settings_manager

        sm = get_settings_manager()
        live = os.path.join(sm.config_dir, "settings.json")
        backup = "settings.json.20260101-100000.bak"
        with open(os.path.join(sm.config_dir, backup), "w") as f:
            json.dump(sm.get_all(), f)
        read_back = sm.reload

        def reload_after_the_file_was_cut_short() -> None:
            with open(live, "r+") as f:
                f.truncate(10)
            read_back()

        monkeypatch.setattr(sm, "reload", reload_after_the_file_was_cut_short)

        resp = client.post(
            "/api/settings/backups/restore", headers=_api_headers(), json={"file": "settings.json", "backup": backup}
        )

        assert resp.status_code == 500
        assert "can't be read" in resp.get_json()["error"]
        with open(os.path.join(sm.config_dir, backup)) as f:
            cut_short = f.read()[:10]
        with open(live) as f:
            assert f.read() == cut_short
        assert sm.is_setup_complete()

    @pytest.mark.parametrize("finished_by", ["the-setup-flag", "a-configured-server"])
    def test_a_setup_progress_backup_is_refused_once_setup_is_finished(self, client, finished_by):
        """The wizard's progress is only kept while setup isn't finished: put back, a step in progress outranks a
        configured server and starts setup again, open without signing in."""
        from media_preview_generator.web.settings_manager import get_settings_manager

        sm = get_settings_manager()
        if finished_by == "a-configured-server":
            server = {
                "id": "s1",
                "type": "plex",
                "name": "Plex",
                "enabled": True,
                "url": "http://plex:32400",
                "auth": {"method": "token", "token": "t" * 20},
            }
            sm.apply_changes(updates={"media_servers": [server]}, deletes=["setup_complete"])
        assert sm.is_setup_complete()
        backup = "setup_state.json.20260101-100000.bak"
        with open(os.path.join(sm.config_dir, backup), "w") as f:
            json.dump({"step": 2, "data": {}}, f)

        resp = client.post(
            "/api/settings/backups/restore",
            headers=_api_headers(),
            json={"file": "setup_state.json", "backup": backup},
        )

        assert resp.status_code == 409
        assert "Setup is already finished" in resp.get_json()["error"]
        assert not os.path.exists(os.path.join(sm.config_dir, "setup_state.json"))
        assert sm.get_setup_step() == 0
        assert client.application.test_client().get("/api/settings").status_code == 401

    def test_a_setup_progress_backup_is_restored_while_setup_is_unfinished(self, client):
        from media_preview_generator.web.settings_manager import get_settings_manager

        sm = get_settings_manager()
        sm.apply_changes(deletes=["setup_complete"])
        assert not sm.is_setup_complete()
        backup = "setup_state.json.20260101-100000.bak"
        with open(os.path.join(sm.config_dir, backup), "w") as f:
            json.dump({"step": 2, "data": {"plex_url": "http://plex:32400"}}, f)

        resp = client.post(
            "/api/settings/backups/restore",
            headers=_api_headers(),
            json={"file": "setup_state.json", "backup": backup},
        )

        assert resp.status_code == 200, resp.get_json()
        assert sm.get_setup_step() == 2

    def test_a_setup_progress_backup_that_cant_be_read_is_refused(self, client):
        """Read as it was, a list put back made every setup page fail (``setup_state.get``)."""
        from media_preview_generator.web.settings_manager import get_settings_manager

        sm = get_settings_manager()
        sm.apply_changes(deletes=["setup_complete"])
        backup = "setup_state.json.20260101-100000.bak"
        with open(os.path.join(sm.config_dir, backup), "w") as f:
            f.write("[2]")

        resp = client.post(
            "/api/settings/backups/restore",
            headers=_api_headers(),
            json={"file": "setup_state.json", "backup": backup},
        )

        assert resp.status_code == 409
        assert "can't be read" in resp.get_json()["error"]
        assert client.get("/api/setup/status").status_code == 200

    @pytest.mark.parametrize(
        ("paused_live", "paused_backup"),
        [(True, False), (False, True), (True, True), (False, False)],
        ids=["resumed-by-the-restore", "paused-by-the-restore", "stays-paused", "stays-running"],
    )
    def test_a_restore_that_changes_the_pause_does_what_pause_or_resume_does(
        self, client, monkeypatch, paused_live, paused_backup
    ):
        """A pause saves settings.json, so the newest backup is the file from just before it. Restored, processing read
        "not paused", but the jobs the pause held stayed pending until the next Resume, and the dashboard wasn't told."""
        from media_preview_generator.web.jobs import get_job_manager
        from media_preview_generator.web.routes import job_runner
        from media_preview_generator.web.settings_manager import get_settings_manager

        sm = get_settings_manager()
        backup = "settings.json.20260101-100000.bak"
        reasons = ["manual"] if paused_backup else []
        with open(os.path.join(sm.config_dir, backup), "w") as f:
            json.dump(dict(sm.get_all(), processing_pause_reasons=reasons, processing_paused=paused_backup), f)
        sm.processing_paused = paused_live
        jm = get_job_manager()
        job = jm.create_job(library_name="Movies", config={})
        started: list[str] = []
        told: list[bool] = []
        monkeypatch.setattr(job_runner, "_start_job_async", lambda job_id, cfg=None: started.append(job_id))
        monkeypatch.setattr(jm, "emit_processing_paused_changed", told.append)

        resp = client.post(
            "/api/settings/backups/restore", headers=_api_headers(), json={"file": "settings.json", "backup": backup}
        )

        assert resp.status_code == 200, resp.get_json()
        assert sm.processing_paused is paused_backup
        assert told == ([paused_backup] if paused_live != paused_backup else [])
        assert started == ([job.id] if paused_live and not paused_backup else [])

    # Every minute of every week, in any time zone.
    ALWAYS_QUIET = {
        "enabled": True,
        "day_basis": "start",
        "windows": [{"start": "00:00", "end": "12:00"}, {"start": "12:00", "end": "00:00"}],
    }

    @staticmethod
    def _quiet_an_hour_six_hours_from_now() -> dict:
        from datetime import timedelta

        from media_preview_generator.worker_groups import local_now

        now = local_now()
        start, end = now + timedelta(hours=6), now + timedelta(hours=7)
        window = {"start": start.strftime("%H:%M"), "end": end.strftime("%H:%M")}
        return {"enabled": True, "day_basis": "start", "windows": [window]}

    @pytest.mark.parametrize(
        "case",
        ["restored-window-is-now", "restored-quiet-pause-has-ended", "restored-file-has-no-quiet-hours"],
    )
    def test_restored_quiet_hours_apply_at_once_as_at_start_up(self, client, monkeypatch, case):
        """Quiet hours pause and resume processing from a once-a-minute recheck that only a start-up or a quiet-hours
        save registered: restored quiet hours didn't pause processing, a restored quiet-hours pause never ended, and
        quiet hours the restore dropped went on pausing until a restart."""
        from media_preview_generator.web.jobs import get_job_manager
        from media_preview_generator.web.routes import job_runner
        from media_preview_generator.web.scheduler import (
            _QUIET_HOURS_RECHECK,
            get_schedule_manager,
            is_now_in_any_quiet_window,
        )
        from media_preview_generator.web.settings_manager import get_settings_manager

        sm = get_settings_manager()
        manager = get_schedule_manager()
        restored = dict(sm.get_all())
        if case == "restored-window-is-now":
            restored["quiet_hours"] = self.ALWAYS_QUIET
        elif case == "restored-quiet-pause-has-ended":
            restored.update(
                quiet_hours=self._quiet_an_hour_six_hours_from_now(),
                processing_pause_reasons=["quiet_hours"],
                processing_paused=True,
            )
        else:
            sm.set("quiet_hours", self.ALWAYS_QUIET)
            manager.apply_quiet_hours(self.ALWAYS_QUIET)
            assert manager.scheduler.get_job(_QUIET_HOURS_RECHECK) is not None
        sm.processing_paused = True  # what holds the pending job below
        backup = "settings.json.20260101-100000.bak"
        with open(os.path.join(sm.config_dir, backup), "w") as f:
            json.dump(restored, f)
        job = get_job_manager().create_job(library_name="Movies", config={})
        started: list[str] = []
        monkeypatch.setattr(job_runner, "_start_job_async", lambda job_id, cfg=None: started.append(job_id))

        resp = client.post(
            "/api/settings/backups/restore", headers=_api_headers(), json={"file": "settings.json", "backup": backup}
        )

        assert resp.status_code == 200, resp.get_json()
        quiet_now = case == "restored-window-is-now"
        assert is_now_in_any_quiet_window(sm.get("quiet_hours")) is quiet_now
        assert sm.processing_paused is quiet_now
        assert sm.processing_pause_reasons == (["quiet_hours"] if quiet_now else [])
        has_quiet_hours = case != "restored-file-has-no-quiet-hours"
        assert (manager.scheduler.get_job(_QUIET_HOURS_RECHECK) is not None) is has_quiet_hours
        assert started == ([] if quiet_now else [job.id])

    @pytest.mark.parametrize(
        ("live_urls", "kept"),
        [
            (["http://plex:32400"], True),
            (["http://plex:32400/"], True),
            (["http://other-plex:32400"], False),
            (["http://plex:32400", "http://plex-2:32400"], False),
        ],
        ids=["same-address", "trailing-slash", "another-address", "two-plex-servers"],
    )
    def test_a_restored_3x_backup_keeps_the_live_plex_servers_id(self, client, live_urls, kept):
        """A 3.x settings.json has no server list: restored, its upgrade built the same Plex server under a second
        random id, and the job history, webhook history and webhook address recorded since named no server."""
        from media_preview_generator.web.settings_manager import get_settings_manager

        sm = get_settings_manager()
        servers = [
            {
                "id": f"live-plex-{i}",
                "type": "plex",
                "name": f"Plex {i}",
                "enabled": True,
                "url": url,
                "auth": {"method": "token", "token": "t" * 20},
            }
            for i, url in enumerate(live_urls)
        ]
        sm.apply_changes(updates={"media_servers": servers})
        backup = "settings.json.20250101-100000.bak"
        with open(os.path.join(sm.config_dir, backup), "w") as f:
            json.dump({"_schema_version": 6, "plex_url": "http://plex:32400", "plex_token": "p" * 20}, f)

        resp = client.post(
            "/api/settings/backups/restore", headers=_api_headers(), json={"file": "settings.json", "backup": backup}
        )

        assert resp.status_code == 200, resp.get_json()
        (restored,) = sm.get("media_servers")
        assert restored["url"] == "http://plex:32400"
        if kept:
            assert restored["id"] == "live-plex-0"
        else:
            assert restored["id"] not in {s["id"] for s in servers}

    @pytest.mark.parametrize(
        "contents",
        [
            pytest.param(None, id="cut-short"),
            pytest.param("[]", id="a-list"),
            pytest.param('{"schedules": []}', id="its-schedules-a-list"),
        ],
    )
    def test_a_schedules_backup_that_cant_be_read_is_refused_and_the_schedules_keep_running(self, client, contents):
        """Restored, it was read as no schedules: one cut short left their crons running with none listed (the next
        schedule save then stored none), and a list removed every cron."""
        from media_preview_generator.web.scheduler import get_schedule_manager

        resp = client.post(
            "/api/schedules", headers=_api_headers(), json={"name": "Nightly", "cron_expression": "0 3 * * *"}
        )
        assert resp.status_code == 201, resp.get_json()
        schedule_id = resp.get_json()["id"]
        manager = get_schedule_manager()
        with open(manager.schedules_file) as f:
            before = f.read()
        backup = "schedules.json.20260101-100000.bak"
        with open(os.path.join(manager.config_dir, backup), "w") as f:
            f.write(before[: len(before) // 2] if contents is None else contents)

        resp = client.post(
            "/api/settings/backups/restore", headers=_api_headers(), json={"file": "schedules.json", "backup": backup}
        )

        assert resp.status_code == 409
        assert "can't be read" in resp.get_json()["error"]
        with open(manager.schedules_file) as f:
            assert f.read() == before
        listed = client.get("/api/schedules", headers=_api_headers()).get_json()["schedules"]
        assert [s["name"] for s in listed] == ["Nightly"]
        assert manager.scheduler.get_job(schedule_id) is not None

    @pytest.mark.parametrize(
        "contents",
        [
            pytest.param('{"events": []}', id="an-object"),
            pytest.param("null", id="null"),
            pytest.param('[{"title": "Ki', id="cut-short"),
        ],
    )
    def test_a_webhook_history_backup_that_cant_be_read_is_refused(self, client, monkeypatch, contents):
        """Restored, it was ignored: the Webhooks page kept the events it replaced, the next event wrote them back
        over it, and the restore answered that it was restored."""
        from collections import deque

        from media_preview_generator.web import webhooks

        monkeypatch.setattr(webhooks, "_webhook_history", deque(maxlen=webhooks._HISTORY_MAX))
        webhooks._add_history_entry(source="sonarr", event_type="Download", title="Kept", status="queued")
        live = str(webhooks._history_file_path())
        with open(live) as f:
            before = f.read()
        backup = "webhook_history.json.20260101-100000.bak"
        with open(os.path.join(os.path.dirname(live), backup), "w") as f:
            f.write(contents)

        resp = client.post(
            "/api/settings/backups/restore",
            headers=_api_headers(),
            json={"file": "webhook_history.json", "backup": backup},
        )

        assert resp.status_code == 409
        assert "can't be read" in resp.get_json()["error"]
        with open(live) as f:
            assert f.read() == before
        events = client.get("/api/webhooks/history", headers=_api_headers()).get_json()["events"]
        assert [e["title"] for e in events] == ["Kept"]

    def test_the_backups_list_marks_a_backup_that_cant_be_read(self, client):
        """A backup cut short is newer than the live file, so it was marked "backup is newer", inviting the restore."""
        from media_preview_generator.utils import timestamped_backups
        from media_preview_generator.web.settings_manager import get_settings_manager

        sm = get_settings_manager()
        live = os.path.join(sm.config_dir, "settings.json")
        for path in timestamped_backups(live):
            os.remove(path)
        os.utime(live, (1000, 1000))
        good, cut = "settings.json.20260101-100000.bak", "settings.json.20260201-100000.bak"
        with open(os.path.join(sm.config_dir, good), "w") as f:
            json.dump(sm.get_all(), f)
        with open(os.path.join(sm.config_dir, cut), "w") as f:
            f.write('{"setup_compl')
        os.utime(os.path.join(sm.config_dir, good), (500, 500))
        os.utime(os.path.join(sm.config_dir, cut), (3000, 3000))

        files = client.get("/api/settings/backups", headers=_api_headers()).get_json()["files"]

        row = next(f for f in files if f["name"] == "settings.json")
        assert {b["filename"]: b["readable"] for b in row["backups"]} == {good: True, cut: False}
        assert row["bak_newer"] is False


class TestSettingsManagerWebhookMigration:
    """Settings load migrates legacy global Plex webhook keys onto the Plex server."""

    def test_migration_moves_url_onto_plex_server(self, tmp_path):
        import json as _json

        from media_preview_generator.web.settings_manager import SettingsManager

        cfg = tmp_path / "config"
        cfg.mkdir()
        (cfg / "settings.json").write_text(
            _json.dumps(
                {
                    "plex_webhook_public_url": "http://legacy.example/api/webhooks/plex",
                    "plex_webhook_enabled": True,
                    "media_servers": [
                        {
                            "id": "plex-1",
                            "type": "plex",
                            "name": "Plex",
                            "enabled": True,
                            "url": "http://p:32400",
                            "auth": {},
                            "output": {"adapter": "plex_bundle"},
                        }
                    ],
                }
            )
        )

        sm = SettingsManager(config_dir=str(cfg))

        # Legacy keys gone
        assert sm.get("plex_webhook_public_url") is None
        assert sm.get("plex_webhook_enabled") is None
        # Migrated onto plex-1 output
        plex = sm.get("media_servers")[0]
        assert plex["output"]["webhook_public_url"] == "http://legacy.example/api/webhooks/plex"
        assert plex["output"]["webhook_enabled"] is True

    def test_migration_drops_keys_when_no_plex_server(self, tmp_path):
        import json as _json

        from media_preview_generator.web.settings_manager import SettingsManager

        cfg = tmp_path / "config"
        cfg.mkdir()
        (cfg / "settings.json").write_text(
            _json.dumps(
                {
                    "plex_webhook_public_url": "http://legacy/api/webhooks/plex",
                    "media_servers": [],
                }
            )
        )

        sm = SettingsManager(config_dir=str(cfg))
        assert sm.get("plex_webhook_public_url") is None
        assert sm.get("media_servers") == []


class TestFullScanFilterAPI:
    @pytest.mark.parametrize("endpoint", ["jobs", "schedules", "schedule_update"])
    @pytest.mark.parametrize(
        "config",
        [
            {"added_filter": "last_days", "added_last_days": True},
            {"added_filter": "last_days", "added_last_days": 0},
            {"added_filter": "last_days", "added_last_days": 10**100},
            {"added_filter": "date_range", "added_from": "2026-02-30", "added_to": "2026-03-01"},
            {"latest_seasons": 1.5},
            {"movie_year_from": 2026, "movie_year_to": 2025},
        ],
    )
    def test_rejects_invalid_filter_before_mutating_job_or_schedule(self, client, endpoint: str, config: dict) -> None:
        from media_preview_generator.web.jobs import get_job_manager
        from media_preview_generator.web.scheduler import get_schedule_manager

        manager = get_schedule_manager()
        old_schedule = manager.create_schedule(name="Original", cron_expression="0 3 * * *", enabled=False)
        before = manager.get_all_schedules()
        with patch("media_preview_generator.web.routes.api_jobs._start_job_async") as start:
            if endpoint == "schedule_update":
                response = client.put(
                    f"/api/schedules/{old_schedule['id']}", headers=_api_headers(), json={"config": config}
                )
            else:
                response = client.post(
                    f"/api/{endpoint}",
                    headers=_api_headers(),
                    json={"name": "Filtered", "cron_expression": "0 3 * * *", "config": config},
                )
        assert response.status_code == 400, response.get_json()
        assert response.get_json()["error"]
        start.assert_not_called()
        assert get_job_manager().get_all_jobs() == []
        assert manager.get_all_schedules() == before

    def test_valid_filter_config_roundtrips_job_overrides_and_schedule_edits(self, client) -> None:
        filters = {"added_filter": "last_days", "added_last_days": 30, "latest_seasons": 2, "movie_year_from": 2020}
        with patch("media_preview_generator.web.routes.api_jobs._start_job_async") as start:
            response = client.post("/api/jobs", headers=_api_headers(), json={"config": filters})
        assert response.status_code == 201, response.get_json()
        stored = response.get_json()["config"]
        overrides = start.call_args.args[1]
        for key, value in filters.items():
            assert stored[key] == overrides[key] == value
        assert stored["added_from"] is stored["added_to"] is stored["movie_year_to"] is None

        response = client.post(
            "/api/schedules",
            headers=_api_headers(),
            json={"name": "Filtered", "cron_expression": "0 3 * * *", "enabled": False, "config": filters},
        )
        assert response.status_code == 201, response.get_json()
        schedule = response.get_json()
        from media_preview_generator.scan_filters import FILTER_CONFIG_KEYS

        assert schedule["config"] == {
            **{key: stored[key] for key in FILTER_CONFIG_KEYS},
            "job_kinds": ["previews"],
            "job_type": "full_library",
        }
        reset = client.put(
            f"/api/schedules/{schedule['id']}",
            headers=_api_headers(),
            json={"config": {"added_filter": "all", "added_last_days": 30, "added_from": "invalid"}},
        )
        assert reset.status_code == 200, reset.get_json()
        reset_config = reset.get_json()["config"]
        assert reset_config["added_filter"] == "all"
        assert all(
            reset_config[key] is None
            for key in (
                "added_last_days",
                "added_from",
                "added_to",
                "latest_seasons",
                "movie_year_from",
                "movie_year_to",
            )
        )

    def test_recently_added_schedule_drops_full_scan_filters(self, client) -> None:
        response = client.post(
            "/api/schedules",
            headers=_api_headers(),
            json={
                "name": "Recent",
                "interval_minutes": 60,
                "enabled": False,
                "config": {
                    "job_type": "recently_added",
                    "lookback_hours": 1,
                    "latest_seasons": -1,
                    "added_filter": "last_days",
                    "added_last_days": False,
                },
            },
        )
        assert response.status_code == 201, response.get_json()
        assert response.get_json()["config"] == {
            "job_type": "recently_added",
            "lookback_hours": 1,
            "job_kinds": ["previews", "intro_credits", "loudness", "voice"],
        }

    def test_every_kind_keeps_whole_library_filters_and_bad_kinds_are_refused(self, client) -> None:
        body = {
            "name": "Markers",
            "interval_minutes": 60,
            "enabled": False,
            "config": {"job_kinds": ["loudness", "intro_credits"], "added_filter": "last_days", "added_last_days": 5},
        }
        response = client.post("/api/schedules", headers=_api_headers(), json=body)
        assert response.status_code == 201, response.get_json()
        config = response.get_json()["config"]
        assert config["job_kinds"] == ["intro_credits", "loudness"] and config["job_type"] == "full_library"
        assert config["added_filter"] == "last_days" and config["added_last_days"] == 5

        for bad in ([], ["previews", "bogus"], "previews"):
            body["config"] = {"job_kinds": bad}
            assert client.post("/api/schedules", headers=_api_headers(), json=body).status_code == 400


class TestQueueDiscoveryContracts:
    """Queue filters apply to the full visible set, before a page is selected."""

    def test_query_finds_off_page_jobs_with_filtered_totals_and_keeps_retry_children_hidden(self, client):
        from media_preview_generator.web.jobs import get_job_manager

        manager = get_job_manager()
        for index in range(5):
            manager.create_job(library_name=f"Other library {index}")
        first = manager.create_job(library_name="Needle movies")
        second = manager.create_job(library_name="Needle episodes")
        child = manager.create_job(library_name="Needle hidden attempt", config={"is_retry_attempt": True})
        default = client.get("/api/jobs?per_page=2", headers=_api_headers()).get_json()
        assert first.id not in {job["id"] for job in default["jobs"]}

        matched = client.get("/api/jobs?q=NEEDLE&per_page=1", headers=_api_headers()).get_json()
        assert matched["total"] == 2 and matched["pages"] == 2
        assert [job["id"] for job in matched["jobs"]] == [first.id]
        page_two = client.get("/api/jobs?q=needle&per_page=1&page=2", headers=_api_headers()).get_json()
        assert [job["id"] for job in page_two["jobs"]] == [second.id]
        all_attempts = client.get("/api/jobs?q=needle&include_retry_attempts=1", headers=_api_headers()).get_json()
        assert {job["id"] for job in all_attempts["jobs"]} == {first.id, second.id, child.id}
        assert client.get("/api/jobs/stats", headers=_api_headers()).get_json()["total"] == 7

    @pytest.mark.parametrize(
        ("kind", "source", "query"),
        [
            ("previews", "plex", "Plex Direct"),
            ("previews", "recently_added", "Recently Added"),
            ("previews", "scheduled_recently_added", "Scheduled scan"),
            ("previews", "version_rerun", "App update"),
            ("previews", "manual", "Video previews"),
            ("intro_credits", "manual", "Intro & Credits"),
            ("loudness", "manual", "Plex loudness"),
        ],
    )
    def test_query_matches_visible_source_and_kind_labels(self, client, kind, source, query):
        from media_preview_generator.web.jobs import get_job_manager

        manager = get_job_manager()
        wanted = manager.create_job(kind=kind, config={"source": source})
        other_kind = "loudness" if kind == "previews" else "previews"
        manager.create_job(kind=other_kind, config={"source": "sonarr"})
        response = client.get("/api/jobs", query_string={"q": query}, headers=_api_headers())
        assert response.status_code == 200
        assert [job["id"] for job in response.get_json()["jobs"]] == [wanted.id]
        assert response.get_json()["total"] == 1

    def test_status_and_query_combine_without_changing_statistics(self, client):
        from media_preview_generator.web.jobs import get_job_manager

        manager = get_job_manager()
        paused = manager.create_job(library_name="Movies")
        running = manager.create_job(library_name="Movies")
        complete = manager.create_job(library_name="Movies")
        manager.start_job(paused.id)
        manager.request_pause(paused.id)
        manager.start_job(running.id)
        manager.start_job(complete.id)
        manager.complete_job(complete.id)
        paused_rows = client.get("/api/jobs?q=movies&status=paused", headers=_api_headers()).get_json()
        assert [job["id"] for job in paused_rows["jobs"]] == [paused.id]
        running_rows = client.get("/api/jobs?q=movies&status=running", headers=_api_headers()).get_json()
        assert {job["id"] for job in running_rows["jobs"]} == {paused.id, running.id}
        assert running_rows["total"] == 2
        assert client.get("/api/jobs?status=nonsense", headers=_api_headers()).status_code == 400
        stats = client.get("/api/jobs/stats", headers=_api_headers()).get_json()
        assert stats["running"] == 2 and stats["completed"] == 1

    def test_worker_api_uses_actual_job_identity_and_live_pause_without_another_callback(self, client):
        from media_preview_generator.web.jobs import WorkerStatus, get_job_manager

        manager = get_job_manager()
        preview = manager.create_job(library_name="Movies", kind="previews")
        audio = manager.create_job(library_name="Audio", kind="loudness")
        manager.start_job(preview.id)
        manager.start_job(audio.id)
        for worker_id, job, path in [(1, preview, "/media/video.mkv"), (2, audio, "/media/audio.mkv")]:
            manager.update_worker_status(
                f"CPU_{worker_id}",
                WorkerStatus(worker_id=worker_id, status="processing", job_id=job.id, current_file=path),
            )
        manager.request_pause(audio.id)
        rows = client.get("/api/jobs/workers", headers=_api_headers()).get_json()["workers"]
        by_id = {row["job_id"]: row for row in rows}
        assert by_id[preview.id]["job_kind"] == "previews" and not by_id[preview.id]["paused"]
        # A pause by hand lets the running file finish (#452): the job is paused, the worker isn't frozen.
        assert by_id[audio.id]["job_kind"] == "loudness" and by_id[audio.id]["job_paused"]
        assert not by_id[audio.id]["paused"]
        assert by_id[audio.id]["current_file"] == "/media/audio.mkv"
        manager.request_pause(audio.id, by_schedule=True)
        manager.request_resume(audio.id)
        held = client.get("/api/jobs/workers", headers=_api_headers()).get_json()["workers"]
        assert next(row for row in held if row["job_id"] == audio.id)["paused"]
        manager.request_resume(audio.id, only_paused_by_schedule=True)
        resumed = client.get("/api/jobs/workers", headers=_api_headers()).get_json()["workers"]
        assert not next(row for row in resumed if row["job_id"] == audio.id)["paused"]
        # Updating an idle snapshot clears the former association without deleting the slot.
        manager.update_worker_status("CPU_2", WorkerStatus(worker_id=2, status="idle"))
        idle = client.get("/api/jobs/workers", headers=_api_headers()).get_json()["workers"]
        row = next(row for row in idle if row["worker_id"] == 2)
        assert row["job_id"] is None and row["job_kind"] is None and not row["paused"]
        assert row["current_file"] == ""


def _member(id, resource="cpu", device=None, count=2):
    return {
        "id": id,
        "resource": resource,
        "device": device,
        "count": count,
        "job_types": ["previews", "intro_credits"] if resource == "gpu" else ["previews", "loudness"],
    }


def _save_groups(*groups):
    """Save groups given as ``(id, [members])`` using the validated v22 shape."""
    from media_preview_generator.web.settings_manager import get_settings_manager

    get_settings_manager().update_worker_groups(
        [
            {"id": gid, "name": gid.title(), "enabled": True, "availability": {"mode": "always"}, "members": members}
            for gid, members in groups
        ]
    )


def _saved_counts():
    from media_preview_generator.web.settings_manager import get_settings_manager

    return {(g["id"], m["id"]): m["count"] for g in get_settings_manager().worker_groups for m in g["members"]}


class TestLegacyWorkerScalingWithMembers:
    """``/api/workers/add|remove`` pick the one member with that resource, or refuse with the candidates."""

    def test_unique_member_in_multi_member_group_is_scaled_and_reported(self, client):
        _save_groups(("off", [_member("g1", "gpu", "cuda:0", 3), _member("c1", count=10)]))
        with patch("media_preview_generator.web.routes.api_worker_groups.reconcile_group_settings", return_value=None):
            response = client.post("/api/workers/add", headers=_api_headers(), json={"worker_type": "CPU", "count": 1})
        assert response.status_code == 200
        body = response.get_json()
        assert (body["group_id"], body["member_id"], body["added"]) == ("off", "c1", 1)
        assert _saved_counts() == {("off", "g1"): 3, ("off", "c1"): 11}

    def test_several_matching_members_are_409_listing_group_and_member(self, client):
        _save_groups(("a", [_member("c1")]), ("b", [_member("c9", count=4)]))
        response = client.post("/api/workers/add", headers=_api_headers(), json={"worker_type": "CPU", "count": 1})
        assert response.status_code == 409
        body = response.get_json()
        assert body["members"] == [{"group_id": "a", "member_id": "c1"}, {"group_id": "b", "member_id": "c9"}]
        assert body["groups"] == ["a", "b"]
        assert _saved_counts() == {("a", "c1"): 2, ("b", "c9"): 4}

    def test_member_id_picks_one_of_several(self, client):
        _save_groups(("a", [_member("c1")]), ("b", [_member("c9", count=4)]))
        with patch("media_preview_generator.web.routes.api_worker_groups.reconcile_group_settings", return_value=None):
            response = client.post(
                "/api/workers/add",
                headers=_api_headers(),
                json={"worker_type": "CPU", "count": 1, "group_id": "b", "member_id": "c9"},
            )
        assert response.status_code == 200
        assert response.get_json()["member_id"] == "c9"
        assert _saved_counts() == {("a", "c1"): 2, ("b", "c9"): 5}

    def test_remove_below_one_in_multi_member_group_is_400(self, client):
        _save_groups(("off", [_member("g1", "gpu", "cuda:0", 3), _member("c1", count=1)]))
        response = client.post("/api/workers/remove", headers=_api_headers(), json={"worker_type": "CPU", "count": 1})
        assert response.status_code == 400
        assert _saved_counts()[("off", "c1")] == 1

    def test_remove_at_one_in_single_member_group_disables_it(self, client):
        from media_preview_generator.web.settings_manager import get_settings_manager

        _save_groups(("solo", [_member("m1", count=1)]))
        with patch("media_preview_generator.web.routes.api_worker_groups.reconcile_group_settings", return_value=None):
            response = client.post(
                "/api/workers/remove", headers=_api_headers(), json={"worker_type": "CPU", "count": 1}
            )
        assert response.status_code == 200
        assert get_settings_manager().worker_groups[0]["enabled"] is False

    def test_remove_reports_scheduled_from_the_members_own_snapshot_row(self, client):
        _save_groups(("off", [_member("g1", "gpu", "cuda:0", 3), _member("c1", count=4)]))
        pool = MagicMock()
        pool.member_snapshots.side_effect = [
            [
                {"group_id": "off", "member_id": "c1", "finishing": 0},
                {"group_id": "off", "member_id": "g1", "finishing": 5},
            ],
            [
                {"group_id": "off", "member_id": "c1", "finishing": 1},
                {"group_id": "off", "member_id": "g1", "finishing": 5},
            ],
        ]
        with (
            patch("media_preview_generator.web.routes.api_jobs._get_shared_worker_pool", return_value=pool),
            patch("media_preview_generator.web.routes.api_worker_groups.reconcile_group_settings", return_value=None),
        ):
            response = client.post(
                "/api/workers/remove", headers=_api_headers(), json={"worker_type": "CPU", "count": 1}
            )
        body = response.get_json()
        assert (body["removed"], body["scheduled_removal"], body["unavailable"]) == (0, 1, 0)
        assert _saved_counts()[("off", "c1")] == 3


class TestLegacySettingsCountsWithMembers:
    """``POST /api/settings`` legacy counts map to the unique matching member."""

    @pytest.fixture(autouse=True)
    def _no_live_reconcile(self):
        with patch("media_preview_generator.web.routes.api_worker_groups.reconcile_group_settings", return_value=None):
            yield

    def test_cpu_threads_sets_the_cpu_member_only(self, client):
        _save_groups(("off", [_member("g1", "gpu", "cuda:0", 3), _member("c1", count=10)]))
        assert client.post("/api/settings", headers=_api_headers(), json={"cpu_threads": 6}).status_code == 200
        assert _saved_counts() == {("off", "g1"): 3, ("off", "c1"): 6}

    def test_gpu_config_workers_sets_the_member_on_that_device(self, client):
        _save_groups(("off", [_member("g1", "gpu", "cuda:0", 3), _member("g2", "gpu", "cuda:1", 2)]))
        response = client.post(
            "/api/settings", headers=_api_headers(), json={"gpu_config": [{"device": "cuda:1", "workers": 5}]}
        )
        assert response.status_code == 200
        assert _saved_counts() == {("off", "g1"): 3, ("off", "g2"): 5}

    def test_gpu_config_disabled_disables_the_single_member_group(self, client):
        from media_preview_generator.web.settings_manager import get_settings_manager

        _save_groups(("solo", [_member("g1", "gpu", "cuda:0", 3)]))
        response = client.post(
            "/api/settings", headers=_api_headers(), json={"gpu_config": [{"device": "cuda:0", "enabled": False}]}
        )
        assert response.status_code == 200
        saved = get_settings_manager().worker_groups[0]
        assert saved["enabled"] is False
        assert saved["members"][0]["count"] == 3

    def test_no_matching_member_creates_a_one_member_group(self, client):
        from media_preview_generator.web.settings_manager import get_settings_manager

        _save_groups(("gpus", [_member("g1", "gpu", "cuda:0", 3)]))
        assert client.post("/api/settings", headers=_api_headers(), json={"cpu_threads": 4}).status_code == 200
        created = get_settings_manager().worker_groups[-1]
        assert (created["name"], created["enabled"]) == ("CPU workers", True)
        assert created["members"] == [
            {
                "id": "m1",
                "resource": "cpu",
                "device": None,
                "count": 4,
                "job_types": ["previews", "intro_credits", "loudness", "voice"],
            }
        ]

    def test_several_matching_members_are_refused_unchanged(self, client):
        _save_groups(("a", [_member("c1")]), ("b", [_member("c9", count=4)]))
        response = client.post("/api/settings", headers=_api_headers(), json={"cpu_threads": 1})
        assert response.status_code == 400
        assert "Several worker groups use this resource" in response.get_json()["error"]
        assert _saved_counts() == {("a", "c1"): 2, ("b", "c9"): 4}

    def test_zero_on_a_shared_group_member_is_refused(self, client):
        _save_groups(("off", [_member("g1", "gpu", "cuda:0", 3), _member("c1", count=10)]))
        response = client.post("/api/settings", headers=_api_headers(), json={"cpu_threads": 0})
        assert response.status_code == 400
        assert _saved_counts()[("off", "c1")] == 10


class TestLegacySettingsOnSharedGroups:
    """A group with several members is only changed under Workers; the legacy keys refuse and change nothing."""

    @pytest.fixture(autouse=True)
    def _no_live_reconcile(self):
        with patch("media_preview_generator.web.routes.api_worker_groups.reconcile_group_settings", return_value=None):
            yield

    def _save_shared(self, enabled=True):
        from media_preview_generator.web.settings_manager import get_settings_manager

        _save_groups(("off", [_member("g1", "gpu", "cuda:0", 3), _member("c1", count=10)]))
        if not enabled:
            groups = get_settings_manager().worker_groups
            groups[0]["enabled"] = False
            get_settings_manager().update_worker_groups(groups)

    @pytest.mark.parametrize("enabled", [True, False])
    def test_flipping_enabled_on_a_shared_group_is_refused_unchanged(self, client, enabled):
        from media_preview_generator.web.settings_manager import get_settings_manager

        self._save_shared(enabled=enabled)
        response = client.post(
            "/api/settings", headers=_api_headers(), json={"gpu_config": [{"device": "cuda:0", "enabled": not enabled}]}
        )
        assert response.status_code == 400
        assert get_settings_manager().worker_groups[0]["enabled"] is enabled
        assert _saved_counts() == {("off", "g1"): 3, ("off", "c1"): 10}

    def test_count_on_a_disabled_shared_group_does_not_enable_it(self, client):
        from media_preview_generator.web.settings_manager import get_settings_manager

        self._save_shared(enabled=False)
        response = client.post("/api/settings", headers=_api_headers(), json={"cpu_threads": 4})
        assert response.status_code == 400
        assert get_settings_manager().worker_groups[0]["enabled"] is False
        assert _saved_counts() == {("off", "g1"): 3, ("off", "c1"): 10}

    def test_count_on_an_enabled_shared_group_changes_that_member_and_keeps_it_enabled(self, client):
        from media_preview_generator.web.settings_manager import get_settings_manager

        self._save_shared()
        assert client.post("/api/settings", headers=_api_headers(), json={"cpu_threads": 4}).status_code == 200
        assert get_settings_manager().worker_groups[0]["enabled"] is True
        assert _saved_counts() == {("off", "g1"): 3, ("off", "c1"): 4}

    def test_unchanged_enabled_echo_on_a_shared_group_is_accepted(self, client):
        self._save_shared()
        response = client.post(
            "/api/settings",
            headers=_api_headers(),
            json={"gpu_config": [{"device": "cuda:0", "enabled": True, "workers": 3}]},
        )
        assert response.status_code == 200
        assert _saved_counts() == {("off", "g1"): 3, ("off", "c1"): 10}


class TestGetSettingsWorkerGroupsEcho:
    def test_single_member_groups_carry_the_flat_echo_and_shared_groups_do_not(self, client):
        _save_groups(
            ("solo", [_member("m1", "gpu", "cuda:0", 4)]),
            ("shared", [_member("c1", count=2), _member("g9", "gpu", "cuda:1", 1)]),
        )

        rows = {g["id"]: g for g in client.get("/api/settings", headers=_api_headers()).get_json()["worker_groups"]}

        assert (rows["solo"]["resource"], rows["solo"]["device"], rows["solo"]["count"]) == ("gpu", "cuda:0", 4)
        assert not {"resource", "device", "count", "job_types"} & rows["shared"].keys()


class TestIdleWorkerRowsPerMember:
    def test_synthesised_rows_carry_group_and_member_ids_per_member(self, app):
        from media_preview_generator.web.routes.api_jobs import _build_idle_workers_from_config

        _save_groups(("off", [_member("g1", "gpu", "cuda:0", 2), _member("c1", count=1)]))
        gpus = [{"device": "cuda:0", "name": "RTX", "type": "nvidia", "status": "ok"}]
        with patch("media_preview_generator.web.routes.api_jobs._ensure_gpu_cache", return_value=gpus):
            rows = _build_idle_workers_from_config()
        keys = [(r["group_id"], r["member_id"], r["worker_type"], r["worker_name"], r["slot_number"]) for r in rows]
        assert keys == [
            ("off", "g1", "GPU", "Off 1", 1),
            ("off", "g1", "GPU", "Off 2", 2),
            ("off", "c1", "CPU", "Off 1", 1),
        ]
        assert all(r["group_resource"] == ("gpu" if r["worker_type"] == "GPU" else "cpu") for r in rows)

    def test_member_with_missing_gpu_gets_no_rows_but_cpu_member_does(self, app):
        from media_preview_generator.web.routes.api_jobs import _build_idle_workers_from_config

        _save_groups(("off", [_member("g1", "gpu", "cuda:1", 2), _member("c1", count=1)]))
        with patch("media_preview_generator.web.routes.api_jobs._ensure_gpu_cache", return_value=[]):
            rows = _build_idle_workers_from_config()
        assert [(r["member_id"], r["worker_type"]) for r in rows] == [("c1", "CPU")]


class TestSettingsValueBounds:
    """A saved value that load_config rejects would stop every later job from starting, so Save refuses it."""

    @pytest.mark.parametrize(
        "payload",
        [
            {"thumbnail_interval": 0},
            {"thumbnail_interval": 61},
            {"thumbnail_quality": 11},
            {"ffmpeg_threads": 33},
            {"tonemap_algorithm": "bogus"},
            {"log_level": "LOUD"},
            {"log_level": 5},
        ],
    )
    def test_out_of_range_value_is_a_400(self, client, payload):
        resp = client.post("/api/settings", headers=_api_headers(), json=payload)
        assert resp.status_code == 400

    def test_non_numeric_frame_reuse_is_a_400(self, client):
        resp = client.post("/api/settings", headers=_api_headers(), json={"frame_reuse": {"ttl_minutes": "soon"}})
        assert resp.status_code == 400


class TestCreateJobLibraryPairs:
    """Library "1" on server A must not select library "1" on server B."""

    def _two_plex_servers(self):
        from media_preview_generator.web.settings_manager import get_settings_manager

        get_settings_manager().set(
            "media_servers",
            [
                {"id": sid, "type": "plex", "name": sid, "enabled": True, "url": "http://x", "auth": {"token": "t"}}
                for sid in ("plex-a", "plex-b")
            ],
        )

    def test_pairs_on_two_servers_create_one_unpinned_job_carrying_the_pairs(self, client):
        self._two_plex_servers()
        started = []
        with patch(
            "media_preview_generator.web.routes.api_jobs._start_job_async",
            side_effect=lambda job_id, overrides: started.append(overrides),
        ):
            resp = client.post(
                "/api/jobs",
                headers=_api_headers(),
                json={
                    "libraries": [
                        {"server_id": "plex-a", "library_id": "1"},
                        {"server_id": "plex-b", "library_id": "1"},
                        {"server_id": "plex-b", "library_id": "2"},
                        {"server_id": "plex-b", "library_id": "2"},
                    ]
                },
            )
        assert resp.status_code == 201
        assert "jobs" not in resp.get_json()
        assert len(started) == 1
        assert started[0]["libraries"] == [
            {"server_id": "plex-a", "library_id": "1"},
            {"server_id": "plex-b", "library_id": "1"},
            {"server_id": "plex-b", "library_id": "2"},
        ]
        assert "server_id" not in started[0]
        assert "selected_library_ids" not in started[0]
        job = resp.get_json()
        assert not job["server_id"]
        assert job["config"]["libraries"] == started[0]["libraries"]

    def test_pairs_on_one_server_stay_pinned(self, client):
        self._two_plex_servers()
        started = []
        with patch(
            "media_preview_generator.web.routes.api_jobs._start_job_async",
            side_effect=lambda job_id, overrides: started.append(overrides),
        ):
            resp = client.post(
                "/api/jobs",
                headers=_api_headers(),
                json={
                    "libraries": [
                        {"server_id": "plex-b", "library_id": "1"},
                        {"server_id": "plex-b", "library_id": "2"},
                    ]
                },
            )
        assert resp.status_code == 201
        assert len(started) == 1
        assert started[0]["server_id"] == "plex-b"
        assert started[0]["selected_library_ids"] == ["1", "2"]
        assert "libraries" not in started[0]

    @pytest.mark.parametrize("libraries", ["1", [{"server_id": "a"}], ["1"]])
    def test_malformed_pairs_are_a_400(self, client, libraries):
        resp = client.post("/api/jobs", headers=_api_headers(), json={"libraries": libraries})
        assert resp.status_code == 400

    def test_flat_library_ids_still_work(self, client):
        with patch("media_preview_generator.web.routes.api_jobs._start_job_async") as start:
            resp = client.post("/api/jobs", headers=_api_headers(), json={"library_ids": ["3"]})
        assert resp.status_code == 201
        assert start.call_args[0][1]["selected_library_ids"] == ["3"]

    def test_unknown_server_in_pairs_is_a_400(self, client):
        resp = client.post(
            "/api/jobs", headers=_api_headers(), json={"libraries": [{"server_id": "nope", "library_id": "1"}]}
        )
        assert resp.status_code == 400


def test_a_restore_without_a_name_takes_the_newest_backup_that_can_be_read(client, mock_auth_config):
    import json
    import os

    from media_preview_generator.web.settings_manager import get_settings_manager

    client.application.config["WTF_CSRF_ENABLED"] = False
    sm = get_settings_manager()
    sm.complete_setup()
    with client.session_transaction() as s:
        s["authenticated"] = True
    cfg = str(sm.config_dir)
    good = os.path.join(cfg, "settings.json.20260101-100000.bak")
    cut = os.path.join(cfg, "settings.json.20260102-100000.bak")
    with open(good, "w") as f:
        json.dump({"thumbnail_interval": 3, "setup_complete": True}, f)
    with open(cut, "w") as f:
        f.write('{"thumbnail_in')
    os.utime(good, (1_900_000_000, 1_900_000_000))
    os.utime(cut, (1_900_000_100, 1_900_000_100))
    r = client.post("/api/settings/backups/restore", json={"file": "settings.json"})
    assert r.status_code == 200, r.get_json()
    assert get_settings_manager().get("thumbnail_interval") == 3


class TestSettingsDefaultsAndPlexRoutesWithoutConfig:
    """Routes called on a fresh install, before any Plex server or token is saved."""

    def test_get_settings_defaults_on_a_fresh_install(self, client):
        data = client.get("/api/settings", headers=_api_headers()).get_json()

        assert data["plex_url"] == ""
        assert data["gpu_threads"] == 0
        assert data["thumbnail_interval"] == 10
        assert data["plex_token"] == ""

    def test_servers_without_a_token_return_401_with_an_empty_list(self, client, monkeypatch):
        from media_preview_generator.web.settings_manager import get_settings_manager

        monkeypatch.delenv("PLEX_TOKEN", raising=False)
        monkeypatch.delenv("PLEX_URL", raising=False)
        sm = get_settings_manager()
        sm.delete("plex_token")
        sm.delete("plex_url")

        resp = client.get("/api/plex/servers", headers=_api_headers())

        assert resp.status_code == 401
        body = resp.get_json()
        assert body["servers"] == []
        assert "token" in body["error"].lower()

    def test_libraries_without_a_server_return_400_with_an_empty_list(self, client, monkeypatch):
        from media_preview_generator.web.settings_manager import get_settings_manager

        monkeypatch.delenv("PLEX_TOKEN", raising=False)
        monkeypatch.delenv("PLEX_URL", raising=False)
        sm = get_settings_manager()
        sm.delete("plex_token")
        sm.delete("plex_url")

        resp = client.get("/api/plex/libraries", headers=_api_headers())

        assert resp.status_code == 400
        body = resp.get_json()
        assert body["libraries"] == []
        assert "Plex" in body["error"]

    def test_job_logs_for_an_unknown_job_return_404(self, client):
        assert client.get("/api/jobs/nonexistent-job-id/logs", headers=_api_headers()).status_code == 404

    @pytest.mark.parametrize("path", ["/api/jobs/some-job-id/logs", "/api/jobs/workers"])
    def test_job_logs_and_workers_require_auth(self, client, path):
        assert client.get(path).status_code == 401


class TestPlexPinCheck:
    """``/api/plex/auth/pin/<id>`` hands the plex.tv auth token to the client."""

    @staticmethod
    def _stub_plextv(monkeypatch, auth_token):
        import requests as _requests

        response = MagicMock()
        response.status_code = 200
        response.json.return_value = {"id": 12345, "code": "ABCD", "authToken": auth_token}
        monkeypatch.setattr(_requests, "get", lambda *a, **kw: response)

    def test_an_authenticated_pin_returns_the_token_the_wizard_saves(self, client, monkeypatch):
        """The multi-server wizard stores this token on the new server entry; without it the saved server has none."""
        self._stub_plextv(monkeypatch, "secret-plex-token-from-plextv")

        resp = client.get("/api/plex/auth/pin/12345", headers=_api_headers())

        assert resp.status_code == 200
        data = resp.get_json()
        assert data["authenticated"] is True
        assert data["auth_token"] == "secret-plex-token-from-plextv"

    def test_a_pin_plex_tv_has_not_authenticated_yet_returns_a_null_token(self, client, monkeypatch):
        self._stub_plextv(monkeypatch, None)

        resp = client.get("/api/plex/auth/pin/12345", headers=_api_headers())

        assert resp.status_code == 200
        data = resp.get_json()
        assert data["authenticated"] is False
        assert data["auth_token"] is None


class TestAuthTokenFunctions:
    """Token storage in ``web.auth``: env control, length and same-as-current rules, masking."""

    def test_is_token_env_controlled_follows_the_env_var(self, mock_auth_config, monkeypatch):
        from media_preview_generator.web.auth import is_token_env_controlled

        monkeypatch.delenv("WEB_AUTH_TOKEN", raising=False)
        assert is_token_env_controlled() is False
        monkeypatch.setenv("WEB_AUTH_TOKEN", "env-token-value")
        assert is_token_env_controlled() is True

    def test_set_auth_token_success(self, mock_auth_config, monkeypatch):
        monkeypatch.delenv("WEB_AUTH_TOKEN", raising=False)
        from media_preview_generator.web.auth import get_auth_token, set_auth_token

        result = set_auth_token("my-new-secure-token")

        assert result["success"] is True
        assert get_auth_token() == "my-new-secure-token"

    def test_set_auth_token_too_short(self, mock_auth_config, monkeypatch):
        monkeypatch.delenv("WEB_AUTH_TOKEN", raising=False)
        from media_preview_generator.web.auth import set_auth_token

        result = set_auth_token("short")

        assert result["success"] is False
        assert "at least 8 characters" in result["error"]

    def test_set_auth_token_env_locked(self, mock_auth_config, monkeypatch):
        monkeypatch.setenv("WEB_AUTH_TOKEN", "env-controlled-token")
        from media_preview_generator.web.auth import set_auth_token

        result = set_auth_token("my-new-token-123")

        assert result["success"] is False
        assert "environment variable" in result["error"]

    def test_set_auth_token_rejects_same_as_current(self, mock_auth_config, monkeypatch):
        """Setup wizard step 5 forces a new token away from the one printed in the Docker logs."""
        monkeypatch.delenv("WEB_AUTH_TOKEN", raising=False)
        from media_preview_generator.web.auth import get_auth_token, set_auth_token

        result = set_auth_token(get_auth_token())

        assert result["success"] is False
        assert "different from the current" in result["error"]

    def test_get_token_info_masks_the_config_token(self, mock_auth_config, monkeypatch):
        monkeypatch.delenv("WEB_AUTH_TOKEN", raising=False)
        from media_preview_generator.web.auth import get_token_info

        info = get_token_info()

        assert info["env_controlled"] is False
        assert info["source"] == "config"
        assert info["token"].startswith("*"), f"token leaked unmasked: {info['token']!r}"
        assert info["token_length"] >= 8

    def test_get_token_info_env_source_shows_only_the_last_four(self, mock_auth_config, monkeypatch):
        monkeypatch.setenv("WEB_AUTH_TOKEN", "env-token-12345")
        from media_preview_generator.web.auth import get_token_info

        info = get_token_info()

        assert info["env_controlled"] is True
        assert info["source"] == "environment"
        assert info["token"] == "****2345"
