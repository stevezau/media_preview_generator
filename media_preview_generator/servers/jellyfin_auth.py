"""Jellyfin auth helpers: Quick Connect + username/password.

Two flows are exposed because they have very different UX:

* **Quick Connect** is the friendliest path — Jellyfin issues a
  6-character code; the user opens their Jellyfin web UI and enters
  the code in their profile menu; once approved we fetch an
  ``AccessToken``. The user's password never leaves their browser.
* **Username + password** delegates to the shared
  :func:`._mediabrowser_auth.authenticate_with_password` (Jellyfin
  inherited Emby's ``/Users/AuthenticateByName`` endpoint and never
  replaced it).

Both flows surface :class:`JellyfinAuthResult` (an alias of the shared
:class:`MediaBrowserAuthResult`) so the setup wizard can branch on
``method`` without duplicate plumbing.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

import requests
import urllib3

from ..utils import redact_secrets
from ._mediabrowser_auth import (
    AUTH_DEVICE_ID,
    MediaBrowserAuthResult,
    authenticate_with_password,
    mediabrowser_authorization_header,
    new_sign_in_device_id,
)
from .base import chosen_name
from .connection_messages import ssl_failed_message, timed_out_message, unreachable_message

# Backwards-compatible alias — callers and tests use ``JellyfinAuthResult``.
JellyfinAuthResult = MediaBrowserAuthResult


@dataclass(frozen=True)
class QuickConnectInitiation:
    """The state of an in-progress Quick Connect handshake.

    The setup wizard receives this from :func:`initiate_quick_connect`,
    displays ``code`` to the user, and polls
    :func:`poll_quick_connect` with ``secret`` until it succeeds.
    """

    code: str
    secret: str


def authenticate_jellyfin_with_password(
    *,
    base_url: str,
    username: str,
    password: str,
    verify_ssl: bool = True,
    timeout: int = 30,
) -> JellyfinAuthResult:
    """Exchange username+password for a Jellyfin ``AccessToken``."""
    return authenticate_with_password(
        vendor="Jellyfin",
        base_url=base_url,
        username=username,
        password=password,
        verify_ssl=verify_ssl,
        timeout=timeout,
    )


def _quick_connect_request(
    send: Callable[..., requests.Response],
    endpoint: str,
    *,
    base_url: str,
    verify_ssl: bool,
    timeout: int,
    refusals: dict[int, str],
    device_id: str = AUTH_DEVICE_ID,
    **request_args: Any,
) -> tuple[dict[str, Any] | None, str]:
    """Send one Quick Connect request.

    Args:
        send: ``requests.get`` or ``requests.post``.
        endpoint: Path under ``base_url``.
        base_url: The Jellyfin server's URL.
        verify_ssl: Whether to check the server's certificate.
        timeout: Seconds to wait for an answer.
        refusals: What an error status means at this step, for the statuses that mean something particular.
        device_id: The DeviceId to send.
        **request_args: Passed to ``send`` (``params``, ``json``).

    Returns:
        ``(answer, "")``, or ``(None, message)`` saying why there is no usable answer.
    """
    if not verify_ssl:
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

    headers = {
        "Authorization": mediabrowser_authorization_header(device_id=device_id),
        "Accept": "application/json",
    }
    try:
        response = send(
            f"{base_url.rstrip('/')}{endpoint}",
            headers=headers,
            timeout=timeout,
            verify=verify_ssl,
            **request_args,
        )
    except requests.exceptions.SSLError as exc:
        return None, ssl_failed_message(exc)
    except requests.exceptions.Timeout:
        return None, timed_out_message("Jellyfin", base_url, timeout)
    except requests.exceptions.ConnectionError as exc:
        return None, unreachable_message("Jellyfin", base_url, exc)
    except (ValueError, requests.RequestException) as exc:
        # ValueError: an address that can't be parsed gets past requests' own checks as one.
        return None, redact_secrets(f"Couldn't contact Jellyfin: {exc}")

    status = response.status_code
    if status in refusals:
        return None, refusals[status]
    if status >= 400:
        body = redact_secrets(response.text)[:200]
        return None, f"Jellyfin returned HTTP {status}: {body}" if body else f"Jellyfin returned HTTP {status}"

    try:
        data = response.json()
    except ValueError:
        return None, "Jellyfin's Quick Connect answer was not valid JSON"
    if not isinstance(data, dict):
        return None, "Jellyfin's Quick Connect answer was not a JSON object"
    return data, ""


def initiate_quick_connect(
    *,
    base_url: str,
    verify_ssl: bool = True,
    timeout: int = 30,
) -> tuple[QuickConnectInitiation | None, str]:
    """Ask Jellyfin to start a Quick Connect handshake.

    Returns a ``(initiation, message)`` tuple — ``initiation`` is
    ``None`` on failure with ``message`` describing why. On success,
    show ``initiation.code`` to the user and poll
    :func:`poll_quick_connect` with ``initiation.secret``.

    Quick Connect is admin-disabled by default on Jellyfin; a 401
    here usually means the admin needs to enable it under Server →
    Quick Connect, which the wizard surfaces in the error message.
    """
    if not base_url:
        return None, "Jellyfin URL is required"

    data, problem = _quick_connect_request(
        requests.post,
        "/QuickConnect/Initiate",
        base_url=base_url,
        verify_ssl=verify_ssl,
        timeout=timeout,
        refusals={401: "Jellyfin rejected the request (401): Quick Connect may not be enabled by the admin"},
        # The token is issued under the DeviceId that started the handshake, so this is the request that signs in.
        device_id=new_sign_in_device_id(),
    )
    if data is None:
        return None, problem

    code = str(data.get("Code") or "")
    secret = str(data.get("Secret") or "")
    if not code or not secret:
        return None, "Quick Connect response missing Code or Secret"

    return QuickConnectInitiation(code=code, secret=secret), "Initiated"


def poll_quick_connect(
    *,
    base_url: str,
    secret: str,
    verify_ssl: bool = True,
    timeout: int = 30,
) -> tuple[bool, str]:
    """Poll Jellyfin once for a Quick Connect approval.

    Returns ``(authenticated, message)``. The wizard typically calls
    this in a loop with a small sleep until ``authenticated`` becomes
    True, then exchanges the secret via :func:`exchange_quick_connect`.
    """
    if not base_url or not secret:
        return False, "URL and secret are required"

    data, problem = _quick_connect_request(
        requests.get,
        "/QuickConnect/Connect",
        base_url=base_url,
        verify_ssl=verify_ssl,
        timeout=timeout,
        refusals={
            401: "Jellyfin rejected the poll (401)",
            404: "Quick Connect session not found: the secret may have expired",
        },
        params={"secret": secret},
    )
    if data is None:
        return False, problem

    authenticated = bool(data.get("Authenticated"))
    return authenticated, "Approved" if authenticated else "Pending"


def exchange_quick_connect(
    *,
    base_url: str,
    secret: str,
    verify_ssl: bool = True,
    timeout: int = 30,
) -> JellyfinAuthResult:
    """After approval, exchange the secret for a real ``AccessToken``.

    Wraps ``POST /Users/AuthenticateWithQuickConnect``. The secret is all the
    server needs: the token it returns was issued under the DeviceId that
    :func:`initiate_quick_connect` sent.
    """
    if not base_url or not secret:
        return JellyfinAuthResult(ok=False, message="URL and secret are required")

    data, problem = _quick_connect_request(
        requests.post,
        "/Users/AuthenticateWithQuickConnect",
        base_url=base_url,
        verify_ssl=verify_ssl,
        timeout=timeout,
        refusals={401: "Jellyfin rejected the secret (401): code may not have been approved yet"},
        json={"Secret": secret},
    )
    if data is None:
        return JellyfinAuthResult(ok=False, message=problem)

    access_token = str(data.get("AccessToken") or "")
    user = data.get("User")
    if not isinstance(user, dict):
        user = {}

    if not access_token:
        return JellyfinAuthResult(ok=False, message="Quick Connect exchange response missing AccessToken")

    return JellyfinAuthResult(
        ok=True,
        access_token=access_token,
        user_id=str(user.get("Id") or "") or None,
        server_id=str(data.get("ServerId") or "") or None,
        server_name=chosen_name(user.get("ServerName")),
        message="Authenticated via Quick Connect",
    )
