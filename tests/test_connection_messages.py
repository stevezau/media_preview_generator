"""Tests for the shared connection-failure wording."""

import ssl

import requests
from urllib3.exceptions import MaxRetryError
from urllib3.exceptions import SSLError as Urllib3SSLError

from media_preview_generator.servers.connection_messages import ssl_failed_message


class TestSslFailedMessage:
    def test_names_the_handshake_reason_when_wrapped_by_requests(self):
        handshake = ssl.SSLCertVerificationError(1, "[SSL: CERTIFICATE_VERIFY_FAILED] certificate verify failed")
        handshake.verify_message = "self-signed certificate"
        error = requests.exceptions.SSLError(MaxRetryError(None, "/", reason=Urllib3SSLError(handshake)))

        message = ssl_failed_message(error)

        assert message.startswith("Couldn't verify the SSL certificate: self-signed certificate. ")
        assert "HTTPSConnectionPool" not in message
        assert "Max retries" not in message

    def test_falls_back_to_the_error_text_when_no_handshake_reason(self):
        error = requests.exceptions.SSLError("EOF occurred in violation of protocol")

        message = ssl_failed_message(error)

        assert message.startswith("Couldn't verify the SSL certificate: EOF occurred in violation of protocol. ")

    def test_offers_both_turning_verify_off_and_trusting_the_certificate(self):
        message = ssl_failed_message("self-signed certificate")

        assert "turn off Verify SSL certificate" in message
        assert "REQUESTS_CA_BUNDLE" in message
