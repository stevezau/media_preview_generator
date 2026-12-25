"""Plex direct-webhook registration API.

Hosts the three ``/settings/plex_webhook/*`` endpoints used by the
Plex Direct Webhook panel to register, unregister and check the inbound
webhook URL on plex.tv.

Split out of ``api_settings.py`` because Plex-account-side webhook
registration is a self-contained concern (its own helper cluster, its
own ``plex_webhook_registration`` collaborator, its own per-server token
resolver) and was 380+ LOC sitting in the middle of the generic
settings file. Moving it into its own module makes the settings file
focus on app settings instead of vendor-account state.

The actual *receiving* end of the webhook (POST handlers that consume
the events Plex fires) lives in :mod:`media_preview_generator.web.webhooks`
and :mod:`media_preview_generator.web.webhook_router` — this module only
manages the registration metadata that tells Plex where to send them.
"""

import secrets
from typing import Any
from urllib.parse import urlparse, urlunparse

from flask import jsonify, request
from loguru import logger

from ..auth import api_token_required
from . import api
from ._request import json_object
from .api_settings import _loopback_in_docker_warning
from .api_vendor_webhook import find_server_entry, webhook_url


def _rebuild_path_preserving_host(url: str | None, server_id: str | None) -> str:
    """Rewrite ``url``'s path to ``/api/webhooks/server/<id>`` while keeping scheme+host.

    Existing installs persisted ``output.webhook_public_url`` pointing
    at the legacy ``/api/webhooks/incoming`` route. The user's custom
    host (e.g. a reverse-proxy domain like ``previews.example.com``) is
    the load-bearing bit — Plex Media Server has to be able to reach
    it. The path is ours to migrate. So: keep the host the user
    configured, swap the path for the per-server form.

    When ``url`` is empty or unparseable, falls back to
    :func:`webhook_url`. When ``server_id`` is empty,
    falls back to the legacy ``/incoming`` path because we have nothing
    to pin to.
    """
    if not url:
        return webhook_url(server_id)
    parsed = urlparse(url.strip())
    if not parsed.scheme or not parsed.netloc:
        return webhook_url(server_id)
    new_path = f"/api/webhooks/server/{server_id}" if server_id else "/api/webhooks/incoming"
    return urlunparse((parsed.scheme, parsed.netloc, new_path, "", "", ""))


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


def server_token(server_entry: dict | None) -> str:
    """The Plex token a server entry stores (``auth.token``).

    The global token is the first enabled Plex server's, so it stands in only when there is no server entry at all:
    a second server without its own token must not act on the first server's Plex account.
    """
    from ..settings_manager import get_settings_manager

    if server_entry is None:
        return (get_settings_manager().plex_token or "").strip()
    return str((server_entry.get("auth") or {}).get("token") or "").strip()


def stored_webhook_url(server_entry: dict | None) -> str:
    """The webhook URL saved on a server entry, or ``""``."""
    if not server_entry:
        return ""
    return str((server_entry.get("output") or {}).get("webhook_public_url") or "").strip()


def listed_in_plex(token: str, *urls: str) -> bool:
    """Whether plex.tv lists a webhook at any of these URLs, query strings aside.

    Raises:
        PlexWebhookError: plex.tv couldn't be asked, so nothing is known either way.
    """
    from .. import plex_webhook_registration as pwh

    wanted = {pwh._base_url(url) for url in urls if url}
    return any(pwh._base_url(url) in wanted for url in pwh.list_webhooks(token))


def _persist_server_webhook_url(server_entry: dict | None, public_url: str) -> None:
    """Write the public URL back onto the server entry's ``output``."""
    from ..settings_manager import get_settings_manager

    if not server_entry:
        return
    settings = get_settings_manager()
    with settings.locked():
        media_servers = list(settings.get("media_servers") or [])
        for i, s in enumerate(media_servers):
            if isinstance(s, dict) and s.get("id") == server_entry.get("id"):
                entry = dict(s)
                output = dict(entry.get("output") or {})
                output["webhook_public_url"] = public_url
                entry["output"] = output
                media_servers[i] = entry
                break
        settings.update({"media_servers": media_servers})


def _remove_replaced_webhook(token: str, server_entry: dict | None, public_url: str) -> None:
    """Remove this server's earlier webhook from plex.tv once one at another address is registered.

    A URL another Plex server stores as its own stays: servers on one account share its webhook list. A failure is
    logged only, because the new webhook is already registered.
    """
    from .. import plex_webhook_registration as pwh
    from ..settings_manager import get_settings_manager

    previous = stored_webhook_url(server_entry)
    if server_entry is None or not previous or pwh._base_url(previous) == pwh._base_url(public_url):
        return
    in_use_elsewhere = {
        pwh._base_url(stored_webhook_url(other))
        for other in get_settings_manager().get("media_servers") or []
        if isinstance(other, dict)
        and (other.get("type") or "").lower() == "plex"
        and other.get("id") != server_entry.get("id")
    }
    if pwh._base_url(previous) in in_use_elsewhere:
        return
    try:
        pwh.unregister(token, previous)
    except pwh.PlexWebhookError as exc:
        logger.warning(
            "Could not remove the old Plex webhook {} from plex.tv ({}). The new one is registered, but Plex keeps "
            "calling the old address until you delete it at https://app.plex.tv/desktop#!/account → Webhooks.",
            pwh._base_url(previous),
            exc,
        )


def _plex_webhook_auth_token() -> str:
    """The webhook secret to embed in the registered Plex webhook URL, generated and saved if there is none.

    Plex's webhook UI offers no way to set headers or HTTP Basic credentials, so the only way for Plex Media Server
    to authenticate against this app is a ``?token=`` query parameter. The URL is stored at plex.tv, so it must never
    carry the access token. Every Plex server shares the one global ``webhook_secret``.
    """
    from ..settings_manager import get_settings_manager

    settings = get_settings_manager()
    with settings.locked():
        secret = (settings.get("webhook_secret") or "").strip()
        if not secret:
            secret = secrets.token_urlsafe(32)
            settings.set("webhook_secret", secret)
            logger.info("Generated a webhook secret for the Plex webhook (Automation → Triggers → Settings).")
    return secret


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
    from .. import plex_webhook_registration as pwh

    server_id = (request.args.get("server_id") or "").strip() or None
    server_entry, err, status = _resolve_plex_server_for_webhook(server_id)
    if err:
        return jsonify({"error": err, "error_reason": "server_not_found"}), status

    token = server_token(server_entry)
    # The input field always pre-fills with the per-server recommended
    # URL (path rebuilt; host preserved from any stored override or
    # falling back to the request host). The badge probe also tries
    # the stored URL in case plex.tv still has the legacy ``/incoming``
    # registration — that prevents the UI from claiming "Not registered"
    # while a perfectly working legacy webhook is still firing.
    stored_url = stored_webhook_url(server_entry)
    recommended_id = server_entry.get("id") if server_entry else None
    public_url = _rebuild_path_preserving_host(stored_url, recommended_id)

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
            registered = listed_in_plex(token, public_url, stored_url)
            has_pass = True
        except pwh.PlexWebhookError as exc:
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
            "warning": _loopback_in_docker_warning(public_url),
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
    from .. import plex_webhook_registration as pwh

    data = json_object(may_be_empty=True)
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
    # The user's input can override the *host* (reverse proxy DNS,
    # different LAN address, etc.) — the *path* is ours and always
    # gets rebuilt to the per-server form. This self-heals legacy
    # ``/api/webhooks/incoming`` registrations without losing the
    # user's reverse-proxy host. Source preference: typed input →
    # stored override → request host.
    raw_url = (data.get("public_url") or "").strip()
    source_url = raw_url or stored_webhook_url(server_entry)
    public_url = _rebuild_path_preserving_host(source_url, registered_server_id)

    try:
        # No ``server_id=`` kwarg: the per-server path already encodes
        # it (``/api/webhooks/server/<id>``). Passing it would land a
        # redundant ``&server_id=<id>`` on the URL plex.tv stores, and
        # nothing on the receiving side reads that query param —
        # routing matches on the Plex payload's ``Server.uuid``.
        pwh.register(token, public_url, auth_token=_plex_webhook_auth_token())
    except pwh.PlexWebhookError as exc:
        status_code = 400 if exc.reason in ("missing_url", "missing_token") else 502
        if exc.reason == "plex_pass_required":
            status_code = 403
        return (
            jsonify({"success": False, "error": str(exc), "reason": exc.reason}),
            status_code,
        )

    _remove_replaced_webhook(token, server_entry, public_url)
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
    from .. import plex_webhook_registration as pwh

    data = json_object(may_be_empty=True)
    server_id = (data.get("server_id") or request.args.get("server_id") or "").strip() or None
    server_entry, err, status = _resolve_plex_server_for_webhook(server_id)
    if err:
        return jsonify({"success": False, "error": err, "reason": "server_not_found"}), status

    token = server_token(server_entry)
    public_url = stored_webhook_url(server_entry) or webhook_url(server_entry.get("id") if server_entry else None)

    if token:
        try:
            pwh.unregister(token, public_url)
        except pwh.PlexWebhookError as exc:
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
