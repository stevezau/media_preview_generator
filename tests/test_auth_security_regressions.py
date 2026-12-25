"""Regression tests for auth and token-handling security fixes."""

import json
import os
from unittest.mock import MagicMock, patch

import pytest

from media_preview_generator.web import auth, notifications
from media_preview_generator.web.app import create_app
from media_preview_generator.web.notifications import reset_session
from media_preview_generator.web.settings_manager import MAX_DISMISSED_NOTIFICATIONS, SettingsManager

TOKEN = "test-token-12345678"
AUTH = {"Authorization": f"Bearer {TOKEN}"}


def _make_app(tmp_path, settings: dict | str):
    config_dir = str(tmp_path / "config")
    os.makedirs(config_dir, exist_ok=True)
    with open(os.path.join(config_dir, "auth.json"), "w") as fh:
        json.dump({"token": TOKEN}, fh)
    with open(os.path.join(config_dir, "settings.json"), "w") as fh:
        fh.write(settings if isinstance(settings, str) else json.dumps(settings))
    return config_dir


@pytest.fixture(autouse=True)
def _clean_session_dismissals():
    reset_session()
    yield
    reset_session()


@pytest.fixture()
def make_client(tmp_path, monkeypatch):
    """Build a test client against a settings.json with the given content."""

    def _build(settings):
        config_dir = _make_app(tmp_path, settings)
        monkeypatch.setenv("CONFIG_DIR", config_dir)
        monkeypatch.setenv("WEB_AUTH_TOKEN", TOKEN)
        monkeypatch.setenv("WEB_PORT", "8099")
        app = create_app(config_dir=config_dir)
        app.config["TESTING"] = True
        app.config["WTF_CSRF_ENABLED"] = False
        return app.test_client()

    return _build


class TestDismissRoutesAuth:
    @pytest.mark.parametrize("suffix", ["dismiss", "dismiss-permanent"])
    def test_unauthenticated_dismiss_is_rejected_after_setup(self, make_client, suffix):
        client = make_client({"setup_complete": True})
        resp = client.post(f"/api/system/notifications/vulkan_software_fallback/{suffix}")
        assert resp.status_code == 401

    @pytest.mark.parametrize("suffix", ["dismiss", "dismiss-permanent"])
    def test_unknown_id_is_refused_and_not_stored(self, make_client, suffix):
        client = make_client({"setup_complete": True})
        resp = client.post(f"/api/system/notifications/not-a-real-card/{suffix}", headers=AUTH)
        assert resp.status_code == 400
        assert _saved_settings().dismissed_notifications == []
        # A session dismissal is never saved, so look where "dismiss" would have put it.
        assert not notifications._session_is_dismissed("not-a-real-card")

    def test_known_id_is_stored_when_authenticated(self, make_client):
        client = make_client({"setup_complete": True})
        resp = client.post("/api/system/notifications/vulkan_software_fallback/dismiss-permanent", headers=AUTH)
        assert resp.status_code == 200
        assert _saved_settings().dismissed_notifications == ["vulkan_software_fallback"]

    def test_dismissed_list_is_capped(self, tmp_path):
        manager = SettingsManager(config_dir=str(tmp_path))
        for i in range(MAX_DISMISSED_NOTIFICATIONS + 25):
            manager.dismiss_notification_permanent(f"id-{i}")
        stored = manager.dismissed_notifications
        assert len(stored) == MAX_DISMISSED_NOTIFICATIONS
        assert stored[-1] == f"id-{MAX_DISMISSED_NOTIFICATIONS + 24}"


def _saved_settings():
    """The settings as the app's folder holds them now, read afresh."""
    from media_preview_generator.web.settings_manager import get_settings_manager

    return SettingsManager(config_dir=str(get_settings_manager().config_dir))


class TestTokenComparison:
    def test_non_ascii_and_non_str_tokens_are_rejected_not_errors(self, make_client):
        from media_preview_generator.web.auth import validate_token

        make_client({"setup_complete": True})
        assert validate_token("café-token") is False
        assert validate_token(5) is False
        assert validate_token(TOKEN) is True

    def test_non_ascii_header_gives_401(self, make_client):
        client = make_client({"setup_complete": True})
        resp = client.get("/api/settings", headers={"X-Auth-Token": "café"})
        assert resp.status_code == 401

    def test_login_with_non_string_token_gives_401(self, make_client):
        client = make_client({"setup_complete": True})
        resp = client.post("/api/auth/login", json={"token": 5})
        assert resp.status_code in (400, 401)


class TestSpacesAroundAPastedToken:
    """A token is pasted with a space often enough: every way in and both set routes must read it the same."""

    PASTED = "  pasted-token-1 "

    @pytest.fixture
    def client(self, make_client, monkeypatch, tmp_path):
        """The token comes from auth.json here: WEB_AUTH_TOKEN can't be changed through the app."""
        client = make_client({"setup_complete": True})
        monkeypatch.delenv("WEB_AUTH_TOKEN")
        monkeypatch.setattr(auth, "AUTH_FILE", str(tmp_path / "config" / "auth.json"))
        return client

    @pytest.mark.parametrize("route", ["/api/token/set", "/api/setup/set-token"])
    def test_a_set_route_saves_it_without_them_and_both_forms_sign_in(self, client, route):
        resp = client.post(route, json={"token": self.PASTED, "confirm_token": self.PASTED}, headers=AUTH)

        assert resp.status_code == 200, resp.get_json()
        assert client.post("/api/auth/login", json={"token": self.PASTED}).status_code == 200
        fresh = client.application.test_client()
        assert fresh.get("/api/jobs", headers={"X-Auth-Token": "pasted-token-1"}).status_code == 200

    @pytest.mark.parametrize("token", [["12345678"], 12345678])
    def test_the_api_route_refuses_what_is_not_text(self, client, token):
        resp = client.post("/api/token/set", json={"token": token, "confirm_token": token}, headers=AUTH)

        assert (resp.status_code, resp.get_json()["error"]) == (400, "Token must be text.")


class TestFailClosedOnUnreadableSettings:
    def test_corrupt_settings_json_keeps_api_locked(self, make_client):
        client = make_client("{not valid json")
        resp = client.get("/api/settings")
        assert resp.status_code in (401, 302)
        assert _saved_settings().is_setup_complete() is True

    def test_non_object_settings_json_counts_as_unreadable(self, tmp_path):
        (tmp_path / "settings.json").write_text("[1, 2]")
        manager = SettingsManager(config_dir=str(tmp_path))
        assert manager.is_setup_complete() is True

    def test_missing_settings_json_is_a_fresh_install(self, tmp_path):
        manager = SettingsManager(config_dir=str(tmp_path))
        assert manager.is_setup_complete() is False


class TestPlexTokenOnlyGoesToStoredUrl:
    STORED = {"setup_complete": True, "plex_url": "http://plex:32400", "plex_token": "SECRET-STORED"}

    def _plex_response(self):
        resp = MagicMock()
        resp.raise_for_status = MagicMock()
        resp.json.return_value = {"MediaContainer": {"friendlyName": "Plex", "Directory": []}}
        return resp

    def test_test_endpoint_refuses_stored_token_for_other_url(self, make_client):
        client = make_client(self.STORED)
        with patch("requests.get") as get:
            resp = client.post("/api/plex/test", headers=AUTH, json={"url": "http://attacker.example:32400"})
        assert resp.status_code == 400
        get.assert_not_called()

    def test_test_endpoint_uses_stored_token_for_stored_url(self, make_client):
        client = make_client(self.STORED)
        with patch("requests.get", return_value=self._plex_response()) as get:
            resp = client.post("/api/plex/test", headers=AUTH, json={"url": "http://plex:32400/"})
        assert resp.status_code == 200
        assert get.call_args.kwargs["headers"]["X-Plex-Token"] == "SECRET-STORED"

    def test_test_endpoint_sends_caller_token_to_caller_url(self, make_client):
        client = make_client(self.STORED)
        with patch("requests.get", return_value=self._plex_response()) as get:
            client.post("/api/plex/test", headers=AUTH, json={"url": "http://other:32400", "token": "mine"})
        assert get.call_args.kwargs["headers"]["X-Plex-Token"] == "mine"

    def test_libraries_endpoint_refuses_stored_token_for_other_url(self, make_client):
        client = make_client(self.STORED)
        with patch("requests.get") as get:
            resp = client.get("/api/plex/libraries?url=http://attacker.example:32400", headers=AUTH)
        assert resp.status_code == 400
        get.assert_not_called()

    def test_libraries_endpoint_accepts_post_body(self, make_client):
        client = make_client(self.STORED)
        with patch("requests.get", return_value=self._plex_response()) as get:
            resp = client.post("/api/plex/libraries", headers=AUTH, json={"url": "http://other:32400", "token": "mine"})
        assert resp.status_code == 200
        assert get.call_args.kwargs["headers"]["X-Plex-Token"] == "mine"

    def test_unauthenticated_pre_setup_caller_cannot_exfiltrate_stored_token(self, make_client):
        client = make_client({"plex_token": "SECRET-STORED"})
        with patch("requests.get") as get:
            resp = client.post("/api/plex/test", json={"url": "http://attacker.example"})
        assert resp.status_code == 400
        get.assert_not_called()

    def test_api_libraries_does_not_send_stored_token_to_other_url(self, make_client):
        client = make_client(self.STORED)
        with patch("requests.get") as get:
            client.get("/api/libraries?url=http://attacker.example:32400", headers=AUTH)
        for call in get.call_args_list:
            assert "SECRET-STORED" not in json.dumps(call.kwargs.get("headers", {}))
            assert "attacker.example" not in str(call.args)


SYSTEM_DIAGNOSTICS = ["/api/system/notifications", "/api/system/timezone", "/api/system/vulkan"]


@pytest.mark.parametrize("path", SYSTEM_DIAGNOSTICS)
def test_system_diagnostics_need_the_access_token_once_setup_is_done(make_client, path):
    """GPU, driver and notice details stay private to signed-in users on the network."""
    client = make_client({"setup_complete": True})
    with patch("media_preview_generator.web.routes.api_vulkan._get_vulkan_info", return_value={}):
        assert client.get(path).status_code == 401
        assert client.get(path, headers=AUTH).status_code == 200


@pytest.mark.parametrize("path", SYSTEM_DIAGNOSTICS)
def test_system_diagnostics_answer_the_setup_wizard_before_setup_is_done(make_client, path):
    client = make_client({"setup_complete": False})
    with patch("media_preview_generator.web.routes.api_vulkan._get_vulkan_info", return_value={}):
        assert client.get(path).status_code == 200
