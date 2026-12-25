"""What the two Plex library routes, the connection test and the all-servers list answer when a server fails."""

from __future__ import annotations

import ssl
from unittest.mock import MagicMock, patch

import pytest
import requests
from urllib3.exceptions import LocationParseError

from media_preview_generator.servers.base import Library
from media_preview_generator.web.settings_manager import get_settings_manager

SHARED_FLASK_APP = "signed_in"

AUTH = {"Authorization": "Bearer test-token-12345678"}
URL = "http://typed:32400"


@pytest.fixture
def client(shared_flask_app):
    return shared_flask_app.test_client()


def _web_page() -> requests.Response:
    response = requests.Response()
    response.status_code = 200
    response._content = b"<html>Router login</html>"
    return response


def _json(body: bytes) -> requests.Response:
    response = requests.Response()
    response.status_code = 200
    response._content = body
    return response


def _refused_certificate() -> requests.exceptions.SSLError:
    refused = ssl.SSLCertVerificationError(1, "self-signed")
    refused.verify_message = "self-signed certificate"
    return requests.exceptions.SSLError(refused)


FAILURES = [
    pytest.param(
        _refused_certificate(),
        502,
        "Verify SSL certificate",
        id="certificate",
    ),
    pytest.param(requests.exceptions.ConnectTimeout("slow"), 504, "timed out", id="connect-timeout"),
    pytest.param(requests.exceptions.ReadTimeout("slow"), 504, "timed out", id="read-timeout"),
    pytest.param(requests.exceptions.ConnectionError("refused"), 502, "Couldn't connect", id="refused"),
    pytest.param(LocationParseError("nas..lan"), 500, "Couldn't load libraries", id="mistyped-host"),
]


def _library_call(client, route: str):
    if route == "get":
        return client.get(f"/api/libraries?url={URL}&token=tok", headers=AUTH)
    return client.post("/api/plex/libraries", headers=AUTH, json={"url": URL, "token": "tok"})


@pytest.mark.parametrize("route", ["get", "post"])
class TestPlexLibraryFailures:
    @pytest.mark.parametrize(("error", "status", "words"), FAILURES)
    def test_request_failure_gets_its_own_status_and_words(self, client, route, error, status, words):
        with patch("requests.get", side_effect=error):
            resp = _library_call(client, route)

        assert resp.status_code == status
        assert words.lower() in resp.get_json()["error"].lower()

    @pytest.mark.parametrize("response", [_web_page(), _json(b"[1]"), _json(b'{"MediaContainer": 5}')])
    def test_answer_that_is_not_plex_says_so(self, client, route, response):
        with patch("requests.get", return_value=response):
            resp = _library_call(client, route)

        assert resp.status_code == 502
        assert "may not be pointing at a Plex server" in resp.get_json()["error"]


class TestPlexConnectionTest:
    @pytest.mark.parametrize("response", [_web_page(), _json(b"[1]")])
    def test_answer_that_is_not_plex_says_so(self, client, response):
        with patch("requests.get", return_value=response):
            resp = client.post("/api/plex/test", headers=AUTH, json={"url": URL, "token": "tok"})

        assert resp.status_code == 200
        assert "may not be pointing at a Plex server" in resp.get_json()["error"]

    def test_mistyped_host_is_an_invalid_url(self, client):
        with patch("requests.get", side_effect=LocationParseError("nas..lan")):
            resp = client.post("/api/plex/test", headers=AUTH, json={"url": URL, "token": "tok"})

        assert resp.status_code == 200
        assert resp.get_json()["error"].startswith("Invalid URL")


class TestUrlWithoutToken:
    def test_url_without_its_token_does_not_list_the_saved_server(self, client):
        settings = get_settings_manager()
        settings.set("plex_url", "http://saved:32400")
        settings.set("plex_token", "saved-token")

        with patch("requests.get") as get, patch("media_preview_generator.plex_client.plex_server") as connect:
            resp = client.get(f"/api/libraries?url={URL}", headers=AUTH)

        assert resp.status_code == 400
        assert resp.get_json()["error"] == "Enter the Plex URL and token."
        get.assert_not_called()
        connect.assert_not_called()


def _servers(*ids: str) -> None:
    get_settings_manager().set(
        "media_servers",
        [
            {"id": sid, "type": "emby", "name": sid.title(), "enabled": True, "url": f"http://{sid}:8096", "auth": {}}
            for sid in ids
        ],
    )


class TestAllConfiguredServers:
    def test_a_failing_server_is_named_and_the_others_are_listed(self, client):
        _servers("one", "two", "three")
        good = MagicMock()
        good.list_libraries.return_value = [
            Library(id="1", name="Shows", enabled=True, kind="tvshows", remote_paths=())
        ]
        bad = MagicMock()
        bad.list_libraries.side_effect = requests.exceptions.ConnectionError("refused")
        registry = MagicMock()
        registry.get.side_effect = lambda sid: bad if sid == "two" else good

        with patch("media_preview_generator.servers.ServerRegistry.from_settings", return_value=registry) as build:
            resp = client.get("/api/libraries", headers=AUTH)

        body = resp.get_json()
        assert resp.status_code == 200
        assert [row["server_id"] for row in body["libraries"]] == ["one", "three"]
        assert [(e["server_id"], e["server_name"]) for e in body["errors"]] == [("two", "Two")]
        assert "refused" in body["errors"][0]["error"]
        build.assert_called_once()

    @pytest.mark.parametrize(
        ("kind", "agent", "plain", "shown"),
        [
            ("episode", "tv.plex.agents.series", "show", "show"),
            ("episode", "dev.sportarr.agents.sports", "show", "sports"),
            ("movie", "tv.plex.agents.movie", "movie", "movie"),
            ("movie", "com.plexapp.agents.none", "movie", "other_videos"),
            ("photo", "", "photo", "photo"),
            ("movies", "", "movie", "movie"),
            ("tvshows", "", "show", "show"),
            ("homevideos", "", "", "home_videos"),
            ("musicvideos", "", "", "music_videos"),
            (None, "", "", "mixed"),
            ("boxsets", "", "", "boxsets"),
        ],
    )
    def test_every_vendor_type_name_reaches_the_pickers_as_one(self, client, kind, agent, plain, shown):
        _servers("one")
        server = MagicMock()
        server.list_libraries.return_value = [
            Library(id="1", name="L", enabled=True, kind=kind, agent=agent, remote_paths=())
        ]
        registry = MagicMock()
        registry.get.return_value = server

        with patch("media_preview_generator.servers.ServerRegistry.from_settings", return_value=registry):
            body = client.get("/api/libraries", headers=AUTH).get_json()

        assert (body["libraries"][0]["type"], body["libraries"][0]["display_type"]) == (plain, shown)
        assert "errors" not in body

    @pytest.mark.parametrize(
        ("kind", "agent", "label"),
        [
            ("episode", "com.example.agents.sportarr", "sports"),
            ("movie", "com.plexapp.agents.none", "other_videos"),
            ("movie", "tv.plex.agents.movie", "movie"),
        ],
    )
    def test_plexs_agent_tells_sports_and_home_videos_apart(self, client, kind, agent, label):
        _servers("one")
        server = MagicMock()
        server.list_libraries.return_value = [
            Library(id="1", name="L", enabled=True, kind=kind, remote_paths=(), agent=agent)
        ]
        registry = MagicMock()
        registry.get.return_value = server

        with patch("media_preview_generator.servers.ServerRegistry.from_settings", return_value=registry):
            body = client.get("/api/libraries", headers=AUTH).get_json()

        assert body["libraries"][0]["display_type"] == label


class TestOneConfiguredServer:
    def _ask(self, client, server_id: str, *, failure: Exception | None = None):
        _servers("one")
        server = MagicMock()
        server.list_libraries.return_value = [Library(id="1", name="L", enabled=True, kind="movies", remote_paths=())]
        server.list_libraries.side_effect = failure
        registry = MagicMock()
        registry.get.return_value = server
        with patch("media_preview_generator.servers.ServerRegistry.from_settings", return_value=registry):
            return client.get(f"/api/libraries?server_id={server_id}", headers=AUTH)

    def test_lists_its_libraries(self, client):
        resp = self._ask(client, "one")

        assert resp.status_code == 200
        assert [(row["server_id"], row["name"]) for row in resp.get_json()["libraries"]] == [("one", "L")]

    def test_unknown_server_is_404(self, client):
        resp = self._ask(client, "nope")

        assert (resp.status_code, resp.get_json()["libraries"]) == (404, [])

    def test_disabled_server_has_no_libraries(self, client):
        get_settings_manager().set("media_servers", [{"id": "off", "type": "emby", "enabled": False}])

        resp = client.get("/api/libraries?server_id=off", headers=AUTH)

        assert (resp.status_code, resp.get_json()) == (200, {"libraries": []})

    def test_failing_server_is_502_with_the_reason(self, client):
        resp = self._ask(client, "one", failure=requests.exceptions.ConnectionError("refused"))

        assert resp.status_code == 502
        assert "refused" in resp.get_json()["error"]
