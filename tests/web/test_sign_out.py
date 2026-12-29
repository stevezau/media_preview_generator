"""Signing out ends the session itself. Nothing the browser still holds, or is sent later, signs it back in."""

import json
import os
import stat

import pytest

from media_preview_generator.web import auth
from media_preview_generator.web.app import create_app, socketio
from media_preview_generator.web.browser_sessions import ENDED_SESSIONS_FILE, EndedSessions
from media_preview_generator.web.routes import socketio_handlers
from media_preview_generator.web.settings_manager import get_settings_manager
from tests.helpers.sign_in import sign_in

DAY = 24 * 60 * 60


@pytest.fixture
def app(flask_app):
    get_settings_manager().complete_setup()
    flask_app.config["WTF_CSRF_ENABLED"] = False
    return flask_app


def _browser(app, cookie: str | None = None):
    """A signed-in browser, or one that holds ``cookie``."""
    client = app.test_client()
    if cookie is None:
        sign_in(client)
    else:
        client.set_cookie("session", cookie)
    return client


def _cookie(client) -> str:
    return client.get_cookie("session").value


def _signed_in(client) -> bool:
    return client.get("/api/auth/status").get_json()["authenticated"]


@pytest.mark.parametrize("sign_out", ["/logout", "/api/auth/logout"])
class TestTheCookieFromBefore:
    def test_it_no_longer_signs_in(self, app, sign_out):
        browser = _browser(app)
        before = _cookie(browser)
        assert _signed_in(_browser(app, before))

        browser.post(sign_out)

        copy = _browser(app, before)
        assert not _signed_in(copy)
        assert copy.get("/api/settings").status_code == 401
        page = copy.get("/")
        assert (page.status_code, page.headers["Location"]) == (302, "/login")

    def test_it_stays_ended_after_a_restart(self, app, sign_out, tmp_path):
        browser = _browser(app)
        before = _cookie(browser)
        browser.post(sign_out)

        restarted = create_app(config_dir=str(tmp_path))

        assert restarted.secret_key == app.secret_key
        assert not _signed_in(_browser(restarted, before))

    def test_another_browser_stays_signed_in(self, app, sign_out):
        browser, other = _browser(app), _browser(app)

        browser.post(sign_out)

        assert _signed_in(other)

    def test_the_browser_can_sign_in_again(self, app, sign_out):
        browser = _browser(app)
        browser.post(sign_out)

        browser.post("/login", data={"token": auth.get_auth_token()})

        assert _signed_in(browser)


def test_an_answer_still_on_its_way_at_sign_out_leaves_the_cookie_alone(app, monkeypatch):
    """It would put the signed-in cookie back, or remove the one the sign-in page has just set."""
    browser = _browser(app)
    late = _browser(app, _cookie(browser))

    def sign_out_meanwhile() -> str:
        browser.post("/logout")
        return "internal"

    monkeypatch.setattr("media_preview_generator.web.routes.api_auth.get_auth_method", sign_out_meanwhile)

    answer = late.get("/api/auth/status")

    assert answer.status_code == 200
    assert answer.headers.getlist("Set-Cookie") == []


def test_sign_out_closes_the_live_updates_of_that_browser_only(app):
    browser, other = _browser(app), _browser(app)

    def sockets(client):
        return {ns: socketio.test_client(app, namespace=ns, flask_test_client=client) for ns in ("/jobs", "/logs")}

    mine, theirs = sockets(browser), sockets(other)
    assert all(sock.is_connected(ns) for group in (mine, theirs) for ns, sock in group.items())

    browser.post("/logout")

    assert not any(sock.is_connected(ns) for ns, sock in mine.items())
    assert all(sock.is_connected(ns) for ns, sock in theirs.items())


def test_a_connection_left_open_cannot_rejoin_the_live_updates(app):
    """Flask-SocketIO keeps the session it read when the connection opened, and asks nobody about it again."""
    browser = _browser(app)
    sock = socketio.test_client(app, namespace="/jobs", flask_test_client=browser)

    def rejoins() -> bool:
        # What a client sends to join on a connection it already has. The test client's own connect() opens another.
        socketio.server._handle_eio_message(sock.eio_sid, "0/jobs,")
        return bool(list(socketio.server.manager.get_participants("/jobs", None)))

    sock.disconnect(namespace="/jobs")
    assert rejoins()

    browser.post("/logout")

    assert not rejoins()


@pytest.mark.parametrize("namespace", ["/jobs", "/logs"])
def test_a_connection_that_opens_during_the_sign_out_is_closed(app, monkeypatch, namespace):
    browser = _browser(app)
    really_signed_in = socketio_handlers.is_authenticated
    answers = []

    def signs_out_right_after_the_check():
        answers.append(really_signed_in())
        browser.post("/logout")
        return answers[-1]

    monkeypatch.setattr(socketio_handlers, "is_authenticated", signs_out_right_after_the_check)

    socketio.test_client(app, namespace=namespace, flask_test_client=browser)

    assert answers == [True]
    assert not list(socketio.server.manager.get_participants(namespace, None))


def test_signing_in_twice_leaves_no_session_behind(app):
    browser = _browser(app)
    first = _cookie(browser)

    assert browser.post("/login", data={"token": auth.get_auth_token()}).status_code == 302

    assert _signed_in(browser)
    assert not _signed_in(_browser(app, first))


def test_a_session_without_an_id_signs_in_again(app):
    """Sessions from before the update have none, so signing out could never end them."""
    browser = _browser(app)
    with browser.session_transaction() as sess:
        del sess["id"]

    assert not _signed_in(browser)


class TestEndedSessions:
    def test_the_file_is_for_the_app_only_and_forgets_what_no_cookie_can_still_hold(self, tmp_path, monkeypatch):
        now = 1_800_000_000.0
        monkeypatch.setattr("media_preview_generator.web.browser_sessions.time.time", lambda: now)
        path = tmp_path / ENDED_SESSIONS_FILE
        path.write_text(json.dumps({"old": now - 9 * DAY, "recent": now - 7 * DAY}))

        ended = EndedSessions(str(path), lifetime=7 * DAY)
        ended.add("new")

        assert json.loads(path.read_text()) == {"recent": now - 7 * DAY, "new": now}
        assert stat.S_IMODE(os.stat(path).st_mode) == 0o600
        assert "recent" in ended and "new" in ended and "old" not in ended

    def test_a_sign_out_that_cannot_be_saved_counts_until_the_restart_and_says_so(self, tmp_path, loguru_caplog):
        (tmp_path / "a file").write_text("")
        path = str(tmp_path / "a file" / ENDED_SESSIONS_FILE)
        ended = EndedSessions(path, lifetime=7 * DAY)

        ended.add("mine")

        assert "mine" in ended
        assert "Couldn't save the sign-out" in loguru_caplog.text and path in loguru_caplog.text

    @pytest.mark.parametrize("content", ["", "[1]", '{"a": "yesterday"}', "{"])
    def test_a_damaged_file_is_logged_and_the_next_sign_out_replaces_it(self, tmp_path, loguru_caplog, content):
        path = tmp_path / ENDED_SESSIONS_FILE
        path.write_text(content)

        ended = EndedSessions(str(path), lifetime=7 * DAY)
        ended.add("mine")

        assert "Couldn't read" in loguru_caplog.text and str(path) in loguru_caplog.text
        assert list(json.loads(path.read_text())) == ["mine"]
