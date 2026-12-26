"""Plex direct-webhook registration API.

Hosts the three ``/settings/plex_webhook/*`` endpoints used by the
Plex Direct Webhook panel to register, unregister and check the inbound
webhook URL on plex.tv.

The actual *receiving* end of the webhook (POST handlers that consume
the events Plex fires) lives in :mod:`media_preview_generator.web.webhooks`
and :mod:`media_preview_generator.web.webhook_router` — this module only
manages the registration metadata that tells Plex where to send them.
"""

from collections.abc import Iterable
from typing import Any

from flask import jsonify, request
from loguru import logger

from .. import plex_webhook_registration
from ..auth import api_token_required
from ..plex_webhook_registration import (
    loopback_in_docker_warning,
    other_webhook_urls,
    plex_webhook_auth_token,
    rebuild_path_preserving_host,
    server_token,
    stored_webhook_url,
    webhook_url,
)
from ..webhooks import stored_webhook_secret
from . import api
from ._helpers import read_json_object, update_server_entry
from ._shared_requests import find_server_entry


def _address_to_register(typed: str, stored: str, server_id: str | None) -> str:
    """The address Register uses: the host typed or saved, and this server's own path.

    A saved every-server address keeps its path. Moving it would stop Plex events from reaching the Emby and Jellyfin
    servers, and adding the server's own address beside it would make Plex send every event twice.
    """

    address = rebuild_path_preserving_host(typed or stored, server_id)
    if stored and plex_webhook_registration.is_incoming(stored, stored):
        return rebuild_path_preserving_host(address, None)
    return address


def _resolve_plex_server_for_webhook(server_id: str | None) -> tuple[dict | None, str | None, int | None]:
    """Look up the Plex server entry the webhook endpoint should operate on.

    Returns (server_entry, error_message, status_code). On success the second
    and third members are None. When ``server_id`` is provided we require an
    exact match in ``media_servers``; when it's omitted we fall back to the
    first Plex entry (handles the setup-wizard / single-server case).
    """
    from ..settings_manager import get_settings_manager

    if server_id:
        return find_server_entry(server_id, "plex")
    media_servers = get_settings_manager().get("media_servers") or []
    plex_entry = next(
        (s for s in media_servers if isinstance(s, dict) and (s.get("type") or "").lower() == "plex"),
        None,
    )
    return plex_entry, None, None


def listed_in_plex(token: str, *urls: str, keep: Iterable[str]) -> bool:
    """Whether plex.tv lists a webhook at one of these URLs, or an older one of this server's (``app_webhooks``).

    An every-server (``/api/webhooks/incoming``) entry counts only at the URL the server stores (the last of
    ``urls``): people add others by hand.

    Raises:
        PlexWebhookError: plex.tv couldn't be asked, so nothing is known either way.
    """

    saved = plex_webhook_registration.base_url(urls[-1])
    registered = [
        url
        for url in plex_webhook_registration.list_webhooks(token)
        if plex_webhook_registration.base_url(url) == saved or not plex_webhook_registration.is_incoming(url, *urls)
    ]
    wanted = {plex_webhook_registration.base_url(url) for url in urls if url}
    return any(plex_webhook_registration.base_url(url) in wanted for url in registered) or bool(
        plex_webhook_registration.app_webhooks(registered, urls, keep=keep)
    )


def _persist_server_webhook_url(server_entry: dict | None, public_url: str) -> None:
    """Write the public URL back onto the server entry's ``output``."""
    if not server_entry:
        return

    def set_url(entry: dict) -> None:
        entry["output"] = {**(entry.get("output") or {}), "webhook_public_url": public_url}

    update_server_entry(str(server_entry.get("id") or ""), set_url)


@api.route("/settings/plex_webhook/status")
@api_token_required
def plex_webhook_status() -> Any:
    """Return the live registration state of the Plex direct webhook.

    Probes plex.tv on every call so the UI reflects reality (e.g. the
    user revoked the webhook in Plex Web Settings).  Returns Plex Pass
    detection so the UI can disable the toggle when unsupported.

    Accepts ``?server_id=<id>`` to scope the check to one specific Plex
    server (each Plex server has its own token + URL). Without server_id,
    falls back to the first configured Plex server.
    """

    server_id = (request.args.get("server_id") or "").strip() or None
    server_entry, err, status = _resolve_plex_server_for_webhook(server_id)
    if err:
        return jsonify({"error": err, "error_reason": "server_not_found"}), status

    token = server_token(server_entry)
    # The input field pre-fills with the address Register would use. The badge probe also accepts the stored URL
    # and legacy entries, so the UI doesn't claim "Not registered" while one of those still fires. An every-server
    # (/incoming) entry counts only at the stored URL (``listed_in_plex``).
    stored_url = stored_webhook_url(server_entry)
    own_id = server_entry.get("id") if server_entry else None
    public_url = _address_to_register("", stored_url, own_id)

    has_pass: bool | None
    registered = False
    error: str | None = None
    error_reason: str | None = None

    if not token:
        has_pass = None
        error = "This server has no Plex token."
        error_reason = "missing_token"
    else:
        try:
            own_url = rebuild_path_preserving_host(stored_url, own_id)
            registered = listed_in_plex(token, own_url, stored_url, keep=other_webhook_urls(server_entry))
            has_pass = True
        except plex_webhook_registration.PlexWebhookError as exc:
            has_pass = False if exc.reason == "plex_pass_required" else None
            error = str(exc)
            error_reason = exc.reason

    return jsonify(
        {
            "server_id": server_entry.get("id") if server_entry else None,
            "server_name": server_entry.get("name") if server_entry else None,
            "registered_in_plex": registered,
            "public_url": public_url,
            "default_url": webhook_url(server_entry.get("id") if server_entry else None),
            "has_plex_pass": has_pass,
            "error": error,
            "error_reason": error_reason,
            "warning": loopback_in_docker_warning(public_url),
        }
    )


@api.route("/settings/plex_webhook/register", methods=["POST"])
@api_token_required
def plex_webhook_register():
    """Register the Plex direct webhook with the user's plex.tv account.

    The auth secret is embedded in the URL Plex stores (as a ``?token=``
    query parameter) because Plex's webhook UI doesn't allow custom
    headers or credentials — that's the only way for Plex Media Server
    to authenticate against the receiving endpoint.
    """

    data = read_json_object(may_be_empty=True)
    server_id = (data.get("server_id") or request.args.get("server_id") or "").strip() or None
    server_entry, err, status = _resolve_plex_server_for_webhook(server_id)
    if err:
        return jsonify({"success": False, "error": err, "reason": "server_not_found"}), status

    token = server_token(server_entry)
    if not token:
        return (
            jsonify(
                {
                    "success": False,
                    "error": "This server has no Plex token. Sign in to Plex again in Edit server, Connection tab.",
                    "reason": "missing_token",
                }
            ),
            400,
        )

    registered_server_id = server_entry.get("id") if server_entry else None
    # The user's input can override the *host* (reverse proxy DNS, different LAN address, etc.); the *path* is ours.
    public_url = _address_to_register(
        (data.get("public_url") or "").strip(), stored_webhook_url(server_entry), registered_server_id
    )

    try:
        plex_webhook_registration.register(
            token,
            public_url,
            auth_token=plex_webhook_auth_token(),
            previous=stored_webhook_url(server_entry),
            keep=other_webhook_urls(server_entry),
        )
    except plex_webhook_registration.PlexWebhookError as exc:
        status_code = 400 if exc.reason in ("missing_url", "missing_token") else 502
        if exc.reason == "plex_pass_required":
            status_code = 403
        return (
            jsonify({"success": False, "error": str(exc), "reason": exc.reason}),
            status_code,
        )

    _persist_server_webhook_url(server_entry, public_url)

    return jsonify(
        {
            "success": True,
            "server_id": server_entry.get("id") if server_entry else None,
            "registered_in_plex": True,
            "public_url": public_url,
        }
    )


@api.route("/settings/plex_webhook/unregister", methods=["POST"])
@api_token_required
def plex_webhook_unregister():
    """Remove the Plex direct webhook from the user's plex.tv account."""

    data = read_json_object(may_be_empty=True)
    server_id = (data.get("server_id") or request.args.get("server_id") or "").strip() or None
    server_entry, err, status = _resolve_plex_server_for_webhook(server_id)
    if err:
        return jsonify({"success": False, "error": err, "reason": "server_not_found"}), status

    token = server_token(server_entry)
    public_url = stored_webhook_url(server_entry) or webhook_url(server_entry.get("id") if server_entry else None)

    if token:
        try:
            secret = stored_webhook_secret()
            plex_webhook_registration.unregister(
                token, public_url, keep=other_webhook_urls(server_entry), auth_token=secret
            )
        except plex_webhook_registration.PlexWebhookError as exc:
            logger.warning(
                "Could not remove the Plex webhook registration on plex.tv ({}). "
                "Plex may keep sending webhooks to this app until you remove the entry manually at "
                "https://app.plex.tv/desktop#!/account → Webhooks. "
                "Check your Plex token is still valid for this server.",
                exc,
            )
            return (
                jsonify({"success": False, "error": str(exc), "reason": exc.reason}),
                502,
            )

    return jsonify(
        {
            "success": True,
            "server_id": server_entry.get("id") if server_entry else None,
            "registered_in_plex": False,
        }
    )
