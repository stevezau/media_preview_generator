"""A change of the access token ends every session signed in with the old one, in every browser."""

import json

import pytest

from media_preview_generator.web import auth
from media_preview_generator.web.app import socketio
from media_preview_generator.web.settings_manager import get_settings_manager
from tests.helpers.sign_in import sign_in

OLD_TOKEN = "old-token-0000000000"
NEW_TOKEN = "new-token-1111111111"


@pytest.fixture
def app(flask_app, tmp_path, monkeypatch):
    """The app with setup complete and a token that lives in auth.json, so it can change."""
    monkeypatch.delenv("WEB_AUTH_TOKEN", raising=False)
    path = tmp_path / "changing-auth.json"
    path.write_text(json.dumps({"token": OLD_TOKEN}))
    monkeypatch.setattr(auth, "AUTH_FILE", str(path))
    get_settings_manager().complete_setup()
    flask_app.config["WTF_CSRF_ENABLED"] = False
    return flask_app


def _browser(app):
    client = app.test_client()
    sign_in(client)
    return client


def _signed_in(client) -> bool:
    return client.get("/api/auth/status").get_json()["authenticated"]


def _edit_auth_file_by_hand() -> None:
    with open(auth.AUTH_FILE, "w", encoding="utf-8") as f:
        json.dump({"token": NEW_TOKEN}, f)


CHANGES = {
    "set": lambda owner: owner.post("/api/token/set", json={"token": NEW_TOKEN, "confirm_token": NEW_TOKEN}),
    "regenerate": lambda owner: owner.post("/api/token/regenerate"),
    "file_replaced": lambda owner: _edit_auth_file_by_hand(),
}


@pytest.mark.parametrize("change", CHANGES.values(), ids=CHANGES.keys())
def test_another_browser_is_signed_out_when_the_token_changes(app, change):
    owner, other = _browser(app), _browser(app)
    assert _signed_in(other)

    change(owner)

    assert not _signed_in(other)
    assert other.get("/api/jobs").status_code == 401


@pytest.mark.parametrize("change", CHANGES.values(), ids=CHANGES.keys())
def test_open_live_updates_are_closed_when_the_token_changes(app, change):
    owner, other = _browser(app), _browser(app)
    sockets = {
        namespace: socketio.test_client(app, namespace=namespace, flask_test_client=other)
        for namespace in ("/jobs", "/logs")
    }
    assert all(sock.is_connected(namespace) for namespace, sock in sockets.items())

    change(owner)
    _signed_in(other)  # a change made outside the app is noticed by the next request

    assert not any(sock.is_connected(namespace) for namespace, sock in sockets.items())


@pytest.mark.parametrize("change", [CHANGES["set"], CHANGES["regenerate"]], ids=["set", "regenerate"])
def test_the_session_that_changed_the_token_stays_ended_when_the_old_token_returns(app, change):
    """A token put back in auth.json, from a backup say, would otherwise let a copy of that browser's cookie back in."""
    owner = _browser(app)
    copied = app.test_client()
    copied.set_cookie("session", owner.get_cookie("session").value)
    assert _signed_in(copied)

    assert change(owner).status_code == 200
    with open(auth.AUTH_FILE, "w", encoding="utf-8") as f:
        json.dump({"token": OLD_TOKEN}, f)

    assert not _signed_in(copied)


def test_setting_a_token_does_not_sign_in_a_caller_that_only_sent_the_header(app):
    script = app.test_client()

    answer = script.post(
        "/api/token/set",
        json={"token": NEW_TOKEN, "confirm_token": NEW_TOKEN},
        headers={"X-Auth-Token": OLD_TOKEN},
    )

    assert answer.status_code == 200
    assert not _signed_in(script)


def test_a_session_from_before_the_update_signs_in_again(app):
    client = app.test_client()
    with client.session_transaction() as sess:
        sess["authenticated"] = True

    assert not _signed_in(client)
