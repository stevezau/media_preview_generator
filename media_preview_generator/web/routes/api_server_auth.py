"""Vendor auth-flow API endpoints used by the Add Server wizard.

The wizard cannot construct an :class:`EmbyServer` / :class:`JellyfinServer`
without a token, but the user only has a username + password (or wants
to use Jellyfin Quick Connect). These endpoints bridge that gap by
calling the auth helpers in :mod:`servers.emby_auth` /
:mod:`servers.jellyfin_auth` and returning the resulting access token
ready to drop into ``POST /api/servers``'s ``auth`` field.

No persistence happens here — every endpoint is stateless. The wizard
takes the returned token, builds a full ``ServerConfig`` payload, and
POSTs to ``/api/servers`` to save.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from flask import jsonify
from loguru import logger

from ...servers.emby_auth import authenticate_emby_with_password
from ...servers.jellyfin_auth import (
    JellyfinAuthResult,
    authenticate_jellyfin_with_password,
    exchange_quick_connect,
    initiate_quick_connect,
    poll_quick_connect,
)
from ..auth import setup_or_auth_required
from . import api
from ._helpers import api_error
from ._request import json_object


def _required_string(payload: dict, key: str) -> tuple[str | None, str]:
    """Pull and validate a required string field. Returns ``(value, error)``."""
    value = str(payload.get(key) or "").strip()
    if not value:
        return None, f"{key} is required"
    return value, ""


def _sign_in_step(vendor: str, fields: tuple[str, ...], run: Callable[..., Any]) -> Any:
    """Run one sign-in call against the server named in the request body.

    The helpers report what the server answers, but raise on an address they can't parse or an answer of an
    unexpected shape; both become a JSON message with the reason, which the Add server window shows.

    Args:
        vendor: ``"Emby"`` or ``"Jellyfin"``, for the log.
        fields: The required body fields after ``url``.
        run: Called with the body and the keyword arguments every helper takes; returns the route's answer.
    """
    payload = json_object()
    values: dict[str, str] = {}
    for key in ("url", *fields):
        value, err = _required_string(payload, key)
        if value is None:
            return api_error(err, 400, ok=False, message=err)
        values[key] = value
    url = values.pop("url")
    try:
        return run(payload, base_url=url, verify_ssl=bool(payload.get("verify_ssl", True)), **values)
    except Exception as exc:
        logger.warning(
            "{} sign-in failed for {} ({}: {}). Check the URL and that the server is reachable.",
            vendor,
            url,
            type(exc).__name__,
            exc,
        )
        message = f"Couldn't sign in: {exc}"
        return api_error(message, 500, ok=False, message=message)


def _auth_result_response(result: JellyfinAuthResult) -> Any:
    """The answer the wizard reads the new access token from. A refused sign-in is a 200 with ``ok`` false."""
    body = {
        "ok": result.ok,
        "access_token": result.access_token,
        "user_id": result.user_id,
        "server_id": result.server_id,
        "server_name": result.server_name,
        "message": result.message,
    }
    return jsonify(body) if result.ok else api_error(result.message, 200, **body)


def _password_auth(vendor: str, authenticate: Callable[..., JellyfinAuthResult]) -> Any:
    """Exchange the body's username and password for an access token."""
    return _sign_in_step(
        vendor,
        ("username",),
        lambda payload, **kwargs: _auth_result_response(
            authenticate(password=str(payload.get("password") or ""), **kwargs)
        ),
    )


@api.route("/servers/auth/emby/password", methods=["POST"])
@setup_or_auth_required
def emby_password_auth():
    """Exchange Emby username + password for an access token.

    Body:
        ``{"url": "...", "username": "...", "password": "...",
            "verify_ssl": bool (optional, default true)}``

    Returns:
        On success: ``{"ok": true, "access_token": "...",
            "user_id": "...", "server_id": "...", "server_name": "..."}``.
        On failure: ``{"ok": false, "message": "..."}``.

    The plaintext password is forwarded once to Emby and never persisted
    on this side. The wizard takes the returned ``access_token`` and
    drops it into the ``auth`` field of the subsequent
    ``POST /api/servers`` call.
    """
    return _password_auth("Emby", authenticate_emby_with_password)


@api.route("/servers/auth/jellyfin/password", methods=["POST"])
@setup_or_auth_required
def jellyfin_password_auth():
    """Exchange Jellyfin username + password for an access token.

    Identical wire format to the Emby endpoint above; both vendors expose
    ``/Users/AuthenticateByName``. Wizard chooses one based on the
    server type the user picked.
    """
    return _password_auth("Jellyfin", authenticate_jellyfin_with_password)


@api.route("/servers/auth/jellyfin/quick-connect/initiate", methods=["POST"])
@setup_or_auth_required
def jellyfin_quick_connect_initiate():
    """Start a Jellyfin Quick Connect handshake.

    Body: ``{"url": "...", "verify_ssl": bool (optional)}``.

    Returns ``{"ok": true, "code": "ABC123", "secret": "..."}`` on
    success — the wizard displays the ``code`` to the user and tells
    them to enter it in their Jellyfin profile menu, then begins
    polling :func:`jellyfin_quick_connect_poll` with the ``secret``.

    Quick Connect is admin-disabled by default on Jellyfin; a 401 here
    means the admin needs to enable it under Server → Quick Connect.
    The error message surfaces that hint.
    """

    def initiate(_payload: dict, **kwargs: Any) -> Any:
        initiation, message = initiate_quick_connect(**kwargs)
        if initiation is None:
            return api_error(message, 200, ok=False, message=message)
        return jsonify({"ok": True, "code": initiation.code, "secret": initiation.secret, "message": message})

    return _sign_in_step("Jellyfin", (), initiate)


@api.route("/servers/auth/jellyfin/quick-connect/poll", methods=["POST"])
@setup_or_auth_required
def jellyfin_quick_connect_poll():
    """Poll a Quick Connect session once for approval.

    Body: ``{"url": "...", "secret": "...", "verify_ssl": bool (optional)}``.

    Returns ``{"ok": true, "authenticated": bool, "message": "..."}``.
    The wizard typically calls this on a short interval (every 2-3
    seconds) until ``authenticated`` becomes ``true``, then exchanges
    via :func:`jellyfin_quick_connect_exchange`.
    """

    def poll(_payload: dict, **kwargs: Any) -> Any:
        authenticated, message = poll_quick_connect(**kwargs)
        return jsonify({"ok": True, "authenticated": authenticated, "message": message})

    return _sign_in_step("Jellyfin", ("secret",), poll)


@api.route("/servers/auth/jellyfin/quick-connect/exchange", methods=["POST"])
@setup_or_auth_required
def jellyfin_quick_connect_exchange():
    """After approval, exchange the Quick Connect secret for an access token.

    Body: ``{"url": "...", "secret": "...", "verify_ssl": bool (optional)}``.

    Returns the same shape as the password-auth endpoint — wizard uses
    it identically.
    """
    return _sign_in_step(
        "Jellyfin",
        ("secret",),
        lambda _payload, **kwargs: _auth_result_response(exchange_quick_connect(**kwargs)),
    )
