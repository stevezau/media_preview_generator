"""Tests for the Emby username+password authentication helper."""

from __future__ import annotations

import re
from unittest.mock import MagicMock, patch

import pytest
import requests

from media_preview_generator.servers._mediabrowser_auth import mediabrowser_authorization_header
from media_preview_generator.servers.emby_auth import (
    EmbyAuthResult,
    authenticate_emby_with_password,
)
from media_preview_generator.servers.jellyfin_auth import authenticate_jellyfin_with_password
from tests.conftest import tls_error


class TestAuthorizationHeader:
    def test_includes_required_fields(self):
        header = mediabrowser_authorization_header(device_id="abc123")
        # Emby/Jellyfin reject auth without all four fields.
        assert "Client=" in header
        assert "Device=" in header
        assert 'DeviceId="abc123"' in header
        assert "Version=" in header
        assert header.startswith("MediaBrowser ")

    def test_no_token_component_on_handshake_form(self):
        # The unauthenticated handshake form must NOT carry a token.
        header = mediabrowser_authorization_header(device_id="abc123")
        assert "Token=" not in header

    def test_token_component_prepended_when_supplied(self):
        # Authenticated form Jellyfin 10.11+/12.0 requires (#282).
        header = mediabrowser_authorization_header(device_id="abc123", token="tok-xyz")
        assert header.startswith('MediaBrowser Token="tok-xyz"')
        assert 'DeviceId="abc123"' in header
        assert "Version=" in header


class TestAuthenticateEmbyWithPassword:
    def test_success_returns_token_and_user_id(self):
        with patch("media_preview_generator.servers._mediabrowser_auth.requests.post") as post:
            response = MagicMock(status_code=200)
            response.json.return_value = {
                "AccessToken": "tok-abc",
                "ServerId": "srv-xyz",
                "User": {"Id": "user-1", "ServerName": "Office Emby"},
            }
            post.return_value = response

            result = authenticate_emby_with_password(
                base_url="http://emby:8096",
                username="admin",
                password="hunter2",
            )

        assert isinstance(result, EmbyAuthResult)
        assert result.ok is True
        assert result.access_token == "tok-abc"
        assert result.user_id == "user-1"
        assert result.server_id == "srv-xyz"
        assert result.server_name == "Office Emby"

    def test_calls_correct_endpoint_with_correct_body(self):
        with patch("media_preview_generator.servers._mediabrowser_auth.requests.post") as post:
            response = MagicMock(status_code=200)
            response.json.return_value = {"AccessToken": "tok", "User": {"Id": "1"}}
            post.return_value = response

            authenticate_emby_with_password(
                base_url="http://emby:8096",
                username="admin",
                password="pw",
            )

            args, kwargs = post.call_args
            assert args[0] == "http://emby:8096/Users/AuthenticateByName"
            assert kwargs["json"] == {"Username": "admin", "Pw": "pw"}
            # Authorization header contains the strict scheme.
            assert kwargs["headers"]["Authorization"].startswith("MediaBrowser ")

    @pytest.mark.parametrize(
        "sign_in",
        [authenticate_emby_with_password, authenticate_jellyfin_with_password],
        ids=["emby", "jellyfin"],
    )
    def test_each_sign_in_sends_its_own_device_id(self, sign_in):
        """Jellyfin drops the tokens it holds for the same user and DeviceId at every sign-in, so with one shared id a
        second install, or a second entry for the same server, would sign the first one out."""
        with patch("media_preview_generator.servers._mediabrowser_auth.requests.post") as post:
            post.return_value = MagicMock(status_code=200)
            post.return_value.json.return_value = {"AccessToken": "tok", "User": {"Id": "1"}}
            for _ in range(2):
                sign_in(base_url="http://server:8096", username="admin", password="pw")

        headers = [call.kwargs["headers"]["Authorization"] for call in post.call_args_list]
        device_ids = [re.search(r'DeviceId="([^"]+)"', header).group(1) for header in headers]
        assert len(device_ids) == 2
        assert device_ids[0] != device_ids[1]

    def test_strips_trailing_slash_from_base_url(self):
        with patch("media_preview_generator.servers._mediabrowser_auth.requests.post") as post:
            response = MagicMock(status_code=200)
            response.json.return_value = {"AccessToken": "tok", "User": {"Id": "1"}}
            post.return_value = response

            authenticate_emby_with_password(
                base_url="http://emby:8096/",
                username="admin",
                password="pw",
            )

            url = post.call_args.args[0]
            assert url == "http://emby:8096/Users/AuthenticateByName"

    def test_401_returns_specific_message(self):
        with patch("media_preview_generator.servers._mediabrowser_auth.requests.post") as post:
            response = MagicMock(status_code=401, text="Bad credentials")
            post.return_value = response

            result = authenticate_emby_with_password(
                base_url="http://emby:8096",
                username="admin",
                password="wrong",
            )

        # Production format: "Emby rejected the username/password (401)".
        # Anchor on word-boundary so a regression returning "4015" or
        # "HTTP 4010" (status drift) still trips this assertion.
        assert result.ok is False
        assert post.call_count == 1, "401 path must have made the HTTP call (not short-circuited)"
        assert re.search(r"\b401\b", result.message), f"expected '401' as a standalone token in {result.message!r}"
        assert "rejected" in result.message.lower(), (
            f"401 message must explain it was a credential rejection, not a generic 401: {result.message!r}"
        )

    def test_403_returns_specific_message(self):
        with patch("media_preview_generator.servers._mediabrowser_auth.requests.post") as post:
            response = MagicMock(status_code=403, text="Forbidden")
            post.return_value = response

            result = authenticate_emby_with_password(
                base_url="http://emby:8096",
                username="admin",
                password="pw",
            )

        # Production format: "Access denied by Emby server (403)".
        assert result.ok is False
        assert post.call_count == 1, "403 path must have made the HTTP call"
        assert re.search(r"\b403\b", result.message), f"expected '403' as a standalone token in {result.message!r}"
        assert "denied" in result.message.lower(), f"403 message must explain access was denied: {result.message!r}"

    def test_other_4xx_5xx_returns_status_in_message(self):
        with patch("media_preview_generator.servers._mediabrowser_auth.requests.post") as post:
            response = MagicMock(status_code=500, text="server fire")
            post.return_value = response

            result = authenticate_emby_with_password(
                base_url="http://emby:8096",
                username="admin",
                password="pw",
            )

        # Production format: "Emby returned HTTP 500: <body>".
        assert not result.ok
        assert post.call_count == 1, "500 path must have made the HTTP call"
        assert re.search(r"\b500\b", result.message), f"expected '500' as a standalone token in {result.message!r}"
        # The body should be surfaced (truncated) so users can see what
        # the server actually said.
        assert "server fire" in result.message, f"server response body must be surfaced in error: {result.message!r}"

    def test_missing_access_token_treated_as_failure(self):
        with patch("media_preview_generator.servers._mediabrowser_auth.requests.post") as post:
            response = MagicMock(status_code=200)
            response.json.return_value = {"User": {"Id": "1"}}  # no AccessToken
            post.return_value = response

            result = authenticate_emby_with_password(
                base_url="http://emby:8096",
                username="admin",
                password="pw",
            )

        assert result.ok is False
        assert "AccessToken" in result.message

    def test_invalid_json_treated_as_failure(self):
        with patch("media_preview_generator.servers._mediabrowser_auth.requests.post") as post:
            response = MagicMock(status_code=200)
            response.json.side_effect = ValueError("not json")
            post.return_value = response

            result = authenticate_emby_with_password(
                base_url="http://emby:8096",
                username="admin",
                password="pw",
            )

        assert result.ok is False
        assert result.message == "Emby auth response was not valid JSON"

    def test_an_unreachable_server_says_it_couldnt_connect(self):
        with patch("media_preview_generator.servers._mediabrowser_auth.requests.post") as post:
            post.side_effect = requests.exceptions.ConnectionError("Connection refused")

            result = authenticate_emby_with_password(base_url="http://emby:8096", username="admin", password="pw")

        assert result.ok is False
        assert result.message.startswith("Couldn't connect to Emby at http://emby:8096: Connection refused. ")

    @pytest.mark.parametrize("body", [["a", "list"], "text", None], ids=["list", "string", "null"])
    def test_json_that_is_not_an_object_is_reported(self, body):
        with patch("media_preview_generator.servers._mediabrowser_auth.requests.post") as post:
            post.return_value = MagicMock(status_code=200)
            post.return_value.json.return_value = body

            result = authenticate_emby_with_password(base_url="http://emby:8096", username="admin", password="pw")

        assert result.ok is False
        assert result.message == "Emby auth response was not valid JSON"

    def test_sign_in_works_without_a_user_object(self):
        with patch("media_preview_generator.servers._mediabrowser_auth.requests.post") as post:
            post.return_value = MagicMock(status_code=200)
            post.return_value.json.return_value = {"AccessToken": "tok", "User": "admin"}

            result = authenticate_emby_with_password(base_url="http://emby:8096", username="admin", password="pw")

        assert result.ok is True
        assert result.access_token == "tok"
        assert result.user_id is None

    def test_timeout_returns_specific_message(self):
        with patch("media_preview_generator.servers._mediabrowser_auth.requests.post") as post:
            post.side_effect = requests.exceptions.Timeout()

            result = authenticate_emby_with_password(
                base_url="http://emby:8096",
                username="admin",
                password="pw",
            )

        assert not result.ok
        assert "timed out" in result.message.lower()

    def test_ssl_error_returns_specific_message(self):
        with patch("media_preview_generator.servers._mediabrowser_auth.requests.post") as post:
            post.side_effect = tls_error("certificate verify failed", verify_message="self-signed certificate")

            result = authenticate_emby_with_password(
                base_url="http://emby:8096",
                username="admin",
                password="pw",
            )

        assert not result.ok
        assert "ssl" in result.message.lower()

    def test_missing_url(self):
        result = authenticate_emby_with_password(
            base_url="",
            username="admin",
            password="pw",
        )
        assert not result.ok
        assert "url" in result.message.lower()

    def test_missing_username(self):
        result = authenticate_emby_with_password(
            base_url="http://emby:8096",
            username="",
            password="pw",
        )
        assert not result.ok
        assert "username" in result.message.lower()


@pytest.mark.parametrize(
    ("answer", "failure"),
    [
        (None, requests.ConnectionError("refused")),
        (None, requests.Timeout()),
        (None, requests.TooManyRedirects("http://bob:hunter2@emby:8096/Users")),
        (MagicMock(status_code=500, text="error at http://bob:hunter2@emby:8096/Users"), None),
    ],
    ids=["unreachable", "timeout", "other-request-error", "http-error"],
)
def test_a_failed_sign_in_masks_a_password_in_the_server_url(answer, failure):
    with patch(
        "media_preview_generator.servers._mediabrowser_auth.requests.post", return_value=answer, side_effect=failure
    ):
        result = authenticate_emby_with_password(
            base_url="http://bob:hunter2@emby:8096", username="admin", password="pw"
        )

    assert result.ok is False
    assert "bob:" in result.message
    assert "hunter2" not in result.message
