"""A new install asks for its access token first, and nothing of it answers without a sign-in."""

import re
import threading
from unittest.mock import Mock

import pytest

from media_preview_generator.web import auth
from media_preview_generator.web.settings_manager import get_settings_manager
from tests.helpers.sign_in import sign_in

TOKEN = "a-token-i-chose"


@pytest.fixture(autouse=True)
def _no_token_from_the_environment(monkeypatch):
    monkeypatch.delenv("WEB_AUTH_TOKEN", raising=False)


@pytest.fixture
def flask_app(flask_app):
    flask_app.config["WTF_CSRF_ENABLED"] = False  # one test below turns it on
    return flask_app


def _choose(client, token=TOKEN, confirm=TOKEN):
    return client.post("/choose-token", data={"token": token, "confirm_token": confirm})


def _location(response) -> str:
    assert response.status_code == 302, response.get_data(as_text=True)[:300]
    return response.headers["Location"]


class TestAskingForTheToken:
    @pytest.mark.parametrize("page", ["/login", "/setup"])
    def test_every_way_in_leads_to_it(self, client, page):
        assert _location(client.get(page)) == "/choose-token"

    def test_the_dashboard_leads_to_it(self, client):
        assert "/choose-token" in client.get("/", follow_redirects=True).request.path

    def test_a_browser_signed_in_with_the_generated_token_is_still_asked(self, client):
        sign_in(client)

        assert _location(client.get("/setup")) == "/choose-token"

    def test_choosing_one_signs_this_browser_in_and_starts_the_wizard(self, client):
        assert _location(_choose(client)) == "/setup"

        assert auth.get_auth_token() == TOKEN
        assert client.get("/setup").status_code == 200
        assert client.get("/api/settings").status_code == 200

    def test_spaces_around_it_are_dropped(self, client):
        assert _location(_choose(client, f" {TOKEN} ", TOKEN)) == "/setup"

        assert auth.get_auth_token() == TOKEN

    @pytest.mark.parametrize(
        ("token", "confirm", "says"),
        [
            ("short", "short", "at least 8 characters"),
            (TOKEN, "another-token", "don&#39;t match"),
            ("", "", "at least 8 characters"),
        ],
    )
    def test_a_token_that_wont_do_is_refused_with_the_reason(self, client, token, confirm, says):
        before = auth.get_auth_token()

        answer = _choose(client, token, confirm)

        assert answer.status_code == 400
        assert says in answer.get_data(as_text=True)
        assert auth.get_auth_token() == before
        assert client.get("/api/settings").status_code == 401

    def test_a_token_that_cant_be_saved_says_why(self, client, monkeypatch):
        auth.get_auth_token()

        def refuse(_config):
            raise PermissionError(13, "Permission denied")

        monkeypatch.setattr(auth, "save_auth_config", refuse)

        answer = _choose(client)

        assert answer.status_code == 400
        assert "Permission denied" in answer.get_data(as_text=True)

    def test_the_form_needs_the_pages_own_csrf_token(self, flask_app):
        flask_app.config["WTF_CSRF_ENABLED"] = True
        client = flask_app.test_client()
        before = auth.get_auth_token()

        _choose(client)
        assert auth.get_auth_token() == before

        page = client.get("/choose-token").get_data(as_text=True)
        csrf = re.search(r'name="csrf_token" value="([^"]+)"', page).group(1)
        client.post("/choose-token", data={"token": TOKEN, "confirm_token": TOKEN, "csrf_token": csrf})
        assert auth.get_auth_token() == TOKEN


class TestOnlyTheFirstVisitorChooses:
    def test_a_second_browser_signs_in_with_the_chosen_token(self, flask_app):
        first, second = flask_app.test_client(), flask_app.test_client()
        _choose(first)

        assert _location(second.get("/choose-token")) == "/login"
        assert _location(_choose(second, "someone-elses-token", "someone-elses-token")) == "/login"

        assert auth.get_auth_token() == TOKEN
        assert second.get("/api/settings").status_code == 401
        assert second.get("/login").status_code == 200

    def test_the_second_of_two_forms_is_refused(self, client):
        assert auth.choose_first_token(TOKEN) == {"success": True}

        assert auth.choose_first_token("someone-elses-token")["success"] is False
        assert auth.get_auth_token() == TOKEN

    def test_a_finished_install_with_its_generated_token_is_not_open(self, client):
        get_settings_manager().set("setup_complete", True)
        before = auth.get_auth_token()

        assert client.get("/login").status_code == 200
        assert _location(_choose(client)) == "/login"
        assert auth.get_auth_token() == before

    def test_unreadable_settings_keep_it_closed(self, client, monkeypatch):
        monkeypatch.setattr(get_settings_manager(), "_load_failed", True)

        assert _location(_choose(client)) == "/login"

    def test_an_unreadable_token_file_keeps_it_closed(self, client, monkeypatch):
        monkeypatch.setattr(auth, "_known_token", None)

        def unreadable():
            raise PermissionError(13, "Permission denied")

        monkeypatch.setattr(auth, "load_auth_config", unreadable)

        assert _location(_choose(client)) == "/login"

    @pytest.mark.parametrize("restarted", [False, True], ids=["running", "restarted"])
    def test_a_token_file_damaged_during_setup_doesnt_ask_again(self, client, monkeypatch, restarted):
        _choose(client)
        with open(auth.AUTH_FILE, "w") as f:
            f.write("{ not json")
        if restarted:
            monkeypatch.setattr(auth, "_known_token", None)
        in_use = auth.get_auth_token()

        assert auth.choose_first_token("someone-elses-token")["success"] is False
        assert auth.get_auth_token() == in_use
        assert (in_use == TOKEN) is not restarted

    def test_a_damaged_token_file_that_cant_be_replaced_doesnt_ask_again(self, client, monkeypatch):
        """Else, once the disk takes writes again, any visitor could take over an install that had a token."""
        _choose(client)
        with open(auth.AUTH_FILE, "w") as f:
            f.write("{ not json")
        monkeypatch.setattr(auth, "_known_token", None)
        with monkeypatch.context() as full_disk:
            full_disk.setattr(auth, "save_auth_config", Mock(side_effect=OSError(28, "No space left on device")))
            in_use = auth.get_auth_token()

        assert auth.needs_first_token() is False
        assert auth.choose_first_token("someone-elses-token")["success"] is False
        assert auth.get_auth_token() == in_use

    def test_choosing_never_waits_for_a_settings_save_that_waits_for_the_token(self, client, monkeypatch):
        """Saving a webhook secret holds the settings and asks for the token; the other way round, both would hang."""
        settings, chosen = get_settings_manager(), []
        locked, at_the_settings = settings.locked, threading.Event()

        def about_to_lock():
            at_the_settings.set()
            return locked()

        with locked():
            monkeypatch.setattr(settings, "locked", about_to_lock)
            choosing = threading.Thread(target=lambda: chosen.append(auth.choose_first_token(TOKEN)), daemon=True)
            choosing.start()
            assert at_the_settings.wait(5)
            asking = threading.Thread(target=auth.get_auth_token, daemon=True)
            asking.start()
            asking.join(5)
            assert not asking.is_alive()
        choosing.join(5)
        assert chosen == [{"success": True}]

    @pytest.mark.parametrize(
        ("name", "value"),
        [("WEB_AUTH_TOKEN", "from-the-environment-1"), ("AUTH_METHOD", "external"), ("AUTH_METHOD", "proxy")],
    )
    def test_nobody_is_asked_when_the_token_or_the_sign_in_comes_from_elsewhere(self, client, monkeypatch, name, value):
        monkeypatch.setenv(name, value)

        assert auth.needs_first_token() is False
        assert "/choose-token" not in _location(_choose(client))

    def test_a_set_token_from_the_environment_is_asked_for_before_the_wizard(self, client, monkeypatch):
        monkeypatch.setenv("WEB_AUTH_TOKEN", "from-the-environment-1")

        assert _location(client.get("/setup")) == "/login"


class TestTheApiDuringSetup:
    ROUTES = [
        ("GET", "/api/settings"),
        ("POST", "/api/settings"),
        ("GET", "/api/servers"),
        ("POST", "/api/servers"),
        ("POST", "/api/setup/state"),
        ("POST", "/api/setup/complete"),
        ("POST", "/api/setup/skip"),
        ("GET", "/api/plex/servers"),
        ("GET", "/api/system/status"),
        ("GET", "/api/system/browse"),
        ("GET", "/api/worker-groups"),
    ]

    @pytest.mark.parametrize(("method", "path"), ROUTES)
    def test_it_needs_the_access_token_from_the_first_minute(self, client, method, path):
        assert get_settings_manager().is_setup_complete() is False

        assert client.open(path, method=method, json={} if method == "POST" else None).status_code == 401
        assert get_settings_manager().is_setup_complete() is False

    def test_the_status_check_stays_open(self, client):
        assert client.get("/api/setup/status").status_code == 200


class TestStartUpLog:
    def test_a_new_install_is_told_to_open_the_app(self, client, loguru_caplog):
        auth.log_token_on_startup()

        assert "Open the app in a browser to choose your access token." in loguru_caplog.text
        # Nobody signs in with the token the app made for itself, so naming it would only puzzle a new user.
        assert not [text for text in ("docker exec", "****", "WEB_AUTH_TOKEN") if text in loguru_caplog.text]

    def test_a_chosen_token_can_be_read_from_its_file(self, client, loguru_caplog):
        _choose(client)
        auth.log_token_on_startup()

        assert "docker exec" in loguru_caplog.text
