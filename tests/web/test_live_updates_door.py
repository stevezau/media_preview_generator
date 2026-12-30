"""Who gets a live-updates (Socket.IO) connection or a readable answer from another site's page.

These go through the whole WSGI app: ``socketio.test_client`` starts behind the part that is tested here.
"""

import pytest

from media_preview_generator.web.app import create_app
from media_preview_generator.web.auth import DEFAULT_PROXY_SECRET_HEADER, DEFAULT_PROXY_USER_HEADER
from tests.helpers.sign_in import sign_in

SHARED_FLASK_APP = "api_token"

POLL = "/socket.io/?EIO=4&transport=polling"
OTHER_SITE = {"Origin": "http://other-app.example:9000"}


def _allowed_origin(resp) -> tuple[str | None, str | None]:
    return resp.headers.get("Access-Control-Allow-Origin"), resp.headers.get("Access-Control-Allow-Credentials")


@pytest.fixture
def build(tmp_path, monkeypatch):
    """A client of an app started with these environment variables."""

    def _build(**env):
        monkeypatch.setenv("CONFIG_DIR", str(tmp_path))
        monkeypatch.setenv("WEB_AUTH_TOKEN", "test-token-12345678")
        for name, value in env.items():
            monkeypatch.setenv(name, value)
        app = create_app(config_dir=str(tmp_path))
        app.config["TESTING"] = True
        return app.test_client()

    return _build


def test_a_connection_needs_a_sign_in(client):
    """Each open one holds a server thread, so strangers must not get one at all."""
    assert client.get(POLL).status_code == 401

    sign_in(client)
    opened = client.get(POLL)

    assert opened.status_code == 200 and b'"sid"' in opened.data


def test_a_connection_ends_with_the_sign_in(client):
    sign_in(client)
    sid = client.get(POLL).data.split(b'"sid":"')[1].split(b'"')[0].decode()

    client.delete_cookie("session")

    assert client.get(f"{POLL}&sid={sid}").status_code == 401


def test_a_proxys_sign_in_opens_one_only_with_the_proxys_secret(build):
    secret = "a-proxy-secret-long-enough-for-the-app"
    client = build(AUTH_METHOD="proxy", AUTH_PROXY_SECRET=secret)
    user = {DEFAULT_PROXY_USER_HEADER: "sam"}

    assert client.get(POLL, headers=user).status_code == 401
    assert client.get(POLL, headers={**user, DEFAULT_PROXY_SECRET_HEADER: secret}).status_code == 200


def test_a_websocket_is_refused(client):
    """One holds its server thread for as long as it is open."""
    sign_in(client)

    resp = client.get("/socket.io/?EIO=4&transport=websocket", headers={"Upgrade": "websocket"})

    assert resp.status_code == 400 and b"Invalid transport" in resp.data


def test_a_poll_never_becomes_a_websocket(client):
    sign_in(client)
    sid = client.get(POLL).data.split(b'"sid":"')[1].split(b'"')[0].decode()
    client.post(f"{POLL}&sid={sid}", data="40/jobs,")

    resp = client.get(f"{POLL}&sid={sid}", headers={"Connection": "Upgrade", "Upgrade": "websocket"})

    assert resp.status_code == 200 and b"40/jobs," in resp.data


class TestAnotherSitesPage:
    @pytest.mark.parametrize("method", ["internal", "external"])
    def test_it_cannot_load_live_updates_as_a_script(self, build, method):
        """A script needs no CORS, and over plain http nothing in the request says that another site asked."""
        client = build(AUTH_METHOD=method)
        sign_in(client)

        resp = client.get(f"{POLL}&j=0")

        assert resp.status_code == 400 and b"___eio" not in resp.data

    def test_it_cannot_read_live_updates_with_the_browsers_cookie(self, client):
        sign_in(client)

        resp = client.get(POLL, headers=OTHER_SITE)

        # Not refused: behind a proxy that rewrites Host, the app's own page looks the same.
        assert resp.status_code == 200
        assert _allowed_origin(resp) == (None, None)

    @pytest.mark.parametrize("url", ["/api/settings", POLL])
    def test_it_cannot_read_anything_with_external_sign_in(self, build, url):
        """There every request counts as signed in, whoever makes the browser send it."""
        resp = build(AUTH_METHOD="external").get(url, headers=OTHER_SITE)

        assert resp.status_code == 200
        assert _allowed_origin(resp) == (None, None)

    def test_a_script_page_can_still_read_the_api_with_a_token(self, client):
        resp = client.get("/api/settings", headers={**OTHER_SITE, "X-Auth-Token": "test-token-12345678"})

        assert resp.status_code == 200
        assert _allowed_origin(resp) == (OTHER_SITE["Origin"], None)

    @pytest.mark.parametrize("url", ["/api/settings", POLL])
    def test_one_named_in_cors_origins_can(self, build, url):
        client = build(AUTH_METHOD="external", CORS_ORIGINS=OTHER_SITE["Origin"])

        assert _allowed_origin(client.get(url, headers=OTHER_SITE))[0] == OTHER_SITE["Origin"]
        assert _allowed_origin(client.get("/api/settings", headers={"Origin": "http://third.example"}))[0] is None
