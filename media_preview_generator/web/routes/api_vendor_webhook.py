"""Webhook info endpoints for Emby and Jellyfin servers.

This module exposes:

* ``GET /api/settings/{emby,jellyfin}_webhook/info?server_id=<id>``:
  returns the per-server webhook URL plus plugin-specific install
  instructions. The secret is never returned; the UI renders a
  ``[YOUR WEBHOOK SECRET]`` placeholder and points the user at
  Automation → Triggers → Settings, where the secret is set.

There is no "test" endpoint: a request this app sends to itself can't show
that the media server can reach it.
"""

from __future__ import annotations

from typing import cast

from flask import jsonify, request

from ..auth import api_token_required
from ..plex_webhook_registration import webhook_url
from ..webhook_history import get_server_contact
from ..webhooks import stored_webhook_secret
from . import api
from ._shared_requests import find_server_entry

_PLUGIN_INSTRUCTIONS = {
    "emby": {
        "plugin_name": "Emby Webhooks (built-in, Emby 4.6+)",
        "install_url": "https://emby.media/support/articles/Webhooks.html",
        # Emby 4.9+ Webhooks have a 'Request Headers' field; older ones
        # don't, so the steps also offer the ?token= form the receiver
        # accepts. Steps reference [YOUR WEBHOOK SECRET] as a placeholder so
        # the live secret never appears in the surfaced instructions.
        "config_steps": [
            "In Emby's settings, under your name's Preferences, open Notifications, click Add Notification and choose Webhooks (Emby 4.7 and older: open Webhooks, then Add Webhook). It's built in, so there is no plugin to install.",
            "Set 'Url' to the Webhook URL shown above.",
            "Expand 'Request Headers' and add a header: Name: 'X-Auth-Token', Value: [YOUR WEBHOOK SECRET] (set or generate it under Automation → Triggers → Settings). No 'Request Headers' option (Emby before 4.9)? Add ?token=[YOUR WEBHOOK SECRET] to the end of the Url instead.",
            "Tick 'New Media Added' under Events. Add any other events you want to forward.",
            "Save, then press 'Test'. This server's Webhook card here shows 'Working' once the test arrives.",
        ],
    },
    "jellyfin": {
        "plugin_name": "Jellyfin Webhook plugin (official)",
        "install_url": "https://github.com/jellyfin/jellyfin-plugin-webhook",
        # Every name is the plugin's own, from its config page. A Generic Destination without a template sends an empty
        # body; 'Send All Properties' is the body this app reads the file from.
        "config_steps": [
            "In Jellyfin: Dashboard → Plugins → Catalog → install 'Webhook' (restart Jellyfin if prompted).",
            "Dashboard → Plugins → Webhook → 'Add Generic Destination'.",
            "Set 'Webhook Url' to the address shown above.",
            "Click 'Add Request Header' and set Key: 'X-Auth-Token', Value: [YOUR WEBHOOK SECRET] (set or generate it under Automation → Triggers → Settings).",
            "Under 'Notification Type', tick 'Item Added'.",
            "Under 'Item Type', tick 'Movies' and 'Episodes'.",
            "Tick 'Send All Properties (ignores template)'. Without it Jellyfin sends an empty message, and this app can't tell which file is new.",
            "Save.",
        ],
    },
}


def _resolve_vendor_server(server_id: str | None, expected_type: str) -> tuple[dict | None, str | None, int | None]:
    """Resolve a configured Emby / Jellyfin server entry by id."""
    if not server_id:
        return None, "server_id query parameter is required", 400
    return find_server_entry(server_id, expected_type)


def _info_handler(vendor: str):
    server_id = request.args.get("server_id")
    server_entry, err, status = _resolve_vendor_server(server_id, vendor)
    if err:
        return jsonify({"error": err}), status
    instructions = _PLUGIN_INSTRUCTIONS.get(vendor, {})

    # The plugin authenticates via the X-Auth-Token header. The value
    # (the webhook secret) is never returned by this endpoint — surfacing
    # it would put it in JS state, HTML inspector output, and any
    # screen-share of the Edit modal. The user sets or generates it under
    # Automation → Triggers → Settings. Not the sign-in token: although
    # webhooks accept it, Settings → Authentication never displays it (#432).
    secret_set = bool(stored_webhook_secret())

    return jsonify(
        {
            "vendor": vendor,
            "server_id": server_id,
            "server_name": cast(dict, server_entry).get("name") or server_id,
            "webhook_url": webhook_url(server_id),
            "auth_header_name": "X-Auth-Token",
            "webhook_secret_set": secret_set,
            "plugin": instructions,
            # The latest accepted / rejected request on this server's URL, for the card's "Working" status.
            "contact": get_server_contact(cast(str, server_id)),
        }
    )


# ---------------------------------------------------------------------------
# Emby
# ---------------------------------------------------------------------------


@api.route("/settings/emby_webhook/info", methods=["GET"])
@api_token_required
def emby_webhook_info():
    return _info_handler("emby")


# ---------------------------------------------------------------------------
# Jellyfin
# ---------------------------------------------------------------------------


@api.route("/settings/jellyfin_webhook/info", methods=["GET"])
@api_token_required
def jellyfin_webhook_info():
    return _info_handler("jellyfin")
