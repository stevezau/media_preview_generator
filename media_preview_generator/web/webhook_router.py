"""Universal webhook router with vendor auto-detection.

Single inbound URL — ``POST /api/webhooks/incoming`` — handles every
source. The router classifies the payload by shape and (for vendor
webhooks) by the server identifier embedded in every vendor's payload,
then creates a job for the files; the job's run fans out to every owning
server.

Detection cascade:

1. **Plex multipart**: form-encoded ``payload`` field with JSON inside.
   Identified by ``Server.uuid``.
2. **Jellyfin webhook plugin**: top-level ``NotificationType``.
   Identified by ``ServerId``.
3. **Emby Webhooks plugin**: top-level ``Event`` with a ``Server`` block
   (Plex-format-compatible). Identified by ``Server.Id``.
4. **Sonarr / Radarr**: top-level ``eventType`` plus ``movieFile`` /
   ``episodeFile`` blocks. Path-bearing — no callback needed.
5. **Path-first / templated**: a normalized ``{"path": "..."}`` body.
   Used by custom integrations and templated Jellyfin webhooks.

For any vendor identified by server id, we look the corresponding
:class:`ServerConfig` up in the registry and use its
:meth:`MediaServer.parse_webhook` to extract the item id, then call
:meth:`MediaServer.resolve_item_to_remote_path` for the file path.
The reported path is canonicalised via the server's own
``path_mappings`` before being handed to the processor.

A per-server fallback URL — ``POST /api/webhooks/server/<id>`` — is
also available for setups where auto-detection is ambiguous (rare;
typically only when two installations share a machine identifier).
"""

from __future__ import annotations

import json
from dataclasses import dataclass, field
from typing import Any

from flask import Response, g, jsonify, request
from loguru import logger

from ..servers import (
    MediaServer,
    ServerConfig,
    ServerRegistry,
    ServerType,
    WebhookEvent,
)
from ..servers.ownership import apply_path_mappings
from .routes._helpers import _param_to_bool
from .settings_manager import ServerLabels, get_settings_manager
from .webhooks import (
    ArrEvent,
    _add_history_entry,
    _authenticate_webhook,
    _new_import_paths,
    _normalise_path,
    _plex_payload_field,
    _read_radarr_event,
    _read_sonarr_event,
    _remember_queued_import_files,
    _resolve_plex_files_from_rating_key,
    _sent_by_another_plex,
    _validate_webhook_delay,
    create_vendor_webhook_job,
    record_server_contact,
    webhooks_bp,
)

# The server type behind each vendor payload kind.
_VENDOR_TYPES = {"plex": ServerType.PLEX, "emby": ServerType.EMBY, "jellyfin": ServerType.JELLYFIN}


def _build_registry_from_settings() -> ServerRegistry:
    """Construct a fresh :class:`ServerRegistry` from current settings.

    Webhook-time construction is cheap (settings is already in memory and
    each ``MediaServer`` instance defers HTTP I/O until first use). Doing
    it per request keeps the router stateless and picks up settings
    changes (added / removed servers) without any cache invalidation.
    """
    settings = get_settings_manager()
    raw_servers = settings.get("media_servers") or []
    if not isinstance(raw_servers, list):
        raw_servers = []

    return ServerRegistry.from_settings(raw_servers)


def _classify_payload(req) -> tuple[str, dict[str, Any] | None, str]:
    """Classify the inbound request by payload shape.

    Returns ``(kind, parsed_payload, error_message)`` where ``kind`` is
    one of ``"plex" | "jellyfin" | "emby" | "sonarr" | "radarr" |
    "path" | "unknown"``. ``parsed_payload`` is the dict the rest of
    the router walks; ``error_message`` is non-empty only when parsing
    failed.
    """
    # Plex sends multipart form data with a JSON ``payload`` part.
    try:
        plex_payload = _plex_payload_field(req)
    except OSError as exc:
        return "plex", None, f"could not read the Plex payload part: {exc}"
    if plex_payload:
        try:
            data = json.loads(plex_payload)
        except (TypeError, ValueError) as exc:
            return "plex", None, f"Plex payload was not valid JSON: {exc}"
        if isinstance(data, dict):
            return "plex", data, ""

    # Everything else is JSON.
    try:
        data = req.get_json(silent=True, force=False) if req.is_json else None
    except Exception:
        data = None
    if not isinstance(data, dict):
        # Best-effort: try parsing the raw body as JSON.
        try:
            raw = req.get_data(as_text=True) or ""
            if raw.strip().startswith("{"):
                data = json.loads(raw)
            else:
                data = None
        except (TypeError, ValueError):
            data = None

    if not isinstance(data, dict):
        return "unknown", None, "request body was neither multipart nor JSON"

    if "NotificationType" in data:
        return "jellyfin", data, ""
    if "Event" in data and isinstance(data.get("Server"), dict):
        return "emby", data, ""
    event_type = str(data.get("eventType") or "").lower()
    if event_type and ("movie" in data or "movieFile" in data):
        return "radarr", data, ""
    if event_type and ("series" in data or "episodeFile" in data or "episodes" in data):
        return "sonarr", data, ""
    if "path" in data:
        return "path", data, ""

    return "unknown", data, "payload matches no known server type"


def _server_id_from_payload(kind: str, payload: dict[str, Any]) -> str | None:
    """Extract the source server identifier from a parsed payload.

    Plex, Emby, and Jellyfin all surface the server id in webhook
    payloads — Plex as ``Server.uuid``, Emby as ``Server.Id``, Jellyfin
    as ``ServerId``. We use whichever is present to match the
    configured registry entry.
    """
    if kind == "plex":
        return str((payload.get("Server") or {}).get("uuid") or "") or None
    if kind == "emby":
        server = payload.get("Server") or {}
        return str(server.get("Id") or server.get("uuid") or "") or None
    if kind == "jellyfin":
        return str(payload.get("ServerId") or "") or None
    return None


def _match_registry_server(
    registry: ServerRegistry,
    *,
    kind: str,
    server_id_hint: str | None,
) -> tuple[MediaServer | None, ServerConfig | None]:
    """Find the live ``MediaServer`` matching the payload's reported id.

    Returns ``(None, None)`` when no match exists. Falls back to the
    first server of the right type when the payload didn't carry an id
    (some older webhook plugins omit it) and only one such server is
    configured — that's safe because there's no ambiguity to resolve.
    """
    expected_type = _VENDOR_TYPES.get(kind)

    if expected_type is None:
        return None, None

    # Disabled servers are off the air — webhooks must not revive them.
    # Mirror the gating that ownership.server_owns_path and the orchestrator
    # scans already enforce; without this, a single webhook fire from a
    # disabled vendor still creates jobs and burns CPU.
    candidates = [(registry.get(c.id), c) for c in registry.configs() if c.type is expected_type and c.enabled]

    if server_id_hint:
        # Match against the server's *self-reported* identity
        # captured at probe time (Plex machineIdentifier, Emby/
        # Jellyfin ServerId). The locally-generated ``cfg.id`` UUID
        # never appears in vendor payloads.
        matches = [
            (live, cfg) for live, cfg in candidates if cfg.server_identity and cfg.server_identity == server_id_hint
        ]
        if len(matches) == 1:
            return matches[0]
        if len(matches) > 1:
            # Identity collision — extremely rare in practice (cloned-VM
            # scenario where two Plex installs share the same
            # machineIdentifier). The webhook can't be confidently routed
            # so we refuse rather than silently picking one. Users hit
            # this should give one of the two servers a fresh identity
            # or use the per-server fallback URL ``/api/webhooks/server/<id>``.
            logger.warning(
                "Two or more configured {} servers share the same server identity ({!r}, {} matches). "
                "This app can't tell which one this webhook came from, so it ignored it. Either re-install one "
                "server so it has a fresh identity, or point each server at its own URL '/api/webhooks/server/<server_id>' "
                "(found on the Servers page).",
                kind,
                server_id_hint,
                len(matches),
            )
            return None, None

    # Single candidate: unambiguous — use it. Covers two cases:
    # (a) the payload omits the identity hint, (b) the configured
    # entry's ``server_identity`` hasn't been populated yet (e.g. user
    # added the server while it was offline and never re-probed).
    if len(candidates) == 1:
        return candidates[0]

    return None, None


def _webhooks_enabled() -> bool:
    """The "Enable webhook processing" master switch, which covers every incoming webhook."""
    return bool(get_settings_manager().get("webhook_enabled", True))


def _explicit_registry_server(
    registry: ServerRegistry,
    *,
    kind: str,
    server_id: str,
) -> tuple[MediaServer | None, ServerConfig | None]:
    """Return the configured server a per-server webhook URL names, when it is enabled and of the payload's type.

    Args:
        registry: The live server registry.
        kind: The payload's vendor (``plex``, ``emby`` or ``jellyfin``).
        server_id: Our own server id from the URL.

    Returns:
        ``(live_server, config)``, or ``(None, None)`` when the id is unknown, disabled or another vendor's.
    """
    expected_type = _VENDOR_TYPES.get(kind)
    server_cfg = registry.get_config(server_id)
    live_server = registry.get(server_id)
    if server_cfg is None or live_server is None or not server_cfg.enabled or server_cfg.type is not expected_type:
        return None, None
    return live_server, server_cfg


def _path_from_path_payload(payload: dict[str, Any]) -> str | None:
    """The top-level ``path`` of a templated payload, if it has one."""
    path = payload.get("path")
    if isinstance(path, str) and path.strip():
        return path.strip()
    return None


def _canonicalize_path(remote_path: str, server_config: ServerConfig | None) -> str:
    """Translate a server's view of a path to the local canonical view.

    Falls back to the input path when the server has no mappings — the
    dispatcher's ownership resolver will still match if the path is
    already local.
    """
    path = _normalise_path(remote_path)
    if not server_config or not server_config.path_mappings:
        return path
    candidates = apply_path_mappings(path, server_config.path_mappings)
    return _normalise_path(candidates[0]) if candidates else path


@dataclass(frozen=True)
class _Resolution:
    """What a webhook payload asks for.

    Attributes:
        files: ``(canonical_path, {server_id: item_id})`` per file; empty when nothing is to be queued.
        reason: Why nothing is queued.
        history_status: The webhook history's status for that.
        relevant: False for an event that isn't about new media (playback and the like), which is left out of the
            history and the log: every Play in Plex would fill them.
        title: The title the payload names, for the job.
        deleted_paths: Files an upgrade replaced.
        file_ids: The *arr's file id of each file that has one.
        arr_event: The Sonarr or Radarr event the files came from.
        one_job: Whether all files go into one job (a whole show or season) rather than one each.
        noun: What the files are to each other, for the answer to several jobs.
    """

    files: list[tuple[str, dict[str, str]]] = field(default_factory=list)
    reason: str = ""
    history_status: str = "ignored"
    relevant: bool = True
    title: str | None = None
    deleted_paths: list[str] = field(default_factory=list)
    file_ids: dict[str, str] = field(default_factory=dict)
    arr_event: ArrEvent | None = None
    one_job: bool = False
    noun: str = "version"


_ANOTHER_PLEX = "sent by another Plex server"


def _resolve_arr_payload(kind: str, payload: dict[str, Any], pin: str | None) -> _Resolution:
    """Read a Sonarr or Radarr payload the way their own URLs do: same events, paths and Import Complete handling."""
    event = _read_radarr_event(payload) if kind == "radarr" else _read_sonarr_event(payload)
    if not event.about_new_file:
        return _Resolution(reason=f"Ignored event: {event.event_type}")
    if not event.paths:
        return _Resolution(reason="payload did not carry a usable file path", history_status="ignored_no_path")
    paths = _new_import_paths(kind, pin, event)
    if not paths:
        return _Resolution(reason="every file already has a job", relevant=False)
    return _Resolution(
        files=[(path, {}) for path in paths],
        title=event.title if event.titled else None,
        deleted_paths=[] if event.import_complete else event.deleted_paths,
        file_ids=event.file_ids,
        arr_event=event,
        noun="file",
    )


def _resolve_to_canonical_paths(
    *,
    kind: str,
    payload: dict[str, Any],
    live_server: MediaServer | None,
    server_cfg: ServerConfig | None,
    pin: str | None = None,
) -> _Resolution:
    """Convert any classified payload to the local files it is about.

    Usually one file. A native Plex/Jellyfin webhook that carries only an
    item id for a **multi-version** item gives one entry per version
    (each with that version's path + per-version item id) so every version
    gets a preview — as a library scan does. A Plex show or
    season gives one entry per episode file, for a single job.

    The item ids are forwarded to :func:`process_canonical_path` so
    per-server adapters that need a server-specific item id (Plex's bundle
    hash; Jellyfin's off-media GUID) use the dispatcher's hint instead of
    paying for a second API roundtrip.

    Args:
        kind: The classified payload kind.
        payload: The parsed body.
        live_server: The configured server a vendor payload came from, if one matched.
        server_cfg: That server's configuration.
        pin: The server a per-server URL names.
    """
    if kind in ("sonarr", "radarr", "path"):
        path = _path_from_path_payload(payload)
        if path:
            return _Resolution(files=[(path, {})])
        if kind == "path":
            return _Resolution(reason="payload did not carry a usable file path", history_status="ignored_no_path")
        return _resolve_arr_payload(kind, payload, pin)

    if live_server is None or server_cfg is None:
        return _Resolution(reason=f"could not match {kind} webhook to a configured server")

    try:
        event: WebhookEvent | None = live_server.parse_webhook(payload, headers=dict(request.headers))
    except Exception as exc:
        logger.debug("parse_webhook raised for {}: {}", live_server.name, exc)
        return _Resolution(reason=f"{kind} webhook parsing failed: {exc}")
    if event is None:
        return _Resolution(reason=f"{kind} payload not relevant (e.g. playback event)", relevant=False)

    if kind == "plex" and _sent_by_another_plex(payload, server_cfg.server_identity):
        return _Resolution(reason=_ANOTHER_PLEX)

    # Path-bearing webhook (templated Jellyfin) — short-circuit, one path.
    if event.remote_path:
        canonical = _canonicalize_path(event.remote_path, server_cfg)
        return _Resolution(files=[(canonical, {live_server.id: event.item_id} if event.item_id else {})])

    if not event.item_id:
        return _Resolution(reason=f"{kind} webhook had neither item id nor path", history_status="ignored_no_path")

    unresolved = _Resolution(
        reason=f"{kind} item {event.item_id!r} could not be resolved to a path (it may not be indexed yet)",
        history_status="ignored_no_path",
    )
    metadata = payload.get("Metadata")
    item_type = str(metadata.get("type") or "").lower() if isinstance(metadata, dict) else ""
    if kind == "plex" and item_type in ("show", "season"):
        # A show or season has no file of its own: its episodes do.
        episodes, title = _resolve_plex_files_from_rating_key(event.item_id, server_id=server_cfg.id)
        if not episodes:
            return unresolved
        return _Resolution(
            files=[(_canonicalize_path(path, server_cfg), {live_server.id: key}) for key, path in episodes],
            title=title,
            one_job=True,
        )

    # Item-id webhook: expand to EVERY version (multi-version fan-out).
    # Single-version items return one pair, so the common path is unchanged.
    try:
        versions = live_server.resolve_item_to_remote_paths(event.item_id)
    except Exception as exc:
        return _Resolution(reason=f"resolve_item_to_remote_paths failed: {exc}")
    if not versions:
        return unresolved

    return _Resolution(
        files=[
            (_canonicalize_path(remote_path, server_cfg), {live_server.id: version_id})
            for version_id, remote_path in versions
        ]
    )


# Test pings: Sonarr/Radarr send eventType "Test"; Emby's webhook Test button sends Event "system.webhooktest".
_TEST_EVENTS = frozenset({"test", "system.webhooktest"})


def _event_name(payload: dict[str, Any]) -> str:
    """The event a webhook payload announces, whichever vendor's field carries it (empty when none does)."""
    for key in ("Event", "NotificationType", "event", "eventType"):
        value = payload.get(key)
        if value:
            return str(value)
    return ""


def _server_labels(server_cfg: ServerConfig | None) -> ServerLabels:
    """The webhook history's server columns."""
    if server_cfg is None:
        return {}
    return {"server_id": server_cfg.id, "server_name": server_cfg.name, "server_type": server_cfg.type.value}


def _ignored(
    kind: str,
    reason: str,
    *,
    event: str = "",
    history_status: str = "ignored",
    http_status: int = 202,
    server_cfg: ServerConfig | None = None,
    advice: str = "",
    listed: bool = True,
) -> tuple[Response, int]:
    """Log a delivery that queues nothing, put it in the webhook history and answer it.

    Args:
        kind: The classified payload kind.
        reason: Why nothing is queued; the answer's ``reason``, and its ``error`` when the status is an error.
        event: The event the payload announces.
        history_status: The webhook history's status.
        http_status: The answer's status code.
        server_cfg: The server the delivery is from, when known.
        advice: What the user can do about it; makes the log line a warning.
        listed: Whether the delivery gets a row in the webhook history.

    Returns:
        The response.
    """
    logger.log(
        "WARNING" if advice else "INFO",
        "Webhook router: ignoring {} payload from {}: {}{}",
        kind,
        request.remote_addr,
        reason,
        f". {advice}" if advice else "",
    )
    if listed:
        _add_history_entry(kind, event or "Webhook", "", history_status, **_server_labels(server_cfg))
    body = {"status": "ignored", "kind": kind, "reason": reason}
    if http_status >= 400:
        body["error"] = reason
    return jsonify(body), http_status


_UNREADABLE_ADVICE = (
    "Make sure the source is sending JSON (Content-Type: application/json). "
    "Plex sends multipart/form-data with a 'payload' field; that's also accepted."
)

_UNKNOWN_ADVICE = (
    'It matches no known server type (Plex / Emby / Jellyfin / Sonarr / Radarr / generic \'{"path": "..."}\'). '
    "A custom integration needs a JSON body with a top-level 'path' field."
)


def _record_contact(server_id: str, contact: str, ignored_because: str = "") -> None:
    """Note on the server's card that it reaches this app, and why the delivery was ignored if it was."""
    record_server_contact(
        server_id, "accepted", f"{contact}, ignored: {ignored_because}" if ignored_because else contact
    )


def _would_queue(kind: str, payload: dict[str, Any], live_server: MediaServer | None) -> bool:
    """Whether a delivery announces a new file, read without looking anything up or remembering it.

    Args:
        kind: The classified payload kind.
        payload: The parsed body.
        live_server: The configured server a vendor payload came from, if one matched.
    """
    if kind in ("sonarr", "radarr", "path"):
        if _path_from_path_payload(payload):
            return True
        if kind == "path":
            return False
        arr = _read_radarr_event(payload) if kind == "radarr" else _read_sonarr_event(payload)
        return arr.about_new_file and bool(arr.paths)
    if live_server is None:
        return False
    try:
        return live_server.parse_webhook(payload, headers=dict(request.headers)) is not None
    except Exception as exc:
        logger.debug("parse_webhook raised for {}: {}", live_server.name, exc)
        return False


def _handle_delivery(
    *,
    kind: str,
    payload: dict[str, Any],
    parse_error: str,
    live_server: MediaServer | None,
    server_cfg: ServerConfig | None,
    pin: str | None = None,
):
    """Answer a delivery from a known or unknown sender: test ping, unreadable event, or files to queue.

    Shared by both URLs, after each has found the sending server its own way.
    """
    event = _event_name(payload)
    is_test = event.lower() in _TEST_EVENTS
    # Any request that gets here proves the server reaches us; the detail says when it was then ignored.
    contact = "test ping" if is_test else event or "webhook"
    if server_cfg is not None:
        _record_contact(server_cfg.id, contact)

    if is_test:
        source = server_cfg.type.value if server_cfg is not None else kind
        _add_history_entry(source, "Test", "", "test", **_server_labels(server_cfg))
        return jsonify({"status": "ignored", "kind": kind, "reason": "Test event"}), 202
    if kind == "unknown":
        return _ignored(
            kind,
            parse_error or "unrecognised",
            event=event,
            http_status=400,
            server_cfg=server_cfg,
            advice=_UNKNOWN_ADVICE,
        )

    resolution = _resolve_to_canonical_paths(
        kind=kind, payload=payload, live_server=live_server, server_cfg=server_cfg, pin=pin
    )
    if not resolution.files:
        if not resolution.relevant:
            logger.debug("Webhook router: {} payload from {}: {}", kind, request.remote_addr, resolution.reason)
            return jsonify({"status": "ignored", "kind": kind, "reason": resolution.reason}), 202
        if resolution.reason == _ANOTHER_PLEX and server_cfg is not None:
            _record_contact(server_cfg.id, contact, resolution.reason)
        return _ignored(
            kind,
            resolution.reason,
            event=event,
            history_status=resolution.history_status,
            server_cfg=server_cfg,
        )

    logger.info(
        "Webhook router: routing {} payload to {} file(s): {}",
        kind,
        len(resolution.files),
        [path for path, _ in resolution.files],
    )
    response = _dispatch_resolved(
        resolution,
        kind=kind,
        server_id_filter=pin,
        regenerate=_extract_regenerate_flag(payload),
        delay=g.webhook_delay,
    )
    if resolution.arr_event is not None:
        _remember_queued_import_files(kind, pin, resolution.arr_event)
    return response


@webhooks_bp.route("/incoming", methods=["POST"])
@_authenticate_webhook
@_validate_webhook_delay
def webhook_incoming():
    """Universal webhook entry point with auto-detected vendor routing.

    Single URL accepts payloads from Plex, Emby, Jellyfin, Sonarr,
    Radarr, and any custom integration that posts ``{"path": "..."}``.
    The router resolves the payload to local paths and hands them to the job
    core, which decides whether a job is made. A job fans out to every
    owning server.

    Auth: same shared-secret token semantics as the existing
    Sonarr/Radarr webhooks (token in ``Authorization`` header or
    ``token`` query param). Plex's native webhook UI doesn't support
    custom headers, so query-param auth is the only option for that
    source.
    """
    kind, payload, parse_error = _classify_payload(request)
    # Per-request classification at DEBUG only: a high-volume Plex install
    # would otherwise emit one INFO per webhook fire just for arrival.
    logger.debug(
        "Webhook arrived: kind={} remote={} content_type={} content_length={}",
        kind,
        request.remote_addr,
        request.content_type,
        request.content_length,
    )
    if payload is None:
        return _ignored(kind, parse_error or "unrecognised", http_status=400, advice=_UNREADABLE_ADVICE)

    registry = _build_registry_from_settings()
    live_server, server_cfg = _match_registry_server(
        registry, kind=kind, server_id_hint=_server_id_from_payload(kind, payload)
    )

    if not _webhooks_enabled():
        event = _event_name(payload)
        if server_cfg is not None:
            _record_contact(server_cfg.id, event or "webhook", "webhook processing is turned off")
        return _ignored(
            kind,
            "webhooks disabled",
            event=event,
            history_status="disabled",
            server_cfg=server_cfg,
            listed=_would_queue(kind, payload, live_server),
        )

    return _handle_delivery(
        kind=kind,
        payload=payload,
        parse_error=parse_error,
        live_server=live_server,
        server_cfg=server_cfg,
    )


@webhooks_bp.route("/server/<server_id>", methods=["POST"])
@_authenticate_webhook
@_validate_webhook_delay
def webhook_per_server(server_id: str):
    """Per-server URL — disambiguates the source AND pins dispatch.

    Two distinct uses:

    1. **Disambiguation:** auto-detection can't tell two servers apart
       (e.g. two Plex installs share a machine identifier — rare but real
       with cloned VMs). The URL's ``server_id`` overrides any server-id
       hint in the payload during resolution.
    2. **Dispatch pinning:** when the user explicitly POSTs to this URL
       they're saying "this webhook is for *this* server". We forward
       ``server_id`` as the job's ``server_id_filter``
       so previews are generated only for that server, even if a sibling
       server in the registry also owns the canonical path. Without
       this, the same Plex webhook on a Plex+Jellyfin install would
       publish to both publishers — surprising given the URL's intent.
    """
    kind, payload, parse_error = _classify_payload(request)
    registry = _build_registry_from_settings()
    server_cfg = registry.get_config(server_id)
    if payload is None:
        record_server_contact(server_id, "rejected", f"the request couldn't be read: {parse_error}")
        return _ignored(
            kind,
            parse_error or "unrecognised",
            http_status=400,
            server_cfg=server_cfg,
            advice=_UNREADABLE_ADVICE,
        )

    event = _event_name(payload)
    contact = "test ping" if event.lower() in _TEST_EVENTS else event or "webhook"
    if not _webhooks_enabled():
        _record_contact(server_id, contact, "webhook processing is turned off")
        live_server, _ = _explicit_registry_server(registry, kind=kind, server_id=server_id)
        return _ignored(
            kind,
            "webhooks disabled",
            event=event,
            history_status="disabled",
            server_cfg=server_cfg,
            listed=_would_queue(kind, payload, live_server),
        )

    if server_cfg is None:
        return _ignored(kind, f"server {server_id!r} not configured", event=event, http_status=404)
    if not server_cfg.enabled:
        # The server exists but the user has switched it off — return 202
        # (accepted-but-ignored) so the webhook source treats it as success
        # and stops retrying. 404 would imply "fix your config"; the user's
        # config is fine, they just paused this server.
        _record_contact(server_id, contact, "this server is turned off")
        return _ignored(kind, "server is disabled", event=event, server_cfg=server_cfg)

    # None for an unreadable body or another vendor's payload: the delivery is then ignored as unmatched.
    live_server, _ = _explicit_registry_server(registry, kind=kind, server_id=server_id)
    return _handle_delivery(
        kind=kind,
        payload=payload,
        parse_error=parse_error,
        live_server=live_server,
        server_cfg=server_cfg,
        pin=server_id,
    )


def _extract_regenerate_flag(payload: dict | None) -> bool:
    """Honour an opt-in ``regenerate`` flag from the webhook caller.

    Accepts either a top-level body field (``{"path": "...", "regenerate": true}``)
    or a URL query string (``?regenerate=true``). Truthy values: ``true``,
    ``1``, ``yes`` (case-insensitive). Anything else (or absent) → False.

    Both Sonarr-style and our generic webhooks can opt-in to force a
    fresh extraction without touching settings.
    """
    raw = None
    if isinstance(payload, dict):
        raw = payload.get("regenerate")
    if raw is None:
        raw = request.args.get("regenerate")
    return _param_to_bool(raw, False)


def _dispatch_resolved(
    resolution: _Resolution,
    *,
    kind: str,
    server_id_filter: str | None = None,
    regenerate: bool = False,
    delay: int | None = None,
):
    """Create the job or jobs for a resolved delivery and answer it.

    One file, or a whole show or season, is one job and its own answer. Several versions of an item, or several
    imported files, get one job each and an aggregate ``{"status": ..., "jobs": [...]}``.
    """
    options: dict[str, Any] = {
        "kind": kind,
        "server_id_filter": server_id_filter,
        "regenerate": regenerate,
        "delay": delay,
        "title": resolution.title,
        "deleted_paths": resolution.deleted_paths,
        "file_ids": resolution.file_ids,
    }
    if resolution.one_job or len(resolution.files) == 1:
        (canonical, hints), *others = resolution.files
        return jsonify(_create_webhook_job(canonical, hints, extra_files=others, **options)), 202

    jobs = [_create_webhook_job(canonical, hints, **options) for canonical, hints in resolution.files]
    statuses = [job["status"] for job in jobs]
    if "queued" in statuses:
        status = "queued"
    else:
        status = "ignored_duplicate" if set(statuses) == {"ignored_duplicate"} else "ignored"
    return (
        jsonify(
            {
                "status": status,
                "kind": kind,
                f"{resolution.noun}_count": len(jobs),
                "jobs": jobs,
                "message": f"{statuses.count('queued')}/{len(jobs)} {resolution.noun}(s) queued",
            }
        ),
        202,
    )


def _create_webhook_job(
    canonical_path: str,
    item_id_by_server: dict[str, str],
    *,
    kind: str,
    server_id_filter: str | None = None,
    regenerate: bool = False,
    delay: int | None = None,
    title: str | None = None,
    deleted_paths: list[str] | None = None,
    extra_files: list[tuple[str, dict[str, str]]] | None = None,
    file_ids: dict[str, str] | None = None,
) -> dict[str, Any]:
    """Create one webhook Job and return a result dict (no Flask response).

    No ownership pre-flight here: the path as sent may still need the server's ``webhook_prefixes``, which the
    orchestrator applies. De-duplication of repeated Plex ``library.new`` fires happens inside
    :func:`create_vendor_webhook_job`; webhooks from different sources (Plex + Sonarr for the same file)
    intentionally still create separate Jobs.
    """
    owner_sid = server_id_filter or (next(iter(item_id_by_server), None) if item_id_by_server else None)
    job_id = create_vendor_webhook_job(
        source=kind,
        canonical_path=canonical_path,
        item_id_by_server=item_id_by_server,
        server_id=owner_sid,
        server_id_filter=server_id_filter,
        regenerate=regenerate,
        delay=delay,
        title=title,
        deleted_paths=deleted_paths,
        extra_files=extra_files,
        file_ids=file_ids,
    )
    if job_id is None:
        return {
            "status": "ignored_duplicate",
            "kind": kind,
            "canonical_path": canonical_path,
            "message": "Skipped: a recent webhook for this file already started a job.",
        }
    if not job_id:
        return {
            "status": "ignored",
            "kind": kind,
            "canonical_path": canonical_path,
            "message": "No job created: no feature is on for this file's library, or no library holds it.",
        }
    files = f"{len(extra_files) + 1} files" if extra_files else canonical_path
    return {
        "status": "queued",
        "kind": kind,
        "canonical_path": canonical_path,
        "job_id": job_id,
        "message": f"Job {job_id[:8]} created for {files}",
    }
