"""Tests for the shared connection-failure wording."""

import socket

import pytest
import requests

from media_preview_generator.servers import connection_messages
from media_preview_generator.servers.connection_messages import ssl_failed_message, unreachable_message
from tests.conftest import tls_error


class TestSslFailedMessage:
    def test_names_the_certificate_problem_when_the_certificate_is_refused(self):
        error = tls_error(
            "[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed", verify_message="self-signed certificate"
        )

        message = ssl_failed_message(error)

        assert message.startswith("Couldn't verify the SSL certificate: self-signed certificate. ")
        assert "turn off Verify SSL certificate" in message
        assert "REQUESTS_CA_BUNDLE" in message
        assert "HTTPSConnectionPool" not in message

    def test_points_at_the_scheme_when_an_https_url_hits_an_http_port(self):
        error = tls_error("[SSL: WRONG_VERSION_NUMBER] wrong version number (_ssl.c:1000)")

        message = ssl_failed_message(error)

        assert message == (
            "Couldn't connect over HTTPS: [SSL: WRONG_VERSION_NUMBER] wrong version number (_ssl.c:1000). "
            "Check that the URL's http:// or https:// matches what the server uses on that port."
        )

    def test_uses_the_error_text_when_there_is_no_handshake_error(self):
        message = ssl_failed_message(requests.exceptions.SSLError("EOF occurred in violation of protocol"))

        assert message.startswith("Couldn't connect over HTTPS: EOF occurred in violation of protocol. ")
        assert "Verify SSL" not in message


def _refused() -> requests.exceptions.ConnectionError:
    """The error a real request gives when nothing listens at its address."""
    with socket.socket() as listener:
        listener.bind(("127.0.0.1", 0))
        port = listener.getsockname()[1]
    with pytest.raises(requests.exceptions.ConnectionError) as caught:
        requests.get(f"http://127.0.0.1:{port}", timeout=5)
    return caught.value


class TestUnreachableMessage:
    def test_gives_the_systems_reason_without_the_wrappers_around_it(self):
        message = unreachable_message("Emby", "http://emby:8096", _refused())

        assert message == (
            "Couldn't connect to Emby at http://emby:8096: Connection refused. "
            "Check the URL, that the server is running, and that no firewall or VPN blocks it from this container."
        )

    @pytest.mark.parametrize(
        "url", ["http://localhost:8096", "https://LOCALHOST", "http://127.0.0.1:8096", "http://[::1]:8096/emby"]
    )
    def test_says_what_localhost_means_inside_a_container(self, url, monkeypatch):
        monkeypatch.setattr(connection_messages, "is_docker_environment", lambda: True)
        message = unreachable_message("Jellyfin", url, "Connection refused")

        assert message == (
            f"Couldn't connect to Jellyfin at {url}: Connection refused. "
            "Inside Docker, localhost is this app's own container. Use your server's IP address."
        )

    def test_localhost_is_the_right_address_outside_a_container(self, monkeypatch):
        monkeypatch.setattr(connection_messages, "is_docker_environment", lambda: False)
        message = unreachable_message("Jellyfin", "http://localhost:8096", "Connection refused")

        assert message.startswith(
            "Couldn't connect to Jellyfin at http://localhost:8096: Connection refused. Check the URL"
        )

    @pytest.mark.parametrize("url", ["http://localhost.example.org:8096", "http://[broken", "10.0.0.5"])
    def test_any_other_address_gets_the_general_advice(self, url, monkeypatch):
        monkeypatch.setattr(connection_messages, "is_docker_environment", lambda: True)
        assert "localhost is" not in unreachable_message("Jellyfin", url, "Connection refused")
