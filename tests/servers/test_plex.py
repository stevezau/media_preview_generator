"""Constructing a Plex server, testing its connection, refreshes and webhooks."""

# ruff: noqa: F811 - imported fixtures

from __future__ import annotations

import re
from unittest.mock import MagicMock, patch

import pytest
import requests
from urllib3.exceptions import LocationParseError

from media_preview_generator.servers import (
    ConnectionResult,
    PlexServer,
    ServerConfig,
    ServerType,
    WebhookEvent,
)
from tests.conftest import plex_server_config, tls_error
from tests.helpers.plex_wrapper import plex_server_under_test, plex_wrapper  # noqa: F401 - fixtures


class TestConstruction:
    def test_construction_does_not_connect(self, mock_config):
        # Constructing a wrapper should be cheap; no plexapi import call yet.
        with patch("media_preview_generator.servers.plex_client.plex_server") as connect:
            PlexServer(plex_server_config(mock_config))
            connect.assert_not_called()

    def test_connect_is_thread_safe_under_concurrent_cold_hits(self, mock_config):
        """N parallel workers cold-hitting ``connect`` MUST establish
        exactly ONE underlying ``plexapi.PlexServer``.

        Without a lock around the lazy ``if self._plex is None`` guard, workers seeing ``None`` together would each
        open a connection, TLS handshake included, and all but one would be dropped.

        Pin: across 16 concurrent ``connect`` calls, the underlying
        ``plex_client.plex_server`` builder runs exactly once.
        """
        import threading

        wrapper = PlexServer(plex_server_config(mock_config))
        sentinel = object()
        call_count = {"n": 0}
        # Block until every thread has reached connect, so the test
        # actually exercises the race window. Without the barrier the
        # threads serialize naturally and the lock is never contended.
        ready = threading.Event()
        results: list[object] = []
        results_lock = threading.Lock()

        def slow_build(*_args, **_kwargs):
            # Simulate the real ~300ms TLS+probe cost so all threads
            # are guaranteed to be inside ``connect`` together.
            ready.wait(timeout=2)
            call_count["n"] += 1
            return sentinel

        with patch("media_preview_generator.servers.plex_client.plex_server", side_effect=slow_build):
            threads = [threading.Thread(target=lambda: results.append(wrapper.connect())) for _ in range(16)]
            for t in threads:
                t.start()
            ready.set()
            for t in threads:
                t.join(timeout=5)

        with results_lock:
            assert call_count["n"] == 1, (
                f"Expected exactly 1 underlying connection across 16 concurrent cold-hits; "
                f"got {call_count['n']}. The lazy-init lock regressed."
            )
            assert len(results) == 16, "every thread must get an answer back"
            assert all(r is sentinel for r in results), (
                f"All {len(results)} threads MUST receive the same connection instance"
            )


class TestTestConnection:
    def test_success_carries_identity(self, plex_wrapper):
        with patch("media_preview_generator.servers.plex_connection.requests.get") as get:
            response = MagicMock()
            response.json.return_value = {
                "MediaContainer": {
                    "machineIdentifier": "abc123",
                    "friendlyName": "Home Plex",
                    "version": "1.40.0",
                }
            }
            response.raise_for_status.return_value = None
            get.return_value = response

            result = plex_wrapper.test_connection()

        assert isinstance(result, ConnectionResult)
        assert result.ok is True
        assert result.server_id == "abc123"
        assert result.server_name == "Home Plex"
        assert result.version == "1.40.0"

    def test_a_container_id_is_not_a_name(self, plex_wrapper):
        with patch("media_preview_generator.servers.plex_connection.requests.get") as get:
            get.return_value.json.return_value = {
                "MediaContainer": {"machineIdentifier": "abc123", "friendlyName": "0f3c9a7d21be"}
            }

            result = plex_wrapper.test_connection()

        assert (result.ok, result.server_id, result.server_name) == (True, "abc123", None)

    @pytest.mark.parametrize(
        ("url", "token"), [("", ""), ("http://plex:32400", ""), ("", "t")], ids=["neither", "url-only", "token-only"]
    )
    def test_missing_credentials_short_circuits(self, mock_config, url, token):
        mock_config.plex_url = url
        mock_config.plex_token = token
        wrapper = PlexServer(plex_server_config(mock_config))

        # Patch requests.get to prove the short-circuit avoided a wasted call.
        with patch("media_preview_generator.servers.plex_connection.requests.get") as get:
            result = wrapper.test_connection()

        assert result.ok is False
        get.assert_not_called()
        assert result.message == "The Plex URL and token are required."

    def test_a_refused_connection_says_it_couldnt_connect(self, plex_wrapper):
        with patch("media_preview_generator.servers.plex_connection.requests.get") as get:
            get.side_effect = requests.exceptions.ConnectionError("Connection refused")

            result = plex_wrapper.test_connection()

        url = plex_wrapper.server_config.url.rstrip("/")
        assert result.ok is False
        assert result.message.startswith(f"Couldn't connect to Plex at {url}: Connection refused. ")

    def test_timeout_returns_failure(self, plex_wrapper):
        with patch("media_preview_generator.servers.plex_connection.requests.get") as get:
            get.side_effect = requests.exceptions.Timeout()

            result = plex_wrapper.test_connection()

        assert result.ok is False
        assert get.call_count == 1, "timeout path must have hit the network"
        assert re.search(r"\btimed out\b", result.message, re.IGNORECASE), (
            f"timeout message must contain 'timed out' as a phrase, got {result.message!r}"
        )

    def test_unauthorized_returns_specific_message(self, plex_wrapper):
        with patch("media_preview_generator.servers.plex_connection.requests.get") as get:
            err_response = MagicMock(status_code=401)
            err = requests.exceptions.HTTPError(response=err_response)
            response = MagicMock()
            response.raise_for_status.side_effect = err
            get.return_value = response

            result = plex_wrapper.test_connection()

        assert result.ok is False
        assert get.call_count == 1, "401 path must have hit the network"
        assert re.search(r"\b401\b", result.message), f"expected '401' as a standalone token in {result.message!r}"
        assert "rejected" in result.message.lower(), f"401 must say the token was rejected, got {result.message!r}"
        assert result.auth_rejected is True

    def test_ssl_error_returns_specific_message(self, plex_wrapper):
        with patch("media_preview_generator.servers.plex_connection.requests.get") as get:
            get.side_effect = tls_error("certificate verify failed", verify_message="self-signed certificate")

            result = plex_wrapper.test_connection()

        # Production format: "Couldn't verify the SSL certificate: <handshake reason>. ...".
        assert result.ok is False
        assert get.call_count == 1, "SSL error path must have hit the network"
        assert re.search(r"\bSSL\b", result.message), f"SSL error must surface 'SSL' as a word, got {result.message!r}"
        # The underlying exception text MUST be surfaced so the user can
        # see why verification failed (cert/hostname/etc).
        assert "self-signed certificate" in result.message, (
            f"underlying SSL error must be surfaced for diagnosis, got {result.message!r}"
        )


class TestTriggerRefresh:
    @pytest.mark.parametrize("verify_ssl", [True, False])
    def test_dispatches_to_partial_scan(self, verify_ssl):
        server = _saved_server(verify_ssl=verify_ssl)
        with patch("media_preview_generator.servers.plex_client.trigger_plex_partial_scan") as scan:
            server.trigger_refresh(item_id=None, remote_path="/m/foo.mkv")

        scan.assert_called_once_with(
            plex_url="http://plex:32400",
            plex_token="t",
            unresolved_paths=["/m/foo.mkv"],
            verify_ssl=verify_ssl,
            server_display_name="Saved Plex",
        )

    def test_no_path_no_op(self, plex_wrapper):
        with patch("media_preview_generator.servers.plex_client.trigger_plex_partial_scan") as scan:
            plex_wrapper.trigger_refresh(item_id="42", remote_path=None)
            scan.assert_not_called()

    def test_swallows_exceptions(self, plex_wrapper):
        """Trigger MUST attempt the scan call AND swallow exceptions.

        "Didn't raise" alone would also pass an early return before ``trigger_plex_partial_scan``, and the library
        would never be rescanned.
        """
        with patch("media_preview_generator.servers.plex_client.trigger_plex_partial_scan") as scan:
            scan.side_effect = RuntimeError("network is down")
            plex_wrapper.trigger_refresh(item_id=None, remote_path="/m/foo.mkv")
            assert scan.call_count >= 1, "trigger_refresh must attempt trigger_plex_partial_scan even when it raises"


class TestParseWebhook:
    def test_library_new_with_rating_key(self, plex_wrapper):
        payload = {
            "event": "library.new",
            "Metadata": {"ratingKey": "12345", "type": "episode"},
            "Server": {"uuid": "abc123", "title": "Home Plex"},
        }
        ev = plex_wrapper.parse_webhook(payload, headers={})
        assert isinstance(ev, WebhookEvent)
        assert ev.event_type == "library.new"
        assert ev.item_id == "12345"
        assert ev.remote_path is None

    def test_irrelevant_event_returns_none(self, plex_wrapper):
        for event_type in ["media.play", "media.stop", "media.pause", "media.resume"]:
            payload = {"event": event_type, "Metadata": {"ratingKey": "1"}}
            assert plex_wrapper.parse_webhook(payload, headers={}) is None

    def test_non_dict_payload_returns_none(self, plex_wrapper):
        assert plex_wrapper.parse_webhook("string-payload", headers={}) is None  # type: ignore[arg-type]

    def test_missing_rating_key_yields_none_item_id(self, plex_wrapper):
        ev = plex_wrapper.parse_webhook({"event": "library.new", "Metadata": {}}, headers={})
        assert ev is not None
        assert ev.item_id is None


def _saved_server(**overrides):
    """A :class:`PlexServer` built the way production builds one, from a saved :class:`ServerConfig`."""
    values = {
        "id": "plex-saved",
        "type": ServerType.PLEX,
        "name": "Saved Plex",
        "enabled": True,
        "url": "http://plex:32400",
        "auth": {"token": "t"},
        "libraries": [],
        "output": {},
    }
    values.update(overrides)
    return PlexServer(ServerConfig(**values))


class TestSavedServerWithoutAConfigFolderKey:
    def test_setup_health_says_the_folder_is_not_configured(self):
        """The publisher writes nothing without the key, so Setup Health must not assume ``/plex``."""
        with patch.object(PlexServer, "connect", side_effect=ConnectionError("offline")):
            with patch(
                "media_preview_generator.servers.plex_connection.requests.get",
                side_effect=requests.ConnectionError("x"),
            ):
                payload = _saved_server().previews_readiness()

        row = next(s for s in payload["sections"] if s["id"] == "plex_config_folder")["checks"][0]
        assert row["ok"] is False
        assert row["current"] == "unset"
        assert row["meta"] == {"path": ""}


class TestConnectionFailureTexts:
    """What Test connection says on the Servers page."""

    @staticmethod
    def _answer(server, *, status=None, raises=None, body_error=None):
        response = MagicMock()
        if status is not None:
            response.raise_for_status.side_effect = requests.HTTPError(response=MagicMock(status_code=status))
        if body_error is not None:
            response.json.side_effect = body_error
        with patch(
            "media_preview_generator.servers.plex_connection.requests.get", return_value=response, side_effect=raises
        ):
            return server.test_connection()

    @pytest.mark.parametrize(
        ("status", "text"),
        [
            (401, "Re-authenticate with Plex or check your token."),
            (403, "Ensure your account has access."),
            (404, "Check 'http://plex:32400' is your Plex base URL."),
            (500, "Plex returned HTTP 500."),
        ],
    )
    def test_an_http_error_says_what_to_do(self, status, text):
        result = self._answer(_saved_server(), status=status)

        assert result.ok is False
        assert result.message.endswith(text)

    def test_a_web_page_is_not_a_plex_server(self):
        """requests' own JSONDecodeError is also a RequestException."""
        error = requests.exceptions.JSONDecodeError("Expecting value", "<html>", 0)

        result = self._answer(_saved_server(), body_error=error)

        assert result.message.startswith("Server responded but did not return valid Plex data.")

    @pytest.mark.parametrize("answer", [[1], {"MediaContainer": 5}])
    def test_json_that_is_not_a_media_container_is_not_a_plex_server(self, answer):
        response = MagicMock()
        response.json.return_value = answer

        with patch("media_preview_generator.servers.plex_connection.requests.get", return_value=response):
            result = _saved_server().test_connection()

        assert result.ok is False
        assert result.message.startswith("Server responded but did not return valid Plex data.")

    def test_a_mistyped_host_is_an_invalid_url(self):
        """urllib3 refuses hosts like nas..lan with a ValueError that isn't a requests one."""
        result = self._answer(_saved_server(), raises=LocationParseError("nas..lan"))

        assert result.message.startswith("Invalid URL")

    def test_a_url_without_a_scheme(self):
        result = self._answer(_saved_server(url="plex:32400"), raises=requests.exceptions.MissingSchema("x"))

        assert result.message == "Invalid URL 'plex:32400'. Include the scheme, e.g. http://plex:32400."

    @pytest.mark.parametrize(
        "failure",
        [requests.ConnectionError("refused"), requests.Timeout(), requests.exceptions.InvalidURL("bad")],
        ids=["unreachable", "timeout", "invalid-url"],
    )
    def test_a_password_in_the_url_is_masked(self, failure):
        server = _saved_server(url="http://bob:hunter2@plex:32400")

        result = self._answer(server, raises=failure)

        assert "bob:" in result.message
        assert "hunter2" not in result.message


def test_analyze_item_puts_the_items_analyze_once(plex_server_under_test):
    plex = plex_server_under_test.connect.return_value

    plex_server_under_test.analyze_item("11")

    plex.query.assert_called_once_with("/library/metadata/11/analyze", method=plex._session.put)
