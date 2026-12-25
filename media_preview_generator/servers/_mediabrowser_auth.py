"""Shared password-auth implementation for Emby and Jellyfin.

The two vendors share the ``/Users/AuthenticateByName`` endpoint and
the strict ``MediaBrowser`` ``Authorization`` header that gates it
(Jellyfin forked the scheme from Emby and never replaced it). The
public per-vendor wrappers in :mod:`emby_auth` and :mod:`jellyfin_auth`
delegate here so the only per-vendor difference is the brand name in
log/error strings.
"""

from __future__ import annotations

import uuid
from dataclasses import dataclass

import requests
import urllib3

from ..utils import redact_secrets
from .connection_messages import ssl_failed_message, timed_out_message, unreachable_message

# These show up in the server's "Devices" UI; keep them stable so users
# can distinguish this tool's sessions from their own client devices.
_AUTH_CLIENT = "PlexGeneratePreviews"
_AUTH_DEVICE = "PlexGeneratePreviews"
_AUTH_VERSION = "1.0.0"

# The DeviceId of every request sent with a token. A token isn't tied to the DeviceId it was issued under, so this can
# be one fixed value; a sign-in must not use it (``new_sign_in_device_id``).
_AUTH_DEVICE_ID = uuid.uuid3(uuid.NAMESPACE_DNS, "PlexGeneratePreviews").hex


def new_sign_in_device_id() -> str:
    """The DeviceId to sign in with: a new one each time.

    Jellyfin deletes the tokens it holds for the same user and DeviceId whenever that pair signs in. With one shared id,
    a second install, a second entry for the same server, or a sign-in that is never saved would sign the first one out.
    The cost is one more row in the server's device list per sign-in.
    """
    return uuid.uuid4().hex


@dataclass(frozen=True)
class MediaBrowserAuthResult:
    """Outcome of a username+password authentication for either vendor.

    Same shape for Emby and Jellyfin; emby_auth / jellyfin_auth alias
    this under the per-vendor name (``EmbyAuthResult`` /
    ``JellyfinAuthResult``).

    Attributes:
        ok: True when the server returned a usable token.
        access_token: The ``AccessToken`` field, suitable for X-Emby-Token.
        user_id: The authenticated user's id; needed for per-user endpoints.
        server_id: The server's reported id (machine identifier).
        server_name: Friendly name for surfacing in the UI.
        message: Human-readable status / error string.
    """

    ok: bool
    access_token: str | None = None
    user_id: str | None = None
    server_id: str | None = None
    server_name: str | None = None
    message: str = ""


def mediabrowser_authorization_header(*, device_id: str, token: str | None = None) -> str:
    """Build the strict Emby/Jellyfin ``Authorization`` header.

    Format: ``MediaBrowser Client="...", Device="...", DeviceId="...", Version="..."``.
    Both Emby and Jellyfin require this exact form on unauthenticated
    endpoints and reject malformed variants with HTTP 400.

    When ``token`` is supplied, a leading ``Token="..."`` component is
    prepended — the modern authenticated form Jellyfin 10.11+ mandates
    and 12.0 makes the *only* accepted scheme (the legacy ``X-Emby-Token``
    header and ``api_key`` query param are disabled at 12.0). Emby and
    older Jellyfin accept this form too, so it is safe to always send.

    Args:
        device_id: ``new_sign_in_device_id()`` for a request that signs in,
            ``_AUTH_DEVICE_ID`` for any other. The server accepts a token
            whatever DeviceId comes with it.
        token: The access token / API key. Omit (or pass ``None``/empty)
            for unauthenticated handshake endpoints.
    """
    parts = []
    if token:
        parts.append(f'Token="{token}"')
    parts.extend(
        (
            f'Client="{_AUTH_CLIENT}"',
            f'Device="{_AUTH_DEVICE}"',
            f'DeviceId="{device_id}"',
            f'Version="{_AUTH_VERSION}"',
        )
    )
    return "MediaBrowser " + ", ".join(parts)


def authenticate_with_password(
    *,
    vendor: str,
    base_url: str,
    username: str,
    password: str,
    verify_ssl: bool = True,
    timeout: int = 30,
    device_id_override: str | None = None,
) -> MediaBrowserAuthResult:
    """Exchange username+password for an ``AccessToken``.

    Posts to ``/Users/AuthenticateByName``. The plaintext password is
    sent only once — we discard it on return; only the resulting token
    is persisted by the caller. Never raises on transport errors;
    failures are reported via ``ok=False`` with a human-readable
    ``message`` keyed off ``vendor`` for clarity in the UI.
    """
    if not base_url:
        return MediaBrowserAuthResult(ok=False, message=f"{vendor} URL is required")
    if not username:
        return MediaBrowserAuthResult(ok=False, message=f"{vendor} username is required")

    if not verify_ssl:
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

    device_id = device_id_override or new_sign_in_device_id()
    headers = {
        "Authorization": mediabrowser_authorization_header(device_id=device_id),
        "Content-Type": "application/json",
        "Accept": "application/json",
    }
    body = {"Username": username, "Pw": password}

    try:
        response = requests.post(
            f"{base_url.rstrip('/')}/Users/AuthenticateByName",
            json=body,
            headers=headers,
            timeout=timeout,
            verify=verify_ssl,
        )
    except requests.exceptions.SSLError as exc:
        return MediaBrowserAuthResult(ok=False, message=redact_secrets(ssl_failed_message(exc)))
    except requests.exceptions.Timeout:
        return MediaBrowserAuthResult(ok=False, message=redact_secrets(timed_out_message(vendor, base_url, timeout)))
    except requests.exceptions.ConnectionError as exc:
        return MediaBrowserAuthResult(
            ok=False,
            message=redact_secrets(unreachable_message(vendor, base_url, exc)),
        )
    except (ValueError, requests.RequestException) as exc:
        # ValueError: an address that can't be parsed gets past requests' own checks as one.
        return MediaBrowserAuthResult(ok=False, message=redact_secrets(f"Request failed: {exc}"))

    if response.status_code == 401:
        return MediaBrowserAuthResult(ok=False, message=f"{vendor} rejected the username/password (401)")
    if response.status_code == 403:
        return MediaBrowserAuthResult(ok=False, message=f"Access denied by {vendor} server (403)")
    if response.status_code >= 400:
        return MediaBrowserAuthResult(
            ok=False,
            message=f"{vendor} returned HTTP {response.status_code}: {redact_secrets(response.text)[:200]}",
        )

    try:
        data = response.json()
    except ValueError:
        data = None
    if not isinstance(data, dict):
        return MediaBrowserAuthResult(ok=False, message=f"{vendor} auth response was not valid JSON")

    access_token = str(data.get("AccessToken") or "")
    user = data.get("User")
    if not isinstance(user, dict):
        user = {}
    server_id = data.get("ServerId") or ""

    if not access_token:
        return MediaBrowserAuthResult(ok=False, message=f"{vendor} auth response missing AccessToken")

    return MediaBrowserAuthResult(
        ok=True,
        access_token=access_token,
        user_id=str(user.get("Id") or "") or None,
        server_id=str(server_id or "") or None,
        server_name=str(user.get("ServerName") or "") or None,
        message="Authenticated",
    )
