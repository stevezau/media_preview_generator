"""The Plex routes: connection test, libraries, server list, config folder pin and webhooks."""

# ruff: noqa: F811 - imported fixtures

import time
from concurrent.futures import ThreadPoolExecutor
from unittest.mock import MagicMock, patch

import pytest
from loguru import logger

from tests.conftest import tls_error
from tests.helpers.plex_server import save_plex_server
from tests.helpers.routes_app import (
    _api_headers,
    client,  # noqa: F401 - fixtures
)

SHARED_FLASK_APP = True


MODULE_APP_ENV = {"CONFIG_DIR": "{config_dir}", "WEB_AUTH_TOKEN": "test-token-12345678", "WEB_PORT": "8099"}


MODULE_APP_SETTINGS = {"setup_complete": True}


MODULE_APP_AUTH_TOKEN = "test-token-12345678"


# The api blueprint is exempt from CSRF; tests of the forms turn it on themselves.
MODULE_APP_CONFIG = {"WTF_CSRF_ENABLED": False}


# ---------------------------------------------------------------------------
# Plex Test Connection
# ---------------------------------------------------------------------------


class TestPlexTestConnection:
    """Test /api/plex/test endpoint."""

    @patch("requests.get")
    def test_plex_test_success(self, mock_get, client):
        save_plex_server()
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
        save_plex_server()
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
        save_plex_server()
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
        save_plex_server("https://plex:32400", "test-token")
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

        save_plex_server("http://plex:32400", "bad-token")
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

        save_plex_server("http://example.com", "test-token")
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
        import requests

        mock_response = MagicMock()
        mock_response.raise_for_status = MagicMock()
        mock_response.json.side_effect = requests.exceptions.JSONDecodeError("Expecting value", "<html>", 0)
        mock_get.return_value = mock_response

        save_plex_server("http://example.com", "test-token")
        resp = client.post(
            "/api/plex/test",
            headers=_api_headers(),
            json={"url": "http://example.com", "token": "test-token"},
        )
        assert resp.status_code == 200
        body = resp.get_json()
        assert body["success"] is False
        assert "may not be pointing at a Plex server" in body["error"]
        assert "valid Plex data" in body["error"]


# ---------------------------------------------------------------------------
# Plex webhook status: loopback warning
# ---------------------------------------------------------------------------


class TestPlexWebhookStatusLoopbackWarning:
    """``loopback_in_docker_warning`` warns only for loopback URLs inside Docker."""

    def test_loopback_url_in_docker_warns(self):
        from media_preview_generator.web.plex_webhook_registration import loopback_in_docker_warning

        with patch("media_preview_generator.web.plex_webhook_registration.is_docker_environment", return_value=True):
            warning = loopback_in_docker_warning("http://localhost:9191/api/webhooks/incoming")
        assert warning and "http://localhost:9191/api/webhooks/incoming" in warning

    def test_loopback_url_outside_docker_is_fine(self):
        from media_preview_generator.web.plex_webhook_registration import loopback_in_docker_warning

        with patch("media_preview_generator.web.plex_webhook_registration.is_docker_environment", return_value=False):
            assert loopback_in_docker_warning("http://localhost:9191/x") is None

    def test_lan_url_in_docker_is_fine(self):
        from media_preview_generator.web.plex_webhook_registration import loopback_in_docker_warning

        with patch("media_preview_generator.web.plex_webhook_registration.is_docker_environment", return_value=True):
            assert loopback_in_docker_warning("http://192.168.1.50:9191/x") is None


# ---------------------------------------------------------------------------
# Plex Libraries API
# ---------------------------------------------------------------------------


class TestPlexLibrariesAPI:
    """Test /api/plex/libraries endpoint."""

    @patch("requests.get")
    def test_plex_libraries(self, mock_get, client):
        # Mock at the HTTP boundary (requests.get) instead of the in-module
        # _fetch_libraries_via_http helper. Mocking the helper lets a real bug
        # in the helper slip past — the webhook double-prefix regression
        # is exactly what this rule guards against.
        save_plex_server()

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

        resp = client.post("/api/plex/libraries", headers=_api_headers())
        assert resp.status_code == 200
        libs = resp.get_json()["libraries"]
        assert len(libs) == 1
        assert libs[0]["name"] == "Movies"
        assert libs[0]["type"] == "movie"
        # Verify the route really called Plex with the expected URL/token.
        call = mock_get.call_args
        assert call.args[0].startswith("http://plex:32400")
        assert call.kwargs["headers"]["X-Plex-Token"] == "test-token"

    def test_plex_libraries_no_creds(self, client):
        resp = client.post("/api/plex/libraries", headers=_api_headers())
        assert resp.status_code == 400
        # Pin reason — bare 400 collides with shape errors / sandbox failures.
        body = resp.get_json()
        assert "Enter the Plex URL and token." in body["error"]
        assert body["libraries"] == []

    @patch("requests.get")
    def test_plex_libraries_ssl_error_returns_specific_message(self, mock_get, client):
        """``SSLError`` subclasses ``ConnectionError``; it must still name the certificate, as with Plex's
        self-signed one on a direct IP address.
        """

        save_plex_server("https://192.168.1.10:32400", "tok")
        # Mock the HTTP boundary — requests.get raises, the in-module helper
        # propagates, and the route's SSLError handler converts to 502.
        mock_get.side_effect = tls_error("certificate verify failed", verify_message="self-signed certificate")

        resp = client.post("/api/plex/libraries", headers=_api_headers())
        assert resp.status_code == 502
        body = resp.get_json()
        assert "Couldn't verify the SSL certificate: self-signed certificate" in body["error"]
        assert "turn off Verify SSL certificate" in body["error"]

    @patch("requests.get")
    def test_plex_libraries_passes_verify_ssl_override(self, mock_get, client):
        """``verify_ssl`` in the body flows through to requests.get."""
        save_plex_server("https://plex:32400", "tok")

        mock_response = MagicMock()
        mock_response.json.return_value = {"MediaContainer": {"Directory": []}}
        mock_response.raise_for_status = MagicMock()
        mock_get.return_value = mock_response

        resp = client.post("/api/plex/libraries", headers=_api_headers(), json={"verify_ssl": False})
        assert resp.status_code == 200
        assert mock_get.call_args.kwargs["verify"] is False


# ---------------------------------------------------------------------------
# /api/plex/servers — connection-list transformation
# ---------------------------------------------------------------------------


class TestGetPlexServersConnectionList:
    """Test /api/plex/servers resource filtering and connection normalization."""

    def _configure_token(self):
        save_plex_server(token="test-plex-token")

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

    def test_missing_token_returns_400(self, client):
        from media_preview_generator.web.settings_manager import get_settings_manager

        sm = get_settings_manager()
        sm.apply_changes(deletes=["plex_token"])
        resp = client.get("/api/plex/servers", headers=_api_headers())

        assert resp.status_code == 400
        body = resp.get_json()
        assert body["servers"] == []
        assert "token" in body["error"].lower()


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

    def test_register_persists_url_onto_target_server(self, client, monkeypatch):
        self._seed_two_plex_servers()
        from media_preview_generator.web import plex_webhook_registration as pwh
        from media_preview_generator.web.settings_manager import get_settings_manager

        seen = {}

        def fake_register(token, url, auth_token=None, *, previous="", keep=()):
            seen["token"] = token
            seen["url"] = url
            seen["auth_token"] = auth_token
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

        def fake_register(token, url, auth_token=None, *, previous="", keep=()):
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

        def fake_register(token, url, auth_token=None, *, previous="", keep=()):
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

    @pytest.mark.parametrize("setup_complete", [False, True])
    def test_register_needs_sign_in_whether_or_not_setup_is_finished(self, client, monkeypatch, setup_complete):
        self._seed_two_plex_servers()
        from media_preview_generator.web import plex_webhook_registration as pwh
        from media_preview_generator.web.settings_manager import get_settings_manager

        register = MagicMock()
        monkeypatch.setattr(pwh, "register", register)
        monkeypatch.setattr(get_settings_manager(), "is_setup_complete", lambda: setup_complete)

        resp = client.post("/api/settings/plex_webhook/register", json={"server_id": "plex-b"})

        assert resp.status_code == 401
        register.assert_not_called()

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

    @staticmethod
    def _plex_tv(registered=()):
        """A stand-in for plexapi's ``MyPlexAccount`` with ``registered`` webhooks on it."""
        account = MagicMock()
        urls = list(registered)
        account.webhooks.side_effect = lambda: list(urls)
        account.deleteWebhook.side_effect = urls.remove
        account.urls = urls
        return account

    _A_URL = "https://a.example/api/webhooks/plex"
    _B_URL = "http://localhost/api/webhooks/server/plex-b"

    @pytest.mark.parametrize(
        ("server_id", "token", "removed", "kept"),
        [("plex-b", "TOKEN-B", _B_URL, _A_URL), (None, "TOKEN-A", _A_URL, _B_URL)],
        ids=["named-server", "default-server"],
    )
    def test_unregister_removes_only_that_servers_entry(self, client, server_id, token, removed, kept):
        self._seed_two_plex_servers()
        account = self._plex_tv([self._A_URL + "?token=s", self._B_URL + "?token=s"])

        with patch("plexapi.myplex.MyPlexAccount", return_value=account) as sign_in:
            resp = client.post(
                "/api/settings/plex_webhook/unregister",
                headers=_api_headers(),
                json={"server_id": server_id} if server_id else {},
            )

        assert resp.status_code == 200, resp.get_json()
        assert resp.get_json()["registered_in_plex"] is False
        sign_in.assert_called_once_with(token=token)
        account.deleteWebhook.assert_called_once_with(removed + "?token=s")
        assert account.urls == [kept + "?token=s"]

    def test_unregister_an_unknown_server_is_a_404(self, client):
        self._seed_two_plex_servers()

        resp = client.post(
            "/api/settings/plex_webhook/unregister", headers=_api_headers(), json={"server_id": "does-not-exist"}
        )

        assert resp.status_code == 404
        assert resp.get_json()["reason"] == "server_not_found"

    def test_unregister_reports_a_plex_tv_failure(self, client):
        self._seed_two_plex_servers()

        with patch("plexapi.myplex.MyPlexAccount", side_effect=OSError("unreachable")):
            resp = client.post(
                "/api/settings/plex_webhook/unregister", headers=_api_headers(), json={"server_id": "plex-a"}
            )

        assert resp.status_code == 502
        assert resp.get_json()["success"] is False
        assert resp.get_json()["reason"] == "network_error"

    @pytest.mark.parametrize(
        ("failing", "error", "reason", "status"),
        [
            ("sign_in", "Unauthorized", "unauthorized", 502),
            ("sign_in", "OSError", "network_error", 502),
            # plex.tv refusing the webhook list means no Plex Pass only when the account says it has none.
            ("webhooks", "Unauthorized", "plex_pass_required", 403),
            ("addWebhook", "OSError", "unknown", 502),
        ],
    )
    def test_register_answers_a_plex_tv_failure(self, client, failing, error, reason, status):
        from plexapi.exceptions import Unauthorized

        self._seed_two_plex_servers()
        exc = {"Unauthorized": Unauthorized("(401) no"), "OSError": OSError("unreachable")}[error]
        account = self._plex_tv()
        account.subscriptionActive = reason != "plex_pass_required"
        if failing != "sign_in":
            getattr(account, failing).side_effect = exc

        with patch(
            "plexapi.myplex.MyPlexAccount", return_value=account, side_effect=exc if failing == "sign_in" else None
        ):
            resp = client.post(
                "/api/settings/plex_webhook/register", headers=_api_headers(), json={"server_id": "plex-b"}
            )

        assert resp.status_code == status, resp.get_json()
        assert resp.get_json()["success"] is False
        assert resp.get_json()["reason"] == reason

    def test_two_registrations_at_once_share_one_new_secret(self, client):
        from media_preview_generator.web.plex_webhook_registration import plex_webhook_auth_token
        from media_preview_generator.web.settings_manager import get_settings_manager

        settings = get_settings_manager()
        read = settings.get

        def slow_get(key, default=None):
            value = read(key, default)
            time.sleep(0.05)
            return value

        with patch.object(settings, "get", side_effect=slow_get), ThreadPoolExecutor(2) as pool:
            first, second = pool.map(lambda _: plex_webhook_auth_token(), range(2))

        assert first == second == settings.get("webhook_secret")

    def test_a_failed_registration_keeps_the_secret_and_says_neither(self, client):
        from media_preview_generator.web.settings_manager import get_settings_manager

        self._seed_two_plex_servers()
        get_settings_manager().set("webhook_secret", "kept-webhook-secret")
        account = self._plex_tv()
        account.addWebhook.side_effect = OSError(
            "POST https://plex.tv/api/v2/user/webhooks?token=kept-webhook-secret&auth=test-token-12345678"
        )
        messages = []
        sink = logger.add(lambda m: messages.append(str(m)), level="DEBUG")
        try:
            with patch("plexapi.myplex.MyPlexAccount", return_value=account):
                resp = client.post(
                    "/api/settings/plex_webhook/register", headers=_api_headers(), json={"server_id": "plex-b"}
                )
        finally:
            logger.remove(sink)

        assert resp.status_code == 502
        assert get_settings_manager().get("webhook_secret") == "kept-webhook-secret"
        assert "kept-webhook-secret" not in resp.get_data(as_text=True) + "".join(messages)

    def test_senders_using_the_access_token_keep_working_after_registering(self, client):
        from media_preview_generator.web.settings_manager import get_settings_manager

        self._seed_two_plex_servers()
        account = self._plex_tv()

        with patch("plexapi.myplex.MyPlexAccount", return_value=account):
            resp = client.post(
                "/api/settings/plex_webhook/register", headers=_api_headers(), json={"server_id": "plex-b"}
            )

        assert resp.status_code == 200, resp.get_json()
        secret = get_settings_manager().get("webhook_secret")
        assert secret and secret != "test-token-12345678"
        assert account.addWebhook.call_args.args[0].endswith(f"?token={secret}")
        for token in (secret, "test-token-12345678"):
            sent = client.post("/api/webhooks/radarr", headers={"X-Auth-Token": token}, json={"eventType": "Test"})
            assert sent.status_code == 200, sent.get_json()

    def test_status_warns_about_a_loopback_url_in_docker(self, client):
        self._seed_two_plex_servers()

        with (
            patch("plexapi.myplex.MyPlexAccount", return_value=self._plex_tv()),
            patch("media_preview_generator.web.plex_webhook_registration.is_docker_environment", return_value=True),
        ):
            resp = client.get("/api/settings/plex_webhook/status?server_id=plex-b", headers=_api_headers())

        assert self._B_URL in resp.get_json()["warning"]

    @pytest.mark.parametrize("plex_tv_down", [False, True], ids=["plex-tv-up", "plex-tv-down"])
    def test_deleting_a_server_unregisters_its_webhook(self, client, plex_tv_down):
        from media_preview_generator.web.settings_manager import get_settings_manager

        self._seed_two_plex_servers()
        account = self._plex_tv([self._A_URL + "?token=s"])

        with patch(
            "plexapi.myplex.MyPlexAccount",
            return_value=account,
            side_effect=OSError("unreachable") if plex_tv_down else None,
        ) as sign_in:
            resp = client.delete("/api/servers/plex-a", headers=_api_headers())

        assert resp.status_code == 200
        assert [s["id"] for s in get_settings_manager().get("media_servers")] == ["plex-b"]
        sign_in.assert_called_once_with(token="TOKEN-A")
        assert account.urls == ([self._A_URL + "?token=s"] if plex_tv_down else [])


class TestPlexPinCheck:
    """The plex.tv sign-in routes: creating a PIN, and handing the auth token to the client once it is approved."""

    def test_creating_a_pin_returns_the_sign_in_link(self, client):
        from media_preview_generator.web.settings_manager import get_settings_manager

        response = MagicMock()
        response.json.return_value = {"id": 12345, "code": "ABCD"}
        client_id = get_settings_manager().get_client_identifier()

        with patch("requests.post", return_value=response) as post:
            resp = client.post("/api/plex/auth/pin", headers=_api_headers())

        assert resp.status_code == 200
        data = resp.get_json()
        assert (data["id"], data["code"]) == (12345, "ABCD")
        assert data["auth_url"].startswith(f"https://app.plex.tv/auth#?clientID={client_id}&code=ABCD&")
        assert post.call_args.args[0] == "https://plex.tv/api/v2/pins"
        assert post.call_args.kwargs["headers"]["X-Plex-Client-Identifier"] == client_id

    def test_plex_tv_is_told_the_apps_name_and_version(self, client):
        from media_preview_generator import __version__

        response = MagicMock()
        response.json.return_value = {"id": 12345, "code": "ABCD"}

        with patch("requests.post", return_value=response) as post:
            data = client.post("/api/plex/auth/pin", headers=_api_headers()).get_json()

        headers = post.call_args.kwargs["headers"]
        assert (headers["X-Plex-Product"], headers["X-Plex-Version"]) == ("Media Preview Generator", __version__)
        assert data["auth_url"].endswith("&context%5Bdevice%5D%5Bproduct%5D=Media%20Preview%20Generator")

    @pytest.mark.parametrize(
        ("method", "path", "plextv_call", "error"),
        [
            ("POST", "/api/plex/auth/pin", "requests.post", "Couldn't start Plex sign-in"),
            ("POST", "/api/plex/auth/pin/12345", "requests.get", "Couldn't check Plex sign-in"),
        ],
    )
    def test_plex_tv_being_unreachable_is_reported(self, client, method, path, plextv_call, error):
        import requests

        with patch(plextv_call, side_effect=requests.ConnectionError("refused")):
            resp = client.open(path, method=method, headers=_api_headers())

        assert resp.status_code == 500
        assert resp.get_json() == {"error": error}

    @staticmethod
    def _stub_plextv(monkeypatch, auth_token):
        import requests as _requests

        response = MagicMock()
        response.status_code = 200
        response.json.return_value = {"id": 12345, "code": "ABCD", "authToken": auth_token}
        monkeypatch.setattr(_requests, "get", lambda *a, **kw: response)

    @pytest.mark.parametrize("setup_complete", [False, True], ids=["in-setup", "after-setup"])
    def test_an_authenticated_pin_returns_the_token_and_saves_nothing(self, client, monkeypatch, setup_complete):
        """The pages save it on the server entry; without it the saved server has none."""
        from media_preview_generator.web.settings_manager import get_settings_manager

        get_settings_manager().set("setup_complete", setup_complete)
        before = get_settings_manager().get_all()
        self._stub_plextv(monkeypatch, "secret-plex-token-from-plextv")

        resp = client.post("/api/plex/auth/pin/12345", headers=_api_headers())

        assert resp.status_code == 200
        data = resp.get_json()
        assert data["authenticated"] is True
        assert data["auth_token"] == "secret-plex-token-from-plextv"
        assert get_settings_manager().get_all() == before

    def test_another_site_cannot_run_the_pin_check_in_a_signed_in_browser(self, authed_client, monkeypatch):
        """The check hands back the account's token, so it is a POST: the CSRF check covers it."""
        from media_preview_generator.web.settings_manager import get_settings_manager

        get_settings_manager().set("setup_complete", False)
        self._stub_plextv(monkeypatch, "someone-elses-token")
        monkeypatch.setitem(authed_client.application.config, "WTF_CSRF_ENABLED", True)

        assert authed_client.get("/api/plex/auth/pin/12345").status_code == 405
        assert authed_client.post("/api/plex/auth/pin/12345", json={}).status_code == 400

    def test_a_pin_plex_tv_has_not_authenticated_yet_returns_a_null_token(self, client, monkeypatch):
        self._stub_plextv(monkeypatch, None)

        resp = client.post("/api/plex/auth/pin/12345", headers=_api_headers())

        assert resp.status_code == 200
        data = resp.get_json()
        assert data["authenticated"] is False
        assert data["auth_token"] is None
