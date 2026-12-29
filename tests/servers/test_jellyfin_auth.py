"""Tests for the Jellyfin auth helpers (Quick Connect + password)."""

from __future__ import annotations

import re
from unittest.mock import MagicMock, patch

import pytest

from media_preview_generator.servers._mediabrowser_auth import AUTH_DEVICE_ID, mediabrowser_authorization_header
from media_preview_generator.servers.jellyfin_auth import (
    QuickConnectInitiation,
    authenticate_jellyfin_with_password,
    exchange_quick_connect,
    initiate_quick_connect,
    poll_quick_connect,
)


def _headers(device_id: str) -> dict[str, str]:
    """What every Quick Connect request sends to name this app and the sign-in's device."""
    return {
        "Authorization": mediabrowser_authorization_header(device_id=device_id),
        "Accept": "application/json",
    }


class TestPasswordAuth:
    def test_success(self):
        with patch("media_preview_generator.servers._mediabrowser_auth.requests.post") as post:
            response = MagicMock(status_code=200)
            response.json.return_value = {
                "AccessToken": "tok-jf",
                "ServerId": "srv-jf",
                "User": {"Id": "user-jf", "ServerName": "Family Jellyfin"},
            }
            post.return_value = response

            result = authenticate_jellyfin_with_password(
                base_url="http://jellyfin:8096",
                username="admin",
                password="hunter2",
            )

        assert result.ok is True
        assert result.access_token == "tok-jf"
        assert result.user_id == "user-jf"
        assert result.server_name == "Family Jellyfin"
        assert post.call_args.kwargs["json"] == {"Username": "admin", "Pw": "hunter2"}

    def test_uses_authenticatebyname_endpoint(self):
        with patch("media_preview_generator.servers._mediabrowser_auth.requests.post") as post:
            response = MagicMock(status_code=200)
            response.json.return_value = {"AccessToken": "tok", "User": {"Id": "1"}}
            post.return_value = response

            authenticate_jellyfin_with_password(
                base_url="http://jellyfin:8096",
                username="admin",
                password="pw",
            )

            assert post.call_args.args[0] == "http://jellyfin:8096/Users/AuthenticateByName"

    def test_unauthorized_returns_specific_message(self):
        with patch("media_preview_generator.servers._mediabrowser_auth.requests.post") as post:
            post.return_value = MagicMock(status_code=401, text="bad")

            result = authenticate_jellyfin_with_password(
                base_url="http://jellyfin:8096",
                username="admin",
                password="wrong",
            )

        # Production format: "Jellyfin rejected the username/password (401)".
        assert not result.ok
        assert post.call_count == 1, "401 path must have made the HTTP call"
        assert re.search(r"\b401\b", result.message), f"expected '401' as a standalone token in {result.message!r}"
        assert "rejected" in result.message.lower(), (
            f"401 message must explain the credentials were rejected: {result.message!r}"
        )

    def test_missing_url_short_circuits(self):
        """An empty URL is refused without any request."""
        with patch("media_preview_generator.servers._mediabrowser_auth.requests.post") as post:
            result = authenticate_jellyfin_with_password(base_url="", username="x", password="y")

        assert not result.ok
        assert result.message, "missing-URL short-circuit must surface a non-empty error message"
        post.assert_not_called()

    def test_missing_username_short_circuits(self):
        with patch("media_preview_generator.servers._mediabrowser_auth.requests.post") as post:
            result = authenticate_jellyfin_with_password(base_url="http://jellyfin:8096", username="", password="y")

        assert not result.ok
        assert result.message, "missing-username short-circuit must surface a non-empty error message"
        post.assert_not_called()


class TestInitiateQuickConnect:
    def test_success_returns_code_and_secret(self):
        with patch("media_preview_generator.servers.jellyfin_auth.requests.post") as post:
            response = MagicMock(status_code=200)
            response.json.return_value = {"Code": "ABC123", "Secret": "abc-secret"}
            post.return_value = response

            initiation, message = initiate_quick_connect(base_url="http://jellyfin:8096/")

        sent = post.call_args.kwargs["headers"]["Authorization"]
        device_id = re.search(r'DeviceId="([^"]*)"', sent).group(1)
        assert device_id != AUTH_DEVICE_ID
        post.assert_called_once_with(
            "http://jellyfin:8096/QuickConnect/Initiate",
            headers=_headers(device_id),
            timeout=30,
            verify=True,
        )
        assert isinstance(initiation, QuickConnectInitiation)
        assert initiation.code == "ABC123"
        assert initiation.secret == "abc-secret"
        assert message

    def test_each_handshake_signs_in_under_a_new_device_id(self):
        """Jellyfin drops the tokens it holds for a user and DeviceId when that pair signs in again."""
        with patch("media_preview_generator.servers.jellyfin_auth.requests.post") as post:
            post.return_value = MagicMock(status_code=200, json=MagicMock(return_value={"Code": "A", "Secret": "s"}))

            initiate_quick_connect(base_url="http://jellyfin:8096")
            initiate_quick_connect(base_url="http://jellyfin:8096")

        first, second = (c.kwargs["headers"]["Authorization"] for c in post.call_args_list)
        assert first != second

    def test_refused_certificate_says_how_to_fix_it_when_verify_is_on(self):
        from tests.conftest import tls_error

        with patch("media_preview_generator.servers.jellyfin_auth.requests.post") as post:
            post.side_effect = tls_error("certificate verify failed", verify_message="self-signed certificate")

            initiation, message = initiate_quick_connect(base_url="https://jellyfin:8920", verify_ssl=True)

        assert initiation is None
        assert message.startswith("Couldn't verify the SSL certificate: self-signed certificate. ")
        assert "turn off Verify SSL certificate" in message
        assert post.call_args.kwargs["verify"] is True

    def test_401_explains_quick_connect_disabled(self):
        with patch("media_preview_generator.servers.jellyfin_auth.requests.post") as post:
            post.return_value = MagicMock(status_code=401, text="forbidden")

            initiation, message = initiate_quick_connect(base_url="http://jellyfin:8096")

        assert initiation is None
        assert "Quick Connect" in message

    def test_missing_url(self):
        initiation, message = initiate_quick_connect(base_url="")
        assert initiation is None
        assert "url" in message.lower()

    def test_response_missing_fields(self):
        with patch("media_preview_generator.servers.jellyfin_auth.requests.post") as post:
            response = MagicMock(status_code=200)
            response.json.return_value = {"Code": "ABC"}  # no Secret
            post.return_value = response

            initiation, message = initiate_quick_connect(base_url="http://jellyfin:8096")

        assert initiation is None
        assert message == "Quick Connect response missing Code or Secret"


class TestPollQuickConnect:
    def test_pending_returns_false(self):
        with patch("media_preview_generator.servers.jellyfin_auth.requests.get") as get:
            response = MagicMock(status_code=200)
            response.json.return_value = {"Authenticated": False}
            get.return_value = response

            authenticated, message = poll_quick_connect(
                base_url="http://jellyfin:8096",
                secret="abc",
            )

        assert authenticated is False
        assert message

    def test_approved_returns_true(self):
        with patch("media_preview_generator.servers.jellyfin_auth.requests.get") as get:
            response = MagicMock(status_code=200)
            response.json.return_value = {"Authenticated": True}
            get.return_value = response

            authenticated, _ = poll_quick_connect(
                base_url="http://jellyfin:8096",
                secret="abc",
            )

        get.assert_called_once_with(
            "http://jellyfin:8096/QuickConnect/Connect",
            params={"secret": "abc"},
            headers=_headers(AUTH_DEVICE_ID),
            timeout=30,
            verify=True,
        )
        assert authenticated is True

    def test_404_handled(self):
        with patch("media_preview_generator.servers.jellyfin_auth.requests.get") as get:
            get.return_value = MagicMock(status_code=404)

            authenticated, message = poll_quick_connect(
                base_url="http://jellyfin:8096",
                secret="abc",
            )

        assert authenticated is False
        assert "expired" in message.lower() or "not found" in message.lower()


class TestExchangeQuickConnect:
    def test_success(self):
        with patch("media_preview_generator.servers.jellyfin_auth.requests.post") as post:
            response = MagicMock(status_code=200)
            response.json.return_value = {
                "AccessToken": "qc-token",
                "ServerId": "srv",
                "User": {"Id": "u1"},
            }
            post.return_value = response

            result = exchange_quick_connect(
                base_url="http://jellyfin:8096",
                secret="abc",
            )

        post.assert_called_once_with(
            "http://jellyfin:8096/Users/AuthenticateWithQuickConnect",
            json={"Secret": "abc"},
            headers=_headers(AUTH_DEVICE_ID),
            timeout=30,
            verify=True,
        )
        assert result.ok is True
        assert result.access_token == "qc-token"

    def test_401_explains_not_yet_approved(self):
        with patch("media_preview_generator.servers.jellyfin_auth.requests.post") as post:
            post.return_value = MagicMock(status_code=401, text="not approved")

            result = exchange_quick_connect(
                base_url="http://jellyfin:8096",
                secret="abc",
            )

        assert not result.ok
        assert "approved" in result.message.lower()

    def test_missing_secret(self):
        """An empty secret is refused without any request."""
        with patch("media_preview_generator.servers.jellyfin_auth.requests.post") as post:
            result = exchange_quick_connect(base_url="http://jellyfin:8096", secret="")

        assert not result.ok
        post.assert_not_called()
        assert "secret" in result.message.lower(), f"missing-secret error must mention 'secret', got {result.message!r}"


@pytest.mark.parametrize(
    "call",
    [
        lambda: authenticate_jellyfin_with_password(base_url="http://jf", username="u", password="p").message,
        lambda: initiate_quick_connect(base_url="http://jf")[1],
        lambda: poll_quick_connect(base_url="http://jf", secret="s")[1],
        lambda: exchange_quick_connect(base_url="http://jf", secret="s").message,
    ],
    ids=["password", "initiate", "poll", "exchange"],
)
def test_an_address_requests_rejects_with_a_value_error_is_reported_not_raised(call):
    error = ValueError("label empty or too long")
    with (
        patch("media_preview_generator.servers._mediabrowser_auth.requests.post", side_effect=error),
        patch("media_preview_generator.servers.jellyfin_auth.requests.get", side_effect=error),
    ):
        assert "label empty or too long" in call()


@pytest.mark.parametrize(("reported", "name"), [("Family Jellyfin", "Family Jellyfin"), ("191548e7bef2", None)])
@pytest.mark.parametrize(
    ("module", "sign_in"),
    [
        (
            "_mediabrowser_auth",
            lambda: authenticate_jellyfin_with_password(base_url="http://jf", username="a", password="p"),
        ),
        ("jellyfin_auth", lambda: exchange_quick_connect(base_url="http://jf", secret="s")),
    ],
    ids=["password", "quick-connect"],
)
def test_signing_in_never_names_the_server_after_its_container(module, sign_in, reported, name):
    with patch(f"media_preview_generator.servers.{module}.requests.post") as post:
        post.return_value = MagicMock(status_code=200)
        post.return_value.json.return_value = {"AccessToken": "t", "User": {"Id": "1", "ServerName": reported}}

        result = sign_in()

    assert (result.ok, result.server_name) == (True, name)


def test_exchange_with_a_user_that_is_not_an_object_still_signs_in():
    with patch("media_preview_generator.servers.jellyfin_auth.requests.post") as post:
        response = MagicMock(status_code=200)
        response.json.return_value = {"AccessToken": "t", "User": ["x"]}
        post.return_value = response
        result = exchange_quick_connect(base_url="http://jf", secret="s")

    assert (result.ok, result.user_id) == (True, None)
