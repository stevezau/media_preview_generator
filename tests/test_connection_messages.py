"""Tests for the shared connection-failure wording."""

from media_preview_generator.servers.connection_messages import ssl_failed_message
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
        import requests

        message = ssl_failed_message(requests.exceptions.SSLError("EOF occurred in violation of protocol"))

        assert message.startswith("Couldn't connect over HTTPS: EOF occurred in violation of protocol. ")
        assert "Verify SSL" not in message
