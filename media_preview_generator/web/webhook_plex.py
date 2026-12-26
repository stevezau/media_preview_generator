"""Reading Plex's own webhook: its payload, which Plex sent it, and the files it means."""

import json

from flask import jsonify
from loguru import logger

from ..servers.base import ServerConfig, ServerType
from ..utils import redact_secrets
from .settings_manager import get_settings_manager
from .webhook_arr import as_dict, format_plex_title_from_metadata
from .webhook_history import add_history_entry, url_server_id, url_server_labels


def plex_payload_field(req) -> str | None:
    """The ``payload`` part of a Plex webhook's multipart body, or None when there is none.

    Plex sends the JSON as a form field, followed for some events by a JPEG thumbnail. Whether it arrives as a form
    field or as a file part depends on the client or proxy in front of Plex, so both are read.

    Raises:
        OSError: The file part couldn't be read.
    """
    if req.form and (raw := req.form.get("payload")) is not None:
        return raw
    file_part = req.files.get("payload") if req.files else None
    return None if file_part is None else file_part.read().decode("utf-8", errors="replace")


def extract_plex_payload(req) -> tuple[dict | None, str | None]:
    """Extract the JSON payload from a Plex webhook request.

    As a convenience for tests and curl-based debugging a raw JSON body is accepted too; Plex itself never sends one.
    """
    try:
        raw = plex_payload_field(req)
    except OSError as exc:
        return None, f"could not read payload part: {exc}"

    if raw is None:
        data = req.get_json(force=True, silent=True)
        if isinstance(data, dict):
            return data, None
        return None, "missing 'payload' field"

    try:
        data = json.loads(raw)
    except (TypeError, ValueError) as exc:
        return None, f"invalid JSON in payload: {exc}"
    if not isinstance(data, dict):
        return None, "payload must be a JSON object"
    return data, None


def resolve_plex_files_from_rating_key(
    rating_key: int | str,
    *,
    server_id: str | None = None,
) -> tuple[list[tuple[str, str]], str | None]:
    """Look up a Plex item by ratingKey and return ``(ratingKey, file)`` for every file under it, and a display title.

    Plex's ``library.new`` payload names an item by ratingKey and doesn't always list its files.

    Args:
        rating_key: The Plex ``ratingKey`` from the webhook Metadata.
        server_id: The configured Plex the webhook came from. None asks the only enabled Plex; with several, nothing
            is looked up, because the same ratingKey is another item on each.

    Returns:
        ``([], None)`` when nothing can be looked up (no such server, Plex unreachable, unknown item).
    """
    from plexapi.exceptions import NotFound

    from ..servers.plex import PlexServer
    from ..servers.registry import ServerRegistry

    registry = ServerRegistry.from_settings(get_settings_manager().get("media_servers"))
    if server_id:
        config = registry.get_config(server_id)
    else:
        config = match_sending_server(registry.configs(), ServerType.PLEX, None)
    server = registry.get(config.id) if config is not None else None
    if not isinstance(server, PlexServer):
        logger.warning(
            "Plex webhook lookup: couldn't tell which Plex server item ratingKey={} is on, so it wasn't looked up. "
            "For each Plex server, open Servers, edit it, and on Webhook & Scanner click Register with Plex again, so "
            "the address Plex calls names the server.",
            rating_key,
        )
        return [], None

    try:
        files, fields = server.webhook_item_files(str(rating_key))
    except NotFound as exc:
        logger.warning(
            "Plex webhook lookup: {} doesn't know item ratingKey={} ({}). This webhook is being skipped. The item "
            "may still be analysing: another library.new event should fire when Plex finishes. If it doesn't, use "
            "'Refresh Metadata' on the item.",
            server.name,
            rating_key,
            redact_secrets(str(exc)),
        )
        return [], None
    except Exception as exc:
        logger.warning(
            "Plex webhook lookup: couldn't ask {} about item ratingKey={} ({}: {}). This webhook is being skipped. "
            "Check the server's URL and token on the Servers page and that Plex is reachable from this app.",
            server.name,
            rating_key,
            type(exc).__name__,
            redact_secrets(str(exc)),
        )
        return [], None

    return files, format_plex_title_from_metadata(fields)


def classify_plex_event(data: dict) -> tuple[str, tuple | None]:
    """Decide what to do with a parsed Plex webhook payload's top-level event.

    Returns ``(event_name, early_response)``. ``early_response`` is non-None
    when the dispatcher should reply immediately (test ping, master switch
    off, or non-library.new noise event) — the tuple is the
    ``(jsonify_body, status)`` to return verbatim. ``early_response`` is
    None when the event is a real ``library.new`` that needs full path
    resolution + dispatch.

    History entries for the early-exit cases are written here so the caller
    doesn't repeat the wiring. Events that aren't about new media (playback and
    the like) get none: every Play would push real imports out of the history.
    """
    event = str(data.get("event", "")).strip()

    if event == "test.ping":
        add_history_entry("plex", "Test", "", "test", **url_server_labels())
        return event, (jsonify({"success": True, "message": "Plex webhook endpoint reachable"}), 200)

    settings = get_settings_manager()
    if not settings.get("webhook_enabled", True):
        if event == "library.new":
            add_history_entry("plex", event, "", "disabled", **url_server_labels())
        logger.info("Webhook: Plex event '{}' ignored (master webhook switch off)", event)
        return event, (jsonify({"success": True, "message": "Webhooks disabled"}), 200)

    if event != "library.new":
        # Plex always sends every event the user has subscribed the URL to —
        # ignoring noise like media.play silently is intentional.
        logger.debug("Webhook: Plex event '{}' ignored (not library.new)", event)
        return event, (jsonify({"success": True, "message": f"Ignored event: {event}"}), 200)

    return event, None


def sent_by_another_plex(payload: dict, identity: str | None) -> bool:
    """Whether a Plex webhook names a different Plex server than the one with ``identity``.

    Plex webhooks belong to the plex.tv account: ``library.new`` is sent for every library the account can use,
    other people's shared servers included, and a ratingKey means nothing outside its own server. When the payload
    carries no ``Server.uuid`` or the server has no saved identity (added while it was offline), this is False.
    """
    uuid = str(as_dict(payload.get("Server")).get("uuid") or "").strip()
    return bool(uuid and identity and uuid != identity)


def match_sending_server(
    configs: list[ServerConfig], server_type: ServerType, identity: str | None
) -> ServerConfig | None:
    """The enabled server of ``server_type`` a webhook came from.

    Args:
        configs: The configured servers.
        server_type: The sender's vendor.
        identity: The id the payload reports for its server (Plex machineIdentifier, Emby and Jellyfin ServerId); the
            app's own server ids never appear in vendor payloads.

    Returns:
        The one server with that identity; without such a match, the only one of the vendor (its identity may never
        have been saved). None when several could be meant.
    """
    candidates = [cfg for cfg in configs if cfg.type is server_type and cfg.enabled]
    if identity:
        matches = [cfg for cfg in candidates if cfg.server_identity == identity]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            # A cloned VM: refuse rather than pick one.
            logger.warning(
                "Two or more configured {} servers share the same server identity ({!r}, {} matches). This app "
                "can't tell which one a webhook came from. Either re-install one server so it has a fresh identity, "
                "or point each server at its own URL '/api/webhooks/server/<server_id>' (found on the Servers page).",
                server_type.value.title(),
                identity,
                len(matches),
            )
            return None
    return candidates[0] if len(candidates) == 1 else None


def plex_url_sender(payload: dict) -> tuple[str | None, bool]:
    """The Plex a delivery to ``/plex`` is pinned to, and whether it is from a Plex this app doesn't have.

    ``?server_id=`` naming an enabled Plex is the user's own choice and wins. Otherwise the delivery is pinned only to
    a Plex whose saved identity is the payload's ``Server.uuid``; None leaves the job unpinned.
    """
    from ..servers.registry import saved_server_configs

    configs = saved_server_configs(get_settings_manager().get("media_servers"))
    enabled = [cfg for cfg in configs if cfg.type is ServerType.PLEX and cfg.enabled]
    pin_id = url_server_id()
    if pin_id:
        if any(cfg.id == pin_id for cfg in enabled):
            return pin_id, False
        logger.warning(
            "Plex webhook routing: ``?server_id={!r}`` doesn't match any enabled Plex server "
            "(it may be disabled, a different server type, or a typo). Falling back to payload-uuid "
            "matching. Check the URL registered with this Plex on the Servers page.",
            pin_id,
        )
    uuid = str(as_dict(payload.get("Server")).get("uuid") or "").strip()
    if uuid:
        sender = match_sending_server(enabled, ServerType.PLEX, uuid)
        if sender is not None and sender.server_identity == uuid:
            return sender.id, False
    return None, bool(enabled) and sent_by_another_plex(payload, enabled[0].server_identity)


def resolve_plex_webhook_paths_and_title(
    metadata: dict,
    rating_key,
    *,
    server_id: str | None = None,
) -> tuple[list[str], str]:
    """Recover the file paths + display title for a library.new Plex webhook.

    Tries the cheap path first: file paths embedded in the payload's
    ``Media[].Part[].file`` fields. Plex includes these inconsistently
    (present for some media types but not all), so falls back to a Plex
    API lookup by ratingKey when the embedded paths or title are missing.

    Args:
        metadata: The ``Metadata`` block of the Plex webhook payload.
        rating_key: The Plex ``ratingKey`` from the same payload.
        server_id: Optional ``media_servers[].id`` of the originating
            Plex (resolved from the payload's ``Server.uuid`` or a
            ``?server_id=`` query override). Forwarded to the ratingKey
            lookup so multi-Plex installs hit the right server.

    Returns ``(paths, display_title)``. Either may be empty if every
    resolution strategy fails — the caller is responsible for the
    "couldn't recover" warning + history entry.
    """
    raw_title = str(metadata.get("title", "")).strip() or "Plex item"
    display_title = format_plex_title_from_metadata(metadata)

    paths: list[str] = []
    media_list = metadata.get("Media")
    if isinstance(media_list, list):
        for media in media_list:
            parts = as_dict(media).get("Part")
            if isinstance(parts, list):
                for part in parts:
                    file_path = as_dict(part).get("file")
                    if isinstance(file_path, str) and file_path.strip():
                        paths.append(file_path.strip())

    if not paths or display_title is None:
        files, resolved_title = resolve_plex_files_from_rating_key(rating_key, server_id=server_id)
        if not paths:
            paths = [file_path for _rating_key, file_path in files]
        if display_title is None:
            display_title = resolved_title

    if display_title is None:
        display_title = raw_title

    return paths, display_title
