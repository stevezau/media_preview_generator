"""Library discovery API.

Hosts the ``GET /api/libraries`` endpoint and the helpers that back it: multi-server
aggregation, the Plex HTTP fast path and type classification.
"""

from concurrent.futures import ThreadPoolExecutor

from flask import Response, jsonify, request
from loguru import logger

from ...servers import ServerRegistry
from ...servers.base import scan_unsupported_note
from ...utils import redact_secrets
from ..auth import api_token_required
from ..plex_libraries import classify_library_type
from ..settings_manager import saved_server
from . import api
from ._helpers import SERVER_CLIENT_FAILED

# The pickers' ``type`` for each display type; any other library has none, so both media filters stay on offer.
_PLAIN_TYPES = {"movie": "movie", "other_videos": "movie", "show": "show", "sports": "show", "photo": "photo"}


def _configured_servers() -> list[dict]:
    from ..settings_manager import get_settings_manager

    raw_servers = get_settings_manager().get("media_servers") or []
    if not isinstance(raw_servers, list):
        return []
    return [entry for entry in raw_servers if isinstance(entry, dict)]


def _enabled_libraries(registry: ServerRegistry, entry: dict) -> tuple[list[dict] | None, str | None, int]:
    """One configured server's enabled libraries, each tagged with the server so a picker can tell them apart.

    A library the server has but the saved list doesn't is left out, as a scan leaves it out
    (``processing._shared.previews_library_ids``). With no saved list every enabled one is offered.

    Returns:
        ``(libraries, None, 200)``, or ``(None, error_message, http_status)``.
    """
    server_id = str(entry.get("id"))
    server = registry.get(server_id)
    if server is None:
        return None, SERVER_CLIENT_FAILED, 500

    saved = {str(lib.get("id")) for lib in entry.get("libraries") or [] if isinstance(lib, dict)}
    rows: list[dict] = []
    try:
        for lib in server.list_libraries():
            # A disabled or unsaved library can't be scanned, so a picker must not offer it. The Edit server window
            # gets the full list from /api/servers/<id>.
            if not lib.enabled or (saved and str(lib.id) not in saved):
                continue
            display_type = classify_library_type(lib.kind or "", lib.agent)
            rows.append(
                {
                    "id": str(lib.id),
                    "name": lib.name,
                    "type": _PLAIN_TYPES.get(display_type, ""),
                    "agent": lib.agent,
                    "display_type": display_type,
                    "scan_note": scan_unsupported_note(server.type, lib.kind),
                    "server_id": server_id,
                    "server_name": entry.get("name") or "",
                    "server_type": (entry.get("type") or "").lower(),
                }
            )
    except Exception as exc:
        logger.warning(
            "Could not list libraries for {} ({}: {}). The schedules library picker will show no entries for this server. "
            "Verify the server is reachable on the Servers page (Test Connection).",
            entry.get("name") or server_id,
            type(exc).__name__,
            exc,
        )
        return None, f"failed to list libraries: {redact_secrets(str(exc))}", 502
    return rows, None, 200


def _libraries_for_configured_server(server_id: str) -> tuple[list[dict] | None, str | None, int]:
    """List libraries for one configured media server.

    Returns:
        ``(libraries, None, 200)``, or ``(None, error_message, http_status)``.
    """
    target = saved_server(server_id)
    if target is None:
        return None, f"server {server_id!r} not configured", 404
    if not target.get("enabled", True):
        return [], None, 200

    try:
        registry = ServerRegistry.from_settings(_configured_servers())
    except Exception as exc:
        logger.warning(
            "Could not build server registry to list libraries for {} ({}: {}). "
            "Verify the server's configuration on the Servers page.",
            server_id,
            type(exc).__name__,
            exc,
        )
        return None, f"server registry unavailable: {redact_secrets(str(exc))}", 500
    return _enabled_libraries(registry, target)


def _libraries_for_all_configured_servers() -> tuple[list[dict], list[dict]]:
    """Aggregate libraries across every configured + enabled media server, asking them side by side.

    Returns:
        The libraries in the servers' configured order, and one ``{server_id, server_name, error}`` for each server
        that couldn't be listed, so one bad server can't block the picker.
    """
    servers = _configured_servers()
    entries = [entry for entry in servers if entry.get("enabled", True) and entry.get("id")]
    if not entries:
        return [], []
    registry = ServerRegistry.from_settings(servers)
    with ThreadPoolExecutor(max_workers=len(entries)) as pool:
        results = list(pool.map(lambda entry: _enabled_libraries(registry, entry), entries))

    rows: list[dict] = []
    errors: list[dict] = []
    for entry, (libs, err, _status) in zip(entries, results, strict=True):
        if err:
            errors.append({"server_id": entry["id"], "server_name": entry.get("name") or "", "error": err})
        rows.extend(libs or [])
    return rows, errors


def _all_libraries_response() -> Response:
    libraries, errors = _libraries_for_all_configured_servers()
    body: dict = {"libraries": libraries}
    if errors:
        body["errors"] = errors
    return jsonify(body)


@api.route("/libraries")
@api_token_required
def get_libraries():
    """Get available libraries from one or all configured media servers.

    Modes:
      * ``?server_id=<id>`` — list libraries from that configured server
        (Plex / Emby / Jellyfin). Each row is tagged with its server identity.
      * (no params) — list libraries across every enabled configured server,
        tagged with ``server_id`` / ``server_name`` / ``server_type``. A server
        that can't be listed is reported in ``errors``.

    ``url`` or ``token`` in the query is refused: answering would list other servers than the one the caller named.
    """
    if "url" in request.args or "token" in request.args:
        error = (
            "This address takes no url or token. Use server_id for a saved server, or POST /api/plex/libraries "
            "to read one that isn't saved."
        )
        return jsonify({"error": error, "libraries": []}), 400
    server_id_arg = (request.args.get("server_id") or "").strip()
    if server_id_arg:
        libs, err, status = _libraries_for_configured_server(server_id_arg)
        if err:
            return jsonify({"error": err, "libraries": []}), status
        return jsonify({"libraries": libs})

    return _all_libraries_response()
