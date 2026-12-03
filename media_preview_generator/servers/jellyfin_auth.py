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

from dataclasses import dataclass

import requests
import urllib3

from ._mediabrowser_auth import (
    _AUTH_DEVICE_ID,
    MediaBrowserAuthResult,
    authenticate_with_password,
    mediabrowser_authorization_header,
)
from .connection_messages import ssl_failed_message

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
    device_id_override: str | None = None,
) -> JellyfinAuthResult:
    """Exchange username+password for a Jellyfin ``AccessToken``."""
    return authenticate_with_password(
        vendor="Jellyfin",
        base_url=base_url,
        username=username,
        password=password,
        verify_ssl=verify_ssl,
        timeout=timeout,
        device_id_override=device_id_override,
    )


def initiate_quick_connect(
    *,
    base_url: str,
    verify_ssl: bool = True,
    timeout: int = 30,
    device_id_override: str | None = None,
) -> tuple[QuickConnectInitiation | None, str]:
    """Ask Jellyfin to start a Quick Connect handshake.

    Returns a ``(initiation, message)`` tuple — ``initiation`` is
    ``None`` on failure with ``message`` describing why. On success,
    show ``initiation.code`` to the user and poll
    :func:`poll_quick_connect` with ``initiation.secret``.

    Quick Connect is admin-disabled by default on Jellyfin; a 401/403
    here usually means the admin needs to enable it under Server →
    Quick Connect, which the wizard surfaces in the error message.
    """
    if not base_url:
        return None, "Jellyfin URL is required"

    if not verify_ssl:
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

    headers = {
        "Authorization": mediabrowser_authorization_header(device_id=device_id_override or _AUTH_DEVICE_ID),
        "Accept": "application/json",
    }

    try:
        response = requests.post(
            f"{base_url.rstrip('/')}/QuickConnect/Initiate",
            headers=headers,
            timeout=timeout,
            verify=verify_ssl,
        )
    except requests.exceptions.SSLError as exc:
        return None, ssl_failed_message(exc)
    except requests.RequestException as exc:
        return None, f"Couldn't contact Jellyfin: {exc}"

    if response.status_code == 401:
        return None, "Jellyfin rejected the request (401): Quick Connect may not be enabled by the admin"
    if response.status_code >= 400:
        return None, f"Jellyfin returned HTTP {response.status_code}"

    try:
        data = response.json()
    except ValueError:
        return None, "Quick Connect response was not valid JSON"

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
    device_id_override: str | None = None,
) -> tuple[bool, str]:
    """Poll Jellyfin once for a Quick Connect approval.

    Returns ``(authenticated, message)``. The wizard typically calls
    this in a loop with a small sleep until ``authenticated`` becomes
    True, then exchanges the secret via :func:`exchange_quick_connect`.
    """
    if not base_url or not secret:
        return False, "URL and secret are required"

    if not verify_ssl:
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

    headers = {
        "Authorization": mediabrowser_authorization_header(device_id=device_id_override or _AUTH_DEVICE_ID),
        "Accept": "application/json",
    }

    try:
        response = requests.get(
            f"{base_url.rstrip('/')}/QuickConnect/Connect",
            params={"secret": secret},
            headers=headers,
            timeout=timeout,
            verify=verify_ssl,
        )
    except requests.RequestException as exc:
        return False, f"Quick Connect poll failed: {type(exc).__name__}"

    if response.status_code == 401:
        return False, "Jellyfin rejected the poll (401)"
    if response.status_code == 404:
        return False, "Quick Connect session not found: the secret may have expired"
    if response.status_code >= 400:
        return False, f"Jellyfin returned HTTP {response.status_code}"

    try:
        data = response.json()
    except ValueError:
        return False, "Quick Connect poll response was not valid JSON"

    return bool(data.get("Authenticated")), "Pending" if not data.get("Authenticated") else "Approved"


def exchange_quick_connect(
    *,
    base_url: str,
    secret: str,
    verify_ssl: bool = True,
    timeout: int = 30,
    device_id_override: str | None = None,
) -> JellyfinAuthResult:
    """After approval, exchange the secret for a real ``AccessToken``.

    Wraps ``POST /Users/AuthenticateWithQuickConnect`` with the same
    ``Authorization`` header used during initiation; the server checks
    that the same device id is exchanging the secret it issued.
    """
    if not base_url or not secret:
        return JellyfinAuthResult(ok=False, message="URL and secret are required")

    if not verify_ssl:
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

    headers = {
        "Authorization": mediabrowser_authorization_header(device_id=device_id_override or _AUTH_DEVICE_ID),
        "Content-Type": "application/json",
        "Accept": "application/json",
    }

    try:
        response = requests.post(
            f"{base_url.rstrip('/')}/Users/AuthenticateWithQuickConnect",
            json={"Secret": secret},
            headers=headers,
            timeout=timeout,
            verify=verify_ssl,
        )
    except requests.RequestException as exc:
        return JellyfinAuthResult(ok=False, message=f"Quick Connect exchange failed: {exc}")

    if response.status_code == 401:
        return JellyfinAuthResult(
            ok=False,
            message="Jellyfin rejected the secret (401): code may not have been approved yet",
        )
    if response.status_code >= 400:
        return JellyfinAuthResult(
            ok=False,
            message=f"Jellyfin returned HTTP {response.status_code}: {response.text[:200]}",
        )

    try:
        data = response.json()
    except ValueError:
        return JellyfinAuthResult(ok=False, message="Quick Connect exchange response was not valid JSON")

    access_token = str(data.get("AccessToken") or "")
    user = data.get("User") or {}

    if not access_token:
        return JellyfinAuthResult(ok=False, message="Quick Connect exchange response missing AccessToken")

    return JellyfinAuthResult(
        ok=True,
        access_token=access_token,
        user_id=str(user.get("Id") or "") or None,
        server_id=str(data.get("ServerId") or "") or None,
        server_name=str(user.get("ServerName") or "") or None,
        message="Authenticated via Quick Connect",
    )
