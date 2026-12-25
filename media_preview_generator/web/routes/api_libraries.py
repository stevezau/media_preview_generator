"""Library discovery API.

Hosts the ``GET /api/libraries`` endpoint and the helpers that back it: multi-server
aggregation, the Plex HTTP fast path, the in-process result cache and type classification.
:func:`clear_library_cache` is for callers that change a Plex URL or token.
"""

import threading
import time
from concurrent.futures import ThreadPoolExecutor

import requests
import urllib3
from flask import Response, jsonify, request
from loguru import logger

from ...servers import ServerRegistry
from ...servers.base import PLEX_SECTION_KINDS
from ...servers.connection_messages import ssl_failed_message, timed_out_message, unreachable_message
from ...utils import redact_secrets
from ..auth import api_token_required
from ..settings_manager import saved_server
from . import api
from ._helpers import SERVER_CLIENT_FAILED, _param_to_bool, resolve_plex_credentials

_SPORTS_AGENT_PATTERNS = ("sportarr", "sportscanner")

# The Plex library types with videos to make previews for.
_VIDEO_SECTION_TYPES = tuple(PLEX_SECTION_KINDS)

# The pickers' ``type`` for each display type; any other library has none, so both media filters stay on offer.
_PLAIN_TYPES = {"movie": "movie", "other_videos": "movie", "show": "show", "sports": "show", "photo": "photo"}

NOT_PLEX_DATA = "Server responded but did not return valid Plex data. The URL may not be pointing at a Plex server."

# Only the flat ``plex_url``/``plex_token`` path of GET /api/libraries is cached; url/token overrides bypass it.
_library_cache: dict = {"result": None, "fetched_at": 0.0}
_library_cache_lock = threading.Lock()
_LIBRARY_CACHE_TTL = 300  # 5 minutes


def clear_library_cache() -> None:
    """Reset the Plex library cache.

    Useful for tests and when settings change (e.g. Plex URL updated).
    """
    with _library_cache_lock:
        _library_cache["result"] = None
        _library_cache["fetched_at"] = 0.0


def classify_library_type(section_type: str, agent: str) -> str:
    """Name a library's type the same way for every server.

    Args:
        section_type: Plex's section type or saved kind (``"movie"``, ``"show"``, ``"episode"``, ``"photo"``), or an
            Emby or Jellyfin collection type (``"movies"``, ``"tvshows"``, ``"homevideos"``, empty for mixed).
        agent: Plex metadata agent identifier, "" for other servers.

    Returns:
        ``"movie"``, ``"show"``, ``"sports"``, ``"other_videos"``, ``"photo"``, ``"home_videos"``,
        ``"music_videos"``, ``"mixed"``, or a type not listed here unchanged.
    """
    kind = (section_type or "").lower()
    agent_lower = (agent or "").lower()
    if kind in ("show", "episode", "tvshows"):
        return "sports" if any(pattern in agent_lower for pattern in _SPORTS_AGENT_PATTERNS) else "show"
    if kind in ("movie", "movies"):
        return "other_videos" if agent_lower == "com.plexapp.agents.none" else "movie"
    return {"homevideos": "home_videos", "musicvideos": "music_videos", "": "mixed"}.get(kind, kind)


class NotPlexDataError(ValueError):
    """The address answered with something that isn't Plex's JSON, such as a web page."""


def plex_media_container(response: requests.Response) -> dict:
    """The ``MediaContainer`` of a Plex answer; ``{}`` when the JSON object has none.

    Raises:
        NotPlexDataError: The body isn't a JSON object holding one.
    """
    try:
        data = response.json()
    except ValueError as exc:
        raise NotPlexDataError(str(exc)) from exc
    container = data.get("MediaContainer", {}) if isinstance(data, dict) else None
    if not isinstance(container, dict):
        raise NotPlexDataError("the answer isn't a Plex MediaContainer")
    return container


def _fetch_libraries_via_http(
    plex_url: str,
    plex_token: str,
    verify_ssl: bool = True,
) -> list:
    """Fetch Plex libraries via direct HTTP request.

    Args:
        plex_url: Plex server URL
        plex_token: Plex authentication token
        verify_ssl: Whether to verify the server's TLS certificate

    Returns:
        List of library dicts with id, name, type, agent, and display_type.
    """
    if not verify_ssl:
        urllib3.disable_warnings(urllib3.exceptions.InsecureRequestWarning)

    response = requests.get(
        f"{plex_url.rstrip('/')}/library/sections",
        headers={"X-Plex-Token": plex_token, "Accept": "application/json"},
        timeout=10,
        verify=verify_ssl,
    )
    response.raise_for_status()

    libraries = []
    for section in plex_media_container(response).get("Directory", []):
        section_type = section.get("type")
        if section_type not in _VIDEO_SECTION_TYPES:
            continue
        agent = section.get("agent", "")
        libraries.append(
            {
                "id": str(section.get("key")),
                "name": section.get("title"),
                "type": section_type,
                "agent": agent,
                "display_type": classify_library_type(section_type, agent),
                "server_id": None,  # setup-wizard fast path: media_servers entry doesn't exist yet
                "server_name": None,
                "server_type": "plex",
            }
        )
    return libraries


def plex_libraries_or_error(
    plex_url: str, plex_token: str, *, verify_ssl: bool
) -> tuple[list[dict] | None, str | None, int]:
    """:func:`_fetch_libraries_via_http` with its failures turned into what a route answers.

    The order of the branches matters: a refused certificate (``SSLError``) and a connect timeout are both
    ``ConnectionError`` subclasses too.

    Returns:
        ``(libraries, None, 200)``, or ``(None, error_message, http_status)``.
    """
    try:
        return _fetch_libraries_via_http(plex_url, plex_token, verify_ssl=verify_ssl), None, 200
    except requests.exceptions.SSLError as e:
        error, status = ssl_failed_message(e), 502
        cause = f"the HTTPS connection failed ({e}). For a self-signed certificate, turn off 'Verify SSL certificate'"
    except requests.Timeout:
        error, status = timed_out_message("Plex", plex_url), 504
        cause = "it didn't answer in time. Try again in a minute"
    except requests.ConnectionError as e:
        error, status = unreachable_message("Plex", plex_url, e), 502
        cause = "it couldn't be reached. Check the URL and that Plex is running"
    except requests.HTTPError as e:
        code = e.response.status_code if e.response is not None else "unknown"
        if code == 401:
            error = "Plex rejected the authentication token. Re-authenticate with Plex or check your token."
        elif code == 403:
            error = "Access denied by Plex server. Ensure your account has access to this server."
        else:
            error = f"Plex returned HTTP {code}. Check Plex server logs for details."
        status, cause = 502, error
    except NotPlexDataError as e:
        error, status, cause = NOT_PLEX_DATA, 502, f"{NOT_PLEX_DATA} ({e})"
    except Exception as e:
        logger.opt(exception=True).debug("Plex libraries: request to {} failed", plex_url)
        error, status, cause = f"Couldn't load libraries: {redact_secrets(str(e))}", 500, f"{type(e).__name__}: {e}"
    logger.error("Plex libraries: couldn't load them from {}: {}.", plex_url, cause)
    return None, error, status


def _configured_servers() -> list[dict]:
    from ..settings_manager import get_settings_manager

    raw_servers = get_settings_manager().get("media_servers") or []
    if not isinstance(raw_servers, list):
        return []
    return [entry for entry in raw_servers if isinstance(entry, dict)]


def _enabled_libraries(registry: ServerRegistry, entry: dict) -> tuple[list[dict] | None, str | None, int]:
    """One configured server's enabled libraries, each tagged with the server so a picker can tell them apart.

    Returns:
        ``(libraries, None, 200)``, or ``(None, error_message, http_status)``.
    """
    server_id = str(entry.get("id"))
    server = registry.get(server_id)
    if server is None:
        return None, SERVER_CLIENT_FAILED, 500

    rows: list[dict] = []
    try:
        for lib in server.list_libraries():
            # A disabled library can't be scanned, so a picker must not offer it. The Edit server window gets the
            # full list from /api/servers/<id>.
            if not lib.enabled:
                continue
            display_type = classify_library_type(lib.kind or "", lib.agent)
            rows.append(
                {
                    "id": str(lib.id),
                    "name": lib.name,
                    "type": _PLAIN_TYPES.get(display_type, ""),
                    "agent": lib.agent,
                    "display_type": display_type,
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
      * ``?url=&token=`` — hit Plex directly with credentials that haven't
        been saved (Plex only). The saved token is only used for the saved URL.
      * (no params) — list libraries across every enabled configured server,
        tagged with ``server_id`` / ``server_name`` / ``server_type``. A server
        that can't be listed is reported in ``errors``.

    A config with only the flat ``plex_url``/``plex_token`` keys and no ``media_servers`` lists that Plex server,
    cached for 5 minutes.
    """
    server_id_arg = (request.args.get("server_id") or "").strip()
    if server_id_arg:
        libs, err, status = _libraries_for_configured_server(server_id_arg)
        if err:
            return jsonify({"error": err, "libraries": []}), status
        return jsonify({"libraries": libs})

    from ..settings_manager import get_settings_manager

    settings = get_settings_manager()
    plex_url = request.args.get("url")
    plex_token = request.args.get("token")
    has_overrides = bool(plex_url or plex_token)
    if not has_overrides and (_configured_servers() or not settings.plex_url):
        return _all_libraries_response()

    verify_ssl = _param_to_bool(request.args.get("verify_ssl"), settings.plex_verify_ssl)
    plex_url, plex_token = resolve_plex_credentials(plex_url, plex_token, settings)
    if not plex_url or not plex_token:
        return jsonify({"error": "Enter the Plex URL and token.", "libraries": []}), 400

    if not has_overrides:
        with _library_cache_lock:
            cached = _library_cache["result"]
            age = time.monotonic() - _library_cache["fetched_at"]
        if cached is not None and age < _LIBRARY_CACHE_TTL:
            return jsonify({"libraries": cached})

    libraries, err, status = plex_libraries_or_error(plex_url, plex_token, verify_ssl=verify_ssl)
    if err:
        return jsonify({"error": err, "libraries": []}), status

    if not has_overrides:
        with _library_cache_lock:
            _library_cache["result"] = libraries
            _library_cache["fetched_at"] = time.monotonic()

    return jsonify({"libraries": libraries})
