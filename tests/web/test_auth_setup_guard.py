"""The API needs the access token before and after setup, and a set-up app never asks for a new one."""

import json

import pytest

from media_preview_generator.web import auth
from media_preview_generator.web.settings_manager import get_settings_manager
from tests.journeys.conftest import JOURNEY_TOKEN, build_journey_app


@pytest.fixture(autouse=True)
def _no_token_from_the_environment(monkeypatch):
    """``WEB_AUTH_TOKEN`` would win over the token these tests read back from auth.json."""
    monkeypatch.delenv("WEB_AUTH_TOKEN", raising=False)


@pytest.fixture
def flask_app(flask_app):
    flask_app.config["WTF_CSRF_ENABLED"] = False  # CSRF has its own tests: tests/web/test_csrf.py
    return flask_app


class TestSetupNotComplete:
    """The wizard's routes while setup is unfinished."""

    @pytest.mark.parametrize(
        ("method", "path", "body"),
        [
            ("GET", "/api/settings", None),
            ("GET", "/api/system/status", None),
            ("GET", "/api/setup/state", None),
            ("POST", "/api/setup/state", {"step": 2, "data": {"foo": "bar"}}),
        ],
    )
    def test_they_answer_only_with_the_token(self, client, auth_headers, method, path, body):
        assert not get_settings_manager().is_setup_complete()

        assert client.open(path, method=method, json=body).status_code == 401
        assert client.open(path, method=method, json=body, headers=auth_headers).status_code == 200

    def test_plex_servers_says_there_is_no_plex_token(self, client, auth_headers):
        """400, not 401: the pages take a 401 as an ended session and go to the sign-in page."""
        assert not get_settings_manager().is_setup_complete()

        assert client.get("/api/plex/servers").status_code == 401
        response = client.get("/api/plex/servers", headers=auth_headers)

        assert response.status_code == 400
        assert response.get_json()["error"] == "No Plex token. Sign in to Plex first."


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
        """Completing setup mid-session changes nothing about who gets an answer."""
        settings = get_settings_manager()
        assert not settings.is_setup_complete()

        assert client.get("/api/settings").status_code == 401
        assert client.get("/api/settings", headers=auth_headers).status_code == 200

        # Mark setup as complete
        settings.set("setup_complete", True)

        response = client.get("/api/settings")
        assert response.status_code == 401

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
    """An install set up by environment variables or hand has no ``setup_complete`` flag: it must stay closed.

    Closed means the API wants the token and nobody is offered the choice of a new one.
    """

    @pytest.fixture
    def make_app(self, tmp_path, monkeypatch):
        def make(settings, **kwargs):
            app = build_journey_app(tmp_path, monkeypatch, settings, **kwargs)
            # With the token from the environment nobody could choose one, whatever the app thought of its setup.
            monkeypatch.delenv("WEB_AUTH_TOKEN")
            monkeypatch.setattr(auth, "AUTH_FILE", str(tmp_path / "config" / "auth.json"))
            app.config["WTF_CSRF_ENABLED"] = False
            return app

        return make

    def _assert_closed(self, app):
        anonymous = app.test_client()
        assert anonymous.get("/api/settings").status_code == 401
        assert anonymous.get("/api/servers").status_code == 401
        new_token = {"token": "stolen-token-1", "confirm_token": "stolen-token-1"}
        chosen = anonymous.post("/choose-token", data=new_token)
        assert (chosen.status_code, chosen.headers["Location"]) == (302, "/login")
        assert auth.get_auth_token() == JOURNEY_TOKEN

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

    def test_a_first_setup_left_after_signing_in_to_plex_is_still_unfinished(self, make_app):
        app = make_app(
            {"plex_token": "plex-token", "media_servers": [{**_emby_server(), "type": "plex", "auth": {}}]},
            setup_state={"step": 2, "data": {}},
        )

        assert app.test_client().get("/api/settings").status_code == 401
        assert app.test_client().get("/api/settings", headers={"X-Auth-Token": JOURNEY_TOKEN}).status_code == 200
        assert get_settings_manager().is_setup_complete() is False

    def test_saving_wizard_progress_on_a_fresh_install_needs_the_token_and_finishes_nothing(self, make_app):
        app = make_app({})
        anonymous = app.test_client()
        progress = {"step": 2, "data": {}}

        assert anonymous.get("/api/settings").status_code == 401
        assert anonymous.post("/api/setup/state", json=progress).status_code == 401
        saved = anonymous.post("/api/setup/state", json=progress, headers={"X-Auth-Token": JOURNEY_TOKEN})
        assert saved.status_code == 200
        assert get_settings_manager().get("setup_complete") is None
