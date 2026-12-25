"""Signing in to Emby or Jellyfin follows the server's SSL verification setting at every step."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest
import requests

from media_preview_generator.servers.emby_auth import authenticate_emby_with_password
from media_preview_generator.servers.jellyfin_auth import (
    authenticate_jellyfin_with_password,
    exchange_quick_connect,
    initiate_quick_connect,
    poll_quick_connect,
)

_PASSWORD = {"username": "admin", "password": "pw"}
_SECRET = {"secret": "s"}


@pytest.mark.parametrize("verify_ssl", [True, False])
@pytest.mark.parametrize(
    ("sign_in", "arguments"),
    [
        pytest.param(authenticate_emby_with_password, _PASSWORD, id="emby-password"),
        pytest.param(authenticate_jellyfin_with_password, _PASSWORD, id="jellyfin-password"),
        pytest.param(initiate_quick_connect, {}, id="quick-connect-start"),
        pytest.param(poll_quick_connect, _SECRET, id="quick-connect-poll"),
        pytest.param(exchange_quick_connect, _SECRET, id="quick-connect-exchange"),
    ],
)
def test_the_ssl_setting_reaches_the_request(sign_in, arguments, verify_ssl):
    """The password and the token travel in these requests: dropping the setting would send them to a server whose
    certificate is wrong, or shut out a user with a self-signed one."""
    with patch.object(requests.Session, "request", return_value=MagicMock(status_code=500, text="")) as sent:
        sign_in(base_url="https://media:8920", verify_ssl=verify_ssl, **arguments)
    sent.assert_called_once()
    assert sent.call_args.kwargs["verify"] is verify_ssl
