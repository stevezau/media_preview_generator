"""Multi-media-server registry API.

Surfaces the persisted ``media_servers`` array as a CRUD-style REST API
so the UI can list, add, edit, and delete configured servers without
parsing ``settings.json`` directly. Vendor-specific auth flow helpers
(Emby/Jellyfin password exchange, Jellyfin Quick Connect ceremony) live
alongside in :mod:`api_server_auth`.
"""

from __future__ import annotations

import copy
import os
import re
import uuid
from collections.abc import Callable
from typing import Any, cast
from urllib.parse import urlparse

from flask import jsonify, request
from loguru import logger

from ...config import resolve_frame_interval
from ...markers.settings import chosen_node_error, mask_server
from ...servers import (
    ServerConfig,
    ServerRegistry,
    ServerType,
    UnsupportedServerTypeError,
    server_config_from_dict,
    server_config_to_dict,
)
from ..auth import setup_or_auth_required
from ..settings_manager import get_settings_manager
from . import api
from ._helpers import SERVER_CLIENT_FAILED, SERVER_NOT_FOUND

LOUDNESS_NO_LIBRARIES = "Choose at least one movie or TV library for loudness analysis first."
LOUDNESS_NO_CPU_GROUP = "Add a CPU worker group for loudness analysis with hours outside the Pause schedule first."
LOUDNESS_CHECK_FAILED = "Couldn't check loudness analysis. Check the Plex connection, then check Setup Health again."
VOICE_NO_LIBRARIES = "Choose at least one movie or TV library for voice activity first."
VOICE_NO_CPU_GROUP = "Add a CPU worker group for voice activity with hours outside the Pause schedule first."
VOICE_CHECK_FAILED = "Couldn't check voice activity. Check the Plex connection, then check Setup Health again."

_SECRET_AUTH_KEYS = ("token", "api_key", "password", "access_token")
_REDACTED_PLACEHOLDER = "***REDACTED***"


def _redact_auth(entry: dict) -> dict:
    """Strip secrets from an auth dict before returning it over the wire.

    Keeps the auth method (``token`` / ``api_key`` / ``password``) so the UI
    can render the right edit form, but redacts any credential fields. The
    server registry never re-uses the redacted view; this is purely for
    response shaping.
    """
    auth = dict(entry.get("auth") or {})
    for secret_key in _SECRET_AUTH_KEYS:
        if secret_key in auth and auth[secret_key]:
            auth[secret_key] = _REDACTED_PLACEHOLDER
    return auth


def _get_media_servers() -> list[dict]:
    """Read the persisted ``media_servers`` array as a list (default empty)."""
    raw = get_settings_manager().get("media_servers") or []
    return list(raw) if isinstance(raw, list) else []


def _save_media_servers(servers: list[dict]) -> None:
    """Atomically persist ``servers`` back into settings."""
    get_settings_manager().set("media_servers", servers)


def _is_disabled(target: dict) -> bool:
    """True when the persisted media-servers entry is disabled.

    Treats a missing ``enabled`` key as ``True`` for back-compat — older
    settings.json files predate the per-server enable toggle.
    """
    return not bool(target.get("enabled", True))


def _find_server(server_id: str) -> dict | None:
    """Return the saved ``media_servers`` entry with this id, or ``None``."""
    return next((s for s in _get_media_servers() if isinstance(s, dict) and s.get("id") == server_id), None)


def _enabled_target(server_id: str, *, readiness_envelope: bool = False) -> tuple[dict | None, Any, Any]:
    """Look up a saved server that a probe-style endpoint may contact.

    Returns:
        ``(entry, config, None)`` for a saved, enabled server with a valid config, else ``(None, None, response)``
        where ``response`` is the 404 / 409 (disabled) / 400 (invalid config) reply to return as-is.
    """
    target = _find_server(server_id)
    if target is None:
        msg = SERVER_NOT_FOUND
        return None, None, (jsonify({"ok": False, "error": msg, "message": msg}), 404)
    if _is_disabled(target):
        return None, None, _disabled_response(target, include_readiness_envelope=readiness_envelope)
    try:
        cfg = server_config_from_dict(target)
    except Exception as exc:
        msg = f"invalid server config: {exc}"
        return None, None, (jsonify({"ok": False, "error": msg, "message": msg}), 400)
    return target, cfg, None


def _update_server_entry(server_id: str, mutate: Callable[[dict], None]) -> dict | None:
    """Apply ``mutate`` to the saved entry for ``server_id`` and persist it, all under the settings lock.

    The entry is re-read inside the lock, so a slow network call made beforehand never overwrites a concurrent edit
    with a stale copy.

    Returns:
        The updated entry, or ``None`` when the server no longer exists.
    """
    settings = get_settings_manager()
    with settings.locked():
        servers = _get_media_servers()
        for i, entry in enumerate(servers):
            if isinstance(entry, dict) and entry.get("id") == server_id:
                updated = dict(entry)
                mutate(updated)
                servers[i] = updated
                _save_media_servers(servers)
                return updated
    return None


def _disabled_response(target: dict, *, include_readiness_envelope: bool = False) -> tuple[Any, int]:
    """Standard 'server is disabled' short-circuit for probe-style endpoints.

    Disabled servers must not be probed — no network calls, no live
    client instantiation. Every endpoint that would otherwise hit the
    server (test-connection, previews-readiness, health-check,
    refresh-libraries, install-plugin) returns this envelope when the
    target's ``enabled`` flag is False, so a stale tab or external
    caller can never wake a paused server.

    Returns HTTP 409 Conflict — the request can't be served because the
    server's current persisted state forbids it. Both ``error`` and
    ``message`` are included so every JS handler (some read ``error``,
    some read ``message``) renders a clear notice without bespoke
    plumbing per endpoint.

    ``include_readiness_envelope`` widens the shape with the
    ``sections``/``vendor``/``overall_ok`` keys that the previews-
    readiness card renderer expects, so a caller that bypasses the
    frontend's pre-gate still gets a non-blank panel.
    """
    name = str(target.get("name") or "").strip() or "This server"
    msg = f"{name} is disabled. Re-enable it on the Servers page to run checks."
    body: dict[str, Any] = {
        "ok": False,
        "disabled": True,
        "message": msg,
        "error": msg,
    }
    if include_readiness_envelope:
        body.update(
            {
                "vendor": str(target.get("type") or "").lower(),
                "overall_ok": False,
                "sections": [],
            }
        )
    return jsonify(body), 409


def _probe_for_identity(entry: dict) -> str | None:
    """Probe the candidate config and return its self-reported identity.

    Used during create/update so the webhook router can later match
    inbound vendor payloads (Plex ``Server.uuid`` / Emby ``Server.Id`` /
    Jellyfin ``ServerId``) to the persisted entry. Returns ``None`` when
    the probe fails (offline, bad creds) — saving an unreachable server
    is deliberately allowed; the webhook router falls back to the
    "single candidate of this vendor" heuristic when identity is
    missing.

    Returns ``None`` immediately when ``entry.enabled`` is False —
    disabled servers must never be probed, even during a save. The
    identity field can be re-populated later by the next save after
    the user re-enables the server (any URL/auth change triggers a
    re-probe via update_server).
    """
    if not bool(entry.get("enabled", True)):
        return None

    try:
        cfg = server_config_from_dict(entry)
    except UnsupportedServerTypeError:
        return None

    try:
        live = _instantiate_for_probe(cfg)
    except Exception as exc:
        logger.info(
            "Could not auto-discover the server identity for {} ({}: {}). "
            "The server still saves; webhooks coming back with this server's id will fall through to the "
            "vendor-type fallback (works fine when only one server of this vendor is configured).",
            cfg.name or cfg.id,
            type(exc).__name__,
            exc,
        )
        return None
    if live is None:
        return None

    try:
        result = live.test_connection()
    except Exception as exc:
        logger.info(
            "Could not auto-discover the server identity for {}: connection probe failed ({}: {}). "
            "Webhooks for this server will rely on matching by server type. "
            "Verify the URL + credentials on the Servers page if this matters for your setup.",
            cfg.name or cfg.id,
            type(exc).__name__,
            exc,
        )
        return None

    return result.server_id if result.ok else None


def _instantiate_for_probe(cfg) -> Any:
    """Build a transient :class:`MediaServer` for connection probing.

    Centralised here so create/update/test-connection share the same
    Plex shim and import paths.
    """
    if cfg.type is ServerType.PLEX:
        from ...servers.plex import PlexServer as _PlexServer

        # PlexServer accepts ServerConfig directly — no shim needed.
        return _PlexServer(cfg)
    if cfg.type is ServerType.EMBY:
        from ...servers.emby import EmbyServer as _EmbyServer

        return _EmbyServer(cfg)
    if cfg.type is ServerType.JELLYFIN:
        from ...servers.jellyfin import JellyfinServer as _JellyfinServer

        return _JellyfinServer(cfg)
    return None


def _merge_auth(existing: dict, incoming: dict | None) -> dict:
    """Apply incoming auth fields without clobbering retained secrets.

    The UI round-trips the redacted form when editing — fields that come
    back as ``"***REDACTED***"`` mean "keep what's there"; any other
    value (including empty string) overrides. This avoids the foot-gun
    where saving an edit silently wipes the user's token.
    """
    merged = dict(existing or {})
    if not isinstance(incoming, dict):
        return merged
    for key, value in incoming.items():
        if key in _SECRET_AUTH_KEYS and value == _REDACTED_PLACEHOLDER:
            continue  # keep existing secret
        merged[key] = value
    return merged


def _validate_path_mappings(rows: list) -> str:
    """Save-time validation for per-server path_mappings.

    Catches three foot-guns at save rather than at job-runtime:
      * non-dict rows (UI bug),
      * missing remote_prefix or local_prefix when the row is otherwise populated,
      * local_prefix that doesn't exist on disk (silent path mapping → no previews).

    Accepts either ``remote_prefix`` (the modern multi-vendor key used
    by Emby/Jellyfin/Plex entries) or the legacy ``plex_prefix`` —
    ``ownership.py`` already coalesces both at read time, so the
    validator must too. Without this fallback, any PUT/PATCH to a
    server saved with the modern key would 400 even when the body
    is unchanged.
    """
    if not isinstance(rows, list):
        return "path_mappings must be a list"
    for idx, row in enumerate(rows):
        if not isinstance(row, dict):
            return f"path_mappings[{idx}] must be an object"
        remote_prefix = str(row.get("remote_prefix") or row.get("plex_prefix") or "").strip()
        local_prefix = str(row.get("local_prefix") or "").strip()
        if not remote_prefix and not local_prefix:
            continue  # blank row — UI tolerates these, just skip
        if not remote_prefix or not local_prefix:
            return f"path_mappings[{idx}] needs both 'remote_prefix' (or legacy 'plex_prefix') and 'local_prefix'"
        if not local_prefix.startswith("/"):
            return f"path_mappings[{idx}] local_prefix must be an absolute path (got {local_prefix!r})"
        if not os.path.isdir(local_prefix):
            return (
                f"path_mappings[{idx}] local_prefix {local_prefix!r} does not exist on this container "
                f"(file would resolve to a missing directory). Either create/mount the path or correct the value."
            )
    return ""


def _validate_exclude_paths(rows: list) -> str:
    """Save-time validation for per-server exclude_paths.

    Compiles ``regex`` rows immediately so users discover bad patterns at save time
    rather than at job-runtime, and rejects empty rows / unknown match types.
    """
    if not isinstance(rows, list):
        return "exclude_paths must be a list"
    for idx, row in enumerate(rows):
        if not isinstance(row, dict):
            return f"exclude_paths[{idx}] must be an object"
        value = str(row.get("value") or "").strip()
        if not value:
            continue  # blank row — skip
        match_type = str(row.get("type") or "path").strip().lower()
        if match_type not in ("path", "regex"):
            return f"exclude_paths[{idx}] type must be 'path' or 'regex' (got {match_type!r})"
        if match_type == "regex":
            try:
                re.compile(value)
            except re.error as exc:
                return f"exclude_paths[{idx}] regex {value!r} is not valid: {exc}"
    return ""


def _validate_plex_output(output: dict) -> str:
    """Save-time validation for Plex servers' ``output`` dict.

    The plex_config_folder must exist on disk for the BIF publisher to write to
    it; catch typos / missing mounts here instead of failing every job.
    """
    if not isinstance(output, dict):
        return "output must be an object"
    if "chapter_thumbnails" in output and not isinstance(output["chapter_thumbnails"], bool):
        return "output.chapter_thumbnails must be a boolean"
    folder = str(output.get("plex_config_folder") or "").strip()
    if not folder:
        return ""  # caller may save without populating output yet
    if not folder.startswith("/"):
        return f"output.plex_config_folder must be an absolute path (got {folder!r})"
    if not os.path.isdir(folder):
        return (
            f"output.plex_config_folder {folder!r} does not exist on this container. "
            f"Verify the path is correct and that the volume is mounted."
        )
    return ""


def _merge_markers_update(base_markers: object, posted: object) -> object:
    """Deep-merge a posted per-server ``markers`` block over the stored one.

    PUT/PATCH is patch semantics everywhere else in this payload (see ``base.get(...)`` fallbacks
    throughout ``_validate_server_payload``) — but ``markers`` is itself an object with several
    independent fields (``enabled``, ``library_ids``, ``plex.db_write_confirmed_at``,
    ``plex.on_plex_redetect``). Without a merge, posting only ``{"enabled": false}`` would fall
    straight into ``validate_server``'s "reset to defaults" path for every field the client didn't
    mention — wiping a confirmed Plex server's ``db_write_confirmed_at`` (forcing re-confirmation
    to re-enable) and any explicit ``library_ids`` selection.

    A field the client *does* send always wins, including an explicit ``null`` (``library_ids:
    null`` means "all libraries"; ``plex.db_write_confirmed_at: null`` clears the confirmation) —
    merging only fills in keys the client's payload omits entirely. Clearing the confirmation this
    way while leaving ``enabled`` at its current ``true`` still 400s: ``validate_server`` refuses
    an enabled Plex block with no confirmation on record, so revoking it must be sent together
    with ``enabled: false`` in the same request.

    Args:
        base_markers: The server's currently-stored ``markers`` block (may be missing/invalid).
        posted: The client's posted ``markers`` value.

    Returns:
        The merged block when ``posted`` is a dict; ``posted`` unchanged otherwise: ``None``, which
        ``validate_server`` turns into the defaults (Intro & Credits off, no confirmation), or a
        malformed non-dict value that ``validate_server`` rejects.
    """
    if not isinstance(posted, dict):
        return posted
    base = base_markers if isinstance(base_markers, dict) else {}
    merged = {**base, **posted}
    # Only sub-merge when BOTH sides are dicts. If the client posted a non-dict "plex" (a string,
    # a list, ...), `**posted` above already put that raw value into `merged["plex"]` — leave it
    # there so validate_server's own "markers.plex must be an object" check rejects it with a 400,
    # rather than this helper crashing on `{**base_plex, **"not a dict"}`. Same reasoning covers an
    # explicit `"plex": null`: `isinstance(None, dict)` is False, so the sub-merge is skipped and
    # the posted `None` (which clears the confirmation) is left to win, instead of `None or {}`
    # silently discarding it and keeping the stored value.
    if isinstance(base.get("plex"), dict) and isinstance(posted.get("plex"), dict):
        merged["plex"] = {**base["plex"], **posted["plex"]}
        # The Plex marker agent block is the same story one level down: a client that sends only
        # ``plex.on_plex_redetect`` must not switch the agent off by omission.
        if isinstance(base["plex"].get("agent"), dict) and isinstance(posted["plex"].get("agent"), dict):
            merged["plex"]["agent"] = {**base["plex"]["agent"], **posted["plex"]["agent"]}
    return merged


def _validate_server_payload(
    data: dict[str, Any],
    *,
    is_update: bool = False,
    existing: dict | None = None,
) -> tuple[dict | None, str]:
    """Coerce a request body into a ``media_servers`` entry.

    Returns ``(entry, error)`` — ``entry`` is the dict ready to persist
    when validation passes; ``error`` is a non-empty message otherwise.

    For updates, ``existing`` holds the previously persisted entry so
    we can fill in fields the client didn't send (typical "patch"
    semantics) and merge auth without dropping secrets.
    """
    if not isinstance(data, dict):
        return None, "request body must be a JSON object"

    base = dict(existing) if existing else {}

    type_value = str(data.get("type") or base.get("type") or "").strip().lower()
    if not type_value:
        return None, "type is required (one of: plex, emby, jellyfin)"
    try:
        ServerType(type_value)
    except ValueError:
        return None, f"unknown type {type_value!r}; must be plex, emby, or jellyfin"

    name = str(data.get("name") or base.get("name") or "").strip()
    if not name:
        return None, "name is required"

    url = str(data.get("url") or base.get("url") or "").strip()
    if not url:
        return None, "url is required"
    # Issue #247 follow-up: a bare hostname like ``EmbyTest4`` (or
    # ``localhost:8096`` — urlparse reads ``localhost`` as the scheme)
    # used to slip through and surface the raw ``requests`` error
    # "Invalid URL '<host>/System/Info': No scheme supplied" deep in
    # the Emby/Jellyfin probe. ``api_plex.py``'s legacy endpoint catches
    # this for Plex; doing it here covers create/update/test-connection
    # for every vendor uniformly.
    parsed = urlparse(url)
    if parsed.scheme not in ("http", "https") or not parsed.netloc:
        return None, (
            f"Invalid URL {url!r}. Include the scheme and host, "
            "e.g. http://emby:8096 or https://plex.example.com:32400."
        )

    auth_in = data.get("auth")
    if is_update and auth_in is not None:
        auth = _merge_auth(base.get("auth") or {}, auth_in)
    else:
        auth = dict(auth_in) if isinstance(auth_in, dict) else dict(base.get("auth") or {})

    libraries = data.get("libraries") if "libraries" in data else base.get("libraries", [])
    path_mappings = data.get("path_mappings") if "path_mappings" in data else base.get("path_mappings", [])
    exclude_paths = data.get("exclude_paths") if "exclude_paths" in data else base.get("exclude_paths", [])
    output = data.get("output") if "output" in data else base.get("output", {})
    if libraries is not None and not isinstance(libraries, list):
        return None, "libraries must be a list"

    # When a client (or scripted deploy) creates / updates a server without
    # specifying ``output.frame_interval``, default it to the user's current
    # global ``thumbnail_interval`` rather than letting the read-side fallback
    # silently fill in the documented 10s default. This mirrors PR #240's
    # design — global is the source of truth — and stops Jellyfin/Emby entries
    # from being born with ``frame_interval`` missing, which is the
    # configuration that produced the user-visible drift in #238.
    if isinstance(output, dict) and "frame_interval" not in output:
        try:
            global_interval = get_settings_manager().get("thumbnail_interval")
            if isinstance(global_interval, int) and global_interval > 0:
                output = dict(output)
                output["frame_interval"] = global_interval
        except Exception:
            pass
    # health_dismissals is managed by the per-row dismiss endpoint
    # (POST /previews-readiness/(dis|un)dismiss). The modal Save form
    # never sends it, so this MUST carry-forward from ``base`` or every
    # Save would silently wipe the user's dismissals — the issue #237
    # follow-up bug SpartacusIam reported (2026-05-15): "if you hit save
    # at the time of the dismiss or any later time they all undismiss
    # again." Whitelist-only entry-construction below means a missing
    # key here is a dropped field, not a no-op.
    health_dismissals = (
        data.get("health_dismissals") if "health_dismissals" in data else base.get("health_dismissals", [])
    )

    from ...markers.settings import default_server_markers
    from ...markers.settings import validate_server as _validate_markers

    stored_markers = base.get("markers")
    if "markers" in data:
        # stored_markers is passed on as well: only a newly chosen Plex database node is checked (markers.settings).
        markers_block, err = _validate_markers(
            _merge_markers_update(stored_markers, data.get("markers")), type_value, stored_markers
        )
        if err:
            return None, err
    elif isinstance(stored_markers, dict):
        # Carried forward as stored, without re-validating: a client that doesn't send markers (a script or the PATCH
        # callers; the Edit dialog always sends them) must not be blocked from URL/auth/library edits by a block that no
        # longer validates (hand-edited, or a later rule). Readers fall back to Intro & Credits off for an invalid
        # block (markers.settings.load_server).
        markers_block = copy.deepcopy(stored_markers)
    else:
        if stored_markers is not None:
            logger.warning("Server {!r} had an unreadable Intro & Credits block; saved with Intro & Credits off", name)
        markers_block = default_server_markers(type_value)

    from ...loudness.settings import default_server_loudness, validate_server_loudness

    # Plex only: other servers keep no loudness block (a posted one is ignored, like the Edit dialog's {}).
    loudness_block = None
    if type_value == "plex":
        stored_loudness = base.get("loudness")
        library_kinds = {str(lib.get("id")): lib.get("kind") for lib in libraries or [] if isinstance(lib, dict)}
        if "loudness" in data:
            # Patch semantics like markers: a field the client leaves out keeps its stored value.
            posted = data.get("loudness")
            loudness_block, err = validate_server_loudness(
                {**stored_loudness, **posted}
                if isinstance(stored_loudness, dict) and isinstance(posted, dict)
                else posted,
                type_value,
                library_kinds=library_kinds,
            )
            if err:
                return None, err
        elif isinstance(stored_loudness, dict):
            loudness_block = copy.deepcopy(stored_loudness)
            if "libraries" in data:
                # A library's type can change without posting loudness; do not save a choice it no longer supports.
                loudness_block, err = validate_server_loudness(loudness_block, type_value, library_kinds=library_kinds)
                if err:
                    return None, err
        else:
            loudness_block = default_server_loudness()

    from ...voice.settings import default_server_voice, validate_server_voice

    # Plex only, like loudness: other servers keep no voice block.
    voice_block = None
    if type_value == "plex":
        stored_voice = base.get("voice")
        library_kinds = {str(lib.get("id")): lib.get("kind") for lib in libraries or [] if isinstance(lib, dict)}
        if "voice" in data:
            # Patch semantics like loudness: a field the client leaves out keeps its stored value.
            posted = data.get("voice")
            voice_block, err = validate_server_voice(
                {**stored_voice, **posted} if isinstance(stored_voice, dict) and isinstance(posted, dict) else posted,
                type_value,
                library_kinds=library_kinds,
            )
            if err:
                return None, err
        elif isinstance(stored_voice, dict):
            voice_block = copy.deepcopy(stored_voice)
            if "libraries" in data:
                # A library's type can change without posting voice; do not save a choice it no longer supports.
                voice_block, err = validate_server_voice(voice_block, type_value, library_kinds=library_kinds)
                if err:
                    return None, err
        else:
            voice_block = default_server_voice()

    err = _validate_path_mappings(path_mappings or [])
    if err:
        return None, err
    err = _validate_exclude_paths(exclude_paths or [])
    if err:
        return None, err
    if type_value == "plex":
        err = _validate_plex_output(output or {})
        if err:
            return None, err

    enabled = bool(data.get("enabled", base.get("enabled", True)))
    verify_ssl = bool(data.get("verify_ssl", base.get("verify_ssl", True)))
    try:
        timeout = int(data.get("timeout") or base.get("timeout") or 30)
    except (TypeError, ValueError):
        return None, "timeout must be a whole number of seconds"

    server_identity = data.get("server_identity", base.get("server_identity"))
    entry = {
        "id": str(data.get("id") or base.get("id") or ""),
        "type": type_value,
        "name": name,
        "enabled": enabled,
        "url": url,
        "auth": auth,
        "verify_ssl": verify_ssl,
        "timeout": timeout,
        "libraries": list(libraries or []),
        "path_mappings": list(path_mappings or []),
        "exclude_paths": list(exclude_paths or []),
        "output": dict(output or {}),
        "server_identity": str(server_identity) if server_identity else None,
        # Carry-forward only — see comment above on health_dismissals.
        "health_dismissals": list(health_dismissals or []),
        "markers": markers_block,
    }
    if loudness_block is not None:
        entry["loudness"] = loudness_block
    if voice_block is not None:
        entry["voice"] = voice_block

    # Sanity-check the result: server_config_from_dict applies its own
    # validation rules (type, library shapes). Catch unsupported types
    # here too even though we filtered above — defensive.
    try:
        server_config_from_dict(entry)
    except UnsupportedServerTypeError as exc:
        return None, str(exc)

    return entry, ""


@api.route("/servers", methods=["GET"])
@setup_or_auth_required
def list_servers() -> Any:
    """List every configured media server with redacted credentials.

    Returns the persisted ``media_servers`` array verbatim except that
    auth credentials are masked. The UI uses this to render the per-server
    cards on the Servers page; the legacy Settings page still reads the
    flat ``plex_*`` keys derived from ``media_servers[0]`` for back-compat.
    """
    settings = get_settings_manager()
    raw_servers = settings.get("media_servers") or []
    if not isinstance(raw_servers, list):
        logger.warning(
            "The 'media_servers' entry in settings.json isn't in the expected format "
            "(should be a list of servers, found a single value of type {!r}). "
            "Treating it as empty: your previously-added servers will not appear on the Servers page "
            "until the setting is fixed. Easiest fix: re-add the servers via the UI; "
            "advanced fix: edit settings.json so 'media_servers' is a JSON array and restart the app.",
            type(raw_servers).__name__,
        )
        raw_servers = []

    response_servers: list[dict] = []
    for entry in raw_servers:
        if not isinstance(entry, dict):
            continue
        try:
            cfg = server_config_from_dict(entry)
        except UnsupportedServerTypeError as exc:
            logger.warning(
                "Hiding one configured media server because its type isn't recognised ({}). "
                "Other configured servers still appear normally. "
                "Open the Servers page and either correct the type "
                "(must be one of: plex, emby, jellyfin) or delete the entry.",
                exc,
            )
            continue
        response_servers.append(
            {
                **server_config_to_dict(cfg),
                "auth": _redact_auth(entry),
                "markers": mask_server(entry.get("markers"), cfg.type.value),
            }
        )

    return jsonify({"servers": response_servers})


@api.route("/servers/<server_id>", methods=["GET"])
@setup_or_auth_required
def get_server(server_id: str):
    """Return a single server's configuration with credentials redacted."""
    settings = get_settings_manager()
    raw_servers = settings.get("media_servers") or []
    if not isinstance(raw_servers, list):
        return jsonify({"error": "media_servers not configured"}), 404

    for entry in raw_servers:
        if not isinstance(entry, dict):
            continue
        if str(entry.get("id") or "") != server_id:
            continue
        try:
            cfg = server_config_from_dict(entry)
        except UnsupportedServerTypeError as exc:
            return jsonify({"error": str(exc)}), 400
        return jsonify(
            {
                **server_config_to_dict(cfg),
                "auth": _redact_auth(entry),
                "markers": mask_server(entry.get("markers"), cfg.type.value),
            }
        )

    return jsonify({"error": SERVER_NOT_FOUND}), 404


@api.route("/servers/owners", methods=["GET"])
@setup_or_auth_required
def get_path_owners():
    """Return which configured servers own a given canonical path.

    Useful for diagnostics ("why isn't Foo.mkv going to Plex?") and as the
    backbone of the universal webhook router. Resolves against every
    configured server (Plex, Emby, Jellyfin), not just the first one.

    Query params:
        path: Absolute local file path to test ownership for. Required.
    """
    from ...utils import sanitize_path

    raw_path = (request.args.get("path") or "").strip()
    if not raw_path:
        return jsonify({"error": "path query parameter required"}), 400
    path = sanitize_path(raw_path)

    settings = get_settings_manager()
    raw_servers = settings.get("media_servers") or []
    if not isinstance(raw_servers, list):
        raw_servers = []

    # Build a registry without instantiating live clients — we only need
    # the ownership resolver, which works off ServerConfig dataclasses.
    registry = ServerRegistry.from_settings(raw_servers)
    matches = registry.find_owning_servers(path)

    return jsonify(
        {
            "path": path,
            "owners": [
                {
                    "server_id": m.server_id,
                    "library_id": m.library_id,
                    "library_name": m.library_name,
                    "local_prefix": m.local_prefix,
                }
                for m in matches
            ],
        }
    )


@api.route("/servers/<server_id>/refresh-libraries", methods=["POST"])
@setup_or_auth_required
def refresh_server_libraries(server_id: str):
    """Re-fetch a server's library list from its API and persist the snapshot.

    Calls :meth:`MediaServer.list_libraries` on the live client and writes
    the result back into the persisted ``media_servers`` array. Existing
    per-library ``enabled`` toggles for libraries that survive the refresh
    are preserved; new libraries default to enabled.

    Supports Plex, Emby, and Jellyfin via :func:`_instantiate_for_probe`.
    Unrecognised server types raise :class:`UnsupportedServerTypeError` and
    surface as a 400.
    """
    target_entry, target_cfg, refused = _enabled_target(server_id)
    if refused is not None:
        return refused

    # Build the live server directly from the per-server ServerConfig
    # rather than going through the global registry + load_config(). This
    # lets the endpoint work in multi-server-only deployments (no Plex
    # configured) and avoids a hard dependency on PLEX_URL/PLEX_TOKEN
    # being set in the env when refreshing an Emby/Jellyfin server.
    try:
        server = _instantiate_for_probe(target_cfg)
    except Exception as exc:
        logger.warning(
            "Refresh Libraries: could not build a client for media server {!r} ({}: {}). "
            "Other servers still refresh normally. "
            "Verify the URL, type, and credentials on the Servers page; "
            "use 'Test connection' there to confirm the server is reachable.",
            target_cfg.name or server_id,
            type(exc).__name__,
            exc,
        )
        return jsonify({"error": f"{SERVER_CLIENT_FAILED} ({exc})"}), 500
    if server is None:
        return jsonify({"error": SERVER_CLIENT_FAILED}), 500

    try:
        new_libraries = server.list_libraries()
    except Exception as exc:
        logger.warning(
            "Refresh Libraries: media server {!r} returned an error when asked for its library list "
            "({}: {}). The cached library list isn't being updated this time: the existing list "
            "stays in place, so jobs and the Servers page keep working. "
            "Verify the server is reachable and credentials haven't expired; "
            "use 'Test connection' on the Servers page to confirm.",
            target_cfg.name or server_id,
            type(exc).__name__,
            exc,
        )
        return jsonify({"error": f"server query failed: {exc}"}), 502

    # Identity is captured here too: list_libraries having succeeded means the connection works, which closes the gap
    # for servers added while offline. Probed before taking the settings lock because it is a network call.
    probed_identity = ""
    if not cast(dict, target_entry).get("server_identity"):
        try:
            probe = server.test_connection()
            if probe.ok and probe.server_id:
                probed_identity = probe.server_id
        except Exception as exc:
            logger.debug("Refresh libraries: identity probe raised: {}", exc)

    serialised_libraries: list[dict] = []

    def apply_refresh(entry: dict) -> None:
        # Libraries that survive the refresh keep the user's per-library 'enabled' toggle (matched by id).
        existing_enabled = {
            str(lib.get("id")): bool(lib.get("enabled", True))
            for lib in entry.get("libraries") or []
            if isinstance(lib, dict) and lib.get("id")
        }
        serialised_libraries.clear()
        serialised_libraries.extend(
            {
                "id": lib.id,
                "name": lib.name,
                "remote_paths": list(lib.remote_paths),
                "enabled": existing_enabled.get(lib.id, lib.enabled),
                "kind": lib.kind,
            }
            for lib in new_libraries
        )
        entry["libraries"] = list(serialised_libraries)
        if probed_identity and not entry.get("server_identity"):
            entry["server_identity"] = probed_identity

    if _update_server_entry(server_id, apply_refresh) is None:
        return jsonify({"error": SERVER_NOT_FOUND}), 404

    return jsonify(
        {
            "server_id": server_id,
            "libraries": serialised_libraries,
            "count": len(serialised_libraries),
        }
    )


# ---------------------------------------------------------------------------
# CRUD endpoints
# ---------------------------------------------------------------------------


@api.route("/servers", methods=["POST"])
@setup_or_auth_required
def create_server():
    """Persist a new media server entry.

    Body: a partial ``ServerConfig`` JSON object — ``type``, ``name``,
    ``url`` are required; ``auth``/``libraries``/``path_mappings``/``output``
    optional. The ``id`` field is generated server-side as a UUID and
    surfaces in the response so the caller can show it in the URL row /
    use it for follow-up calls.

    The endpoint does **not** validate the server is reachable — that's
    the dedicated ``/api/servers/test-connection`` endpoint's job, which
    the wizard typically calls first. Saving an unreachable server is
    deliberately allowed so users can prepare config offline.
    """
    payload = request.get_json(silent=True) or {}
    entry, error = _validate_server_payload(payload, is_update=False)
    if entry is None:
        return jsonify({"error": error}), 400

    # Generate id when the client didn't supply one (typical), or keep
    # the supplied id (useful for migrations / scripted deploys) provided
    # it doesn't collide.
    if not entry["id"]:
        entry["id"] = uuid.uuid4().hex
    if _find_server(entry["id"]) is not None:
        return jsonify({"error": f"server id {entry['id']!r} already exists"}), 409

    # Best-effort: probe the new server so the webhook router can match
    # inbound vendor payloads by identity. Skipped silently when the
    # client supplied an explicit identity or the probe fails.
    if not entry.get("server_identity"):
        identity = _probe_for_identity(entry)
        if identity:
            entry["server_identity"] = identity

    with get_settings_manager().locked():
        servers = _get_media_servers()
        if any(isinstance(s, dict) and s.get("id") == entry["id"] for s in servers):
            return jsonify({"error": f"server id {entry['id']!r} already exists"}), 409
        error = chosen_node_error(entry.get("markers"), None)
        if error:
            return jsonify({"error": error}), 400
        servers.append(entry)
        _save_media_servers(servers)
    logger.info("Added media server {!r} (id={})", entry["name"], entry["id"])

    return (
        jsonify(
            {
                **server_config_to_dict(server_config_from_dict(entry)),
                "auth": _redact_auth(entry),
                "markers": mask_server(entry.get("markers"), str(entry.get("type") or "")),
            }
        ),
        201,
    )


@api.route("/servers/<server_id>", methods=["PUT", "PATCH"])
@setup_or_auth_required
def update_server(server_id: str):
    """Update fields on an existing server.

    Both PUT and PATCH accept a partial body — fields the client
    omits keep their current value. Auth fields are merged: any
    secret coming back as ``"***REDACTED***"`` is treated as
    "leave alone" so the UI can safely send back the form payload
    after a redacted GET.
    """
    payload = request.get_json(silent=True) or {}

    entry = _find_server(server_id)
    if entry is None:
        return jsonify({"error": SERVER_NOT_FOUND}), 404
    updated, error = _validate_server_payload(payload, is_update=True, existing=entry)
    if updated is None:
        return jsonify({"error": error}), 400
    updated["id"] = server_id  # never let id be changed via update

    # Re-probe identity when URL or auth changed; otherwise keep the existing identity so we don't lose it if the
    # probe is transiently flaky. Probed before taking the settings lock because it is a network call.
    fresh_identity = None
    if updated.get("url") != entry.get("url") or updated.get("auth") != entry.get("auth"):
        fresh_identity = _probe_for_identity(updated)

    settings = get_settings_manager()
    with settings.locked():
        servers = _get_media_servers()
        index = next((i for i, s in enumerate(servers) if isinstance(s, dict) and s.get("id") == server_id), None)
        if index is None:
            return jsonify({"error": SERVER_NOT_FOUND}), 404
        if servers[index] != entry:
            # Edited while we were probing: apply this payload on top of the current entry instead.
            updated, error = _validate_server_payload(payload, is_update=True, existing=servers[index])
            if updated is None:
                return jsonify({"error": error}), 400
            updated["id"] = server_id
        error = chosen_node_error(updated.get("markers"), servers[index].get("markers"))
        if error:
            return jsonify({"error": error}), 400
        if fresh_identity:
            updated["server_identity"] = fresh_identity
        servers[index] = updated
        _save_media_servers(servers)
    logger.info("Updated media server {!r} (id={})", updated["name"], server_id)
    return jsonify(
        {
            **server_config_to_dict(server_config_from_dict(updated)),
            "auth": _redact_auth(updated),
            "markers": mask_server(updated.get("markers"), str(updated.get("type") or "")),
        }
    )


@api.route("/servers/<server_id>", methods=["DELETE"])
@setup_or_auth_required
def delete_server(server_id: str):
    """Remove a server entry.

    No tombstone, no "soft delete" — once gone the entry is gone.
    Returning the deleted entry's id lets the caller confirm what was
    removed; we don't return the auth body since the entry is gone.
    """
    target = _find_server(server_id)
    if target is None:
        return jsonify({"error": SERVER_NOT_FOUND}), 404

    # Best-effort: unregister this server's webhook from plex.tv before
    # we drop the entry. Otherwise Plex keeps POSTing to a URL that's no
    # longer associated with the deleted server. Failures here don't
    # block the delete — the user's intent (remove from this app) is
    # what we honour.
    if (target.get("type") or "").lower() == "plex":
        try:
            from .. import plex_webhook_registration as pwh

            token = ((target.get("auth") or {}).get("token") or "").strip()
            url = ((target.get("output") or {}).get("webhook_public_url") or "").strip()
            if token and url:
                pwh.unregister(token, url)
                logger.info(
                    "Removed Plex webhook registration for deleted server {} (url={})",
                    target.get("name") or server_id,
                    url,
                )
        except Exception as exc:
            logger.warning(
                "Could not unregister the Plex webhook for deleted server {} ({}: {}). "
                "You may want to remove it manually from plex.tv → Account → Webhooks.",
                target.get("name") or server_id,
                type(exc).__name__,
                exc,
            )

    with get_settings_manager().locked():
        remaining = [s for s in _get_media_servers() if not (isinstance(s, dict) and s.get("id") == server_id)]
        _save_media_servers(remaining)
    logger.info("Removed media server id={}", server_id)
    return jsonify({"deleted": server_id})


@api.route("/servers/test-connection", methods=["POST"])
@setup_or_auth_required
def test_server_connection():
    """Probe a server using a candidate config without saving it.

    Used by the "Test connection" button in the Add Server wizard
    before the user commits to creating the entry. The body has the
    same shape as :func:`create_server`'s but no entry is persisted —
    we instantiate a transient :class:`MediaServer` and call its
    :meth:`test_connection`. Always returns 200 with a JSON
    ``ConnectionResult``; the actual probe outcome lives in ``ok``.
    """
    payload = request.get_json(silent=True) or {}
    entry, error = _validate_server_payload(payload, is_update=False)
    if entry is None:
        return jsonify({"ok": False, "message": error}), 400

    # We don't need a stable id for a transient probe.
    if not entry.get("id"):
        entry["id"] = "test-connection"

    cfg = server_config_from_dict(entry)
    live = _instantiate_for_probe(cfg)
    if live is None:
        return jsonify({"ok": False, "message": f"unsupported type {cfg.type.value!r}"}), 400

    try:
        result = live.test_connection()
    except Exception as exc:
        logger.warning(
            "Test connection: unexpected error contacting media server at {} ({}: {}). "
            "The Test connection dialog will show this error message verbatim. "
            "Check the URL and credentials, and that the server is reachable from this app's container.",
            cfg.url,
            type(exc).__name__,
            exc,
        )
        return jsonify({"ok": False, "message": f"Couldn't test the connection: {exc}"}), 200

    response_body = {
        "ok": result.ok,
        "server_id": result.server_id,
        "server_name": result.server_name,
        "version": result.version,
        "message": result.message,
    }
    # Trickplay-disabled / settings-misconfigured surfacing moved to
    # the unified `/api/servers/<id>/health-check` panel on the Edit
    # Server modal (works for Plex/Emby/Jellyfin instead of just one
    # vendor + one flag). The wizard's pre-save warning was set-but-
    # never-read dead code anyway — the user opens Edit-Server right
    # after Save and sees the full health-check there.
    return jsonify(response_body)


@api.route("/servers/<server_id>/test-connection", methods=["POST"])
@setup_or_auth_required
def test_existing_server_connection(server_id: str):
    """Probe a saved server's connection on demand.

    Drives the "Test connection" button on the /servers page +
    Edit Server modal so users can verify after credential changes
    without having to wait for the next webhook to surface a failure.
    Returns the same shape as :func:`test_server_connection`.
    """
    target, cfg, refused = _enabled_target(server_id)
    if refused is not None:
        return refused

    live = _instantiate_for_probe(cfg)
    if live is None:
        return jsonify({"ok": False, "message": f"unsupported type {cfg.type.value!r}"}), 400

    try:
        result = live.test_connection()
    except Exception as exc:
        logger.warning(
            "Test connection: unexpected error contacting saved server {!r} ({}: {})",
            cfg.name or cfg.id,
            type(exc).__name__,
            exc,
        )
        return jsonify({"ok": False, "message": f"Couldn't test the connection: {exc}"}), 200

    response_payload: dict = {
        "ok": result.ok,
        "server_id": result.server_id,
        "server_name": result.server_name,
        "version": result.version,
        "message": result.message,
    }

    # For Jellyfin, also probe the Media Preview Bridge plugin so the
    # UI can show a Plugin: installed/missing badge from a single Test
    # Connection click. Only fires when the connection itself succeeded
    # (no point probing a server we can't reach).
    if result.ok and cfg.type is ServerType.JELLYFIN and hasattr(live, "check_plugin_installed"):
        try:
            response_payload["plugin"] = live.check_plugin_installed()
        except Exception as exc:
            logger.debug("Plugin probe failed for {!r}: {}", cfg.name, exc)
            response_payload["plugin"] = {"installed": False, "version": "", "error": str(exc)[:200]}

    return jsonify(response_payload)


def _forget_marker_capability(server_id: str) -> None:
    from ...markers.inspect import forget_capability

    forget_capability(server_id)


@api.route("/servers/<server_id>/install-plugin", methods=["POST"])
@setup_or_auth_required
def install_jellyfin_plugin(server_id: str):
    """One-click install of the Media Preview Bridge plugin on a saved Jellyfin or Emby server.

    Drives the Install / Update buttons on the Edit Server modal. Jellyfin:
    :meth:`JellyfinServer.install_plugin` adds our manifest URL to Jellyfin's
    plugin repositories, queues the package install, and requests a restart.
    Emby: :meth:`EmbyServer.install_plugin` installs from Emby's own catalog
    and restarts, or answers ``manual: true`` when the catalog doesn't list
    the plugin (the user installs the DLL by hand). Caller polls the server's
    status afterwards for the plugin badge to flip.
    """
    target, cfg, refused = _enabled_target(server_id)
    if refused is not None:
        return refused

    if cfg.type not in (ServerType.JELLYFIN, ServerType.EMBY):
        return jsonify({"ok": False, "error": "plugin install is for Jellyfin and Emby servers"}), 400

    live = _instantiate_for_probe(cfg)
    if live is None or not hasattr(live, "install_plugin"):
        return jsonify({"ok": False, "error": "this client doesn't support plugin install"}), 400

    try:
        result = live.install_plugin()
    except Exception as exc:
        logger.warning("Plugin install on {!r} raised: {}", cfg.name or cfg.id, exc)
        return jsonify({"ok": False, "error": str(exc)}), 200
    finally:
        _forget_marker_capability(server_id)  # the Intro & Credits tab's cached plugin state is out of date now

    return jsonify(result)


@api.route("/servers/<server_id>/uninstall-plugin", methods=["POST"])
@setup_or_auth_required
def uninstall_jellyfin_plugin(server_id: str):
    """One-click uninstall Media Preview Bridge plugin on a saved Jellyfin server.

    Drives the "Uninstall plugin" toggle on the Previews readiness
    card (visible when the plugin is currently installed). Removes
    the package via ``DELETE /Packages/{GUID}`` and restarts Jellyfin.
    Repo URL is left in place for possible re-install.

    Same response shape as ``/install-plugin``:
    ``{steps, ok, error}`` so the UI can render the step-list progress
    component identically.
    """
    target, cfg, refused = _enabled_target(server_id)
    if refused is not None:
        return refused

    if cfg.type is not ServerType.JELLYFIN:
        return jsonify({"ok": False, "error": "plugin uninstall is Jellyfin-only"}), 400

    live = _instantiate_for_probe(cfg)
    if live is None or not hasattr(live, "uninstall_plugin"):
        return jsonify({"ok": False, "error": "this Jellyfin client doesn't support plugin uninstall"}), 400

    try:
        result = live.uninstall_plugin()
    except Exception as exc:
        logger.warning("Plugin uninstall on {!r} raised: {}", cfg.name or cfg.id, exc)
        return jsonify({"ok": False, "error": str(exc)}), 200
    finally:
        _forget_marker_capability(server_id)  # the Intro & Credits tab's cached plugin state is out of date now

    return jsonify(result)


@api.route("/servers/<server_id>/previews-readiness", methods=["GET"])
@setup_or_auth_required
def previews_readiness(server_id: str):
    """Unified previews-readiness probe for all server vendors.

    Delegates to ``live.previews_readiness()`` which every vendor
    adapter implements (Plex / Emby / Jellyfin) returning the same
    envelope shape — ``{vendor, overall_ok, sections: [...]}``. The
    frontend walks sections to render the card without any vendor
    branching.

    See :meth:`MediaServer.previews_readiness` for the envelope
    contract; see the ``previews_readiness`` docstring in each
    vendor for the section set it emits.
    """
    target, cfg, refused = _enabled_target(server_id, readiness_envelope=True)
    if refused is not None:
        return refused

    live = _instantiate_for_probe(cfg)
    if live is None:
        return jsonify({"ok": False, "error": SERVER_CLIENT_FAILED}), 400

    # NOTE: JellyfinServer.previews_readiness() self-warms the plugin
    # cache as its first step — no route-level warm needed here. See
    # /health-check and /health-check/apply below for paths where the
    # adapter doesn't self-warm (check_settings_health /
    # apply_recommended_settings / apply_flag_values).

    try:
        payload = live.previews_readiness()
    except NotImplementedError:
        return jsonify(
            {
                "ok": False,
                "error": f"{cfg.type.value.capitalize()} servers don't support the readiness check",
            }
        ), 400
    except Exception as exc:
        logger.warning("Readiness probe on {!r} raised: {}", cfg.name or cfg.id, exc)
        return jsonify({"ok": False, "error": str(exc)}), 200

    # Issue #237: tag dismissed checks so the frontend can move them
    # into an "All good → Dismissed" subsection. Raw audit state (ok,
    # severity) is preserved — the partition logic on the JS side is
    # what hides the row from the Recommended bucket. Critical checks
    # are NEVER hidden by a dismissal (the frontend's _partitionChecks
    # forces them back into mustFix), so a dismiss on a critical id is
    # a harmless no-op rather than a safety hole.
    dismissals = set(cast(dict, target).get("health_dismissals") or [])
    if dismissals:
        for section in payload.get("sections") or []:
            for check in section.get("checks") or []:
                if check.get("id") in dismissals:
                    check["dismissed"] = True

    return jsonify(payload)


def _toggle_health_dismissal(server_id: str, check_id: str, *, dismiss: bool) -> tuple[Any, int]:
    """Add or remove a check from the per-server health_dismissals list.

    Returns a (response_body, status_code) tuple. Read-modify-write of the
    matching media_servers entry runs under the settings lock
    (``_update_server_entry``). Idempotent: re-dismissing an already-dismissed check or
    un-dismissing an un-dismissed one is a 200 no-op.
    """

    def apply(entry: dict) -> None:
        current = list(entry.get("health_dismissals") or [])
        if dismiss:
            if check_id not in current:
                current.append(check_id)
        else:
            current = [c for c in current if c != check_id]
        entry["health_dismissals"] = current

    updated = _update_server_entry(server_id, apply)
    if updated is None:
        return {"ok": False, "error": SERVER_NOT_FOUND}, 404
    current = updated["health_dismissals"]
    return {"ok": True, "health_dismissals": current}, 200


@api.route("/servers/<server_id>/previews-readiness/dismiss", methods=["POST"])
@setup_or_auth_required
def dismiss_previews_readiness_check(server_id: str):
    """Hide a recommended-severity Setup Health check from the
    Recommended bucket, surfacing it under "All good → Dismissed".

    Body: ``{"check_id": "<id>"}``. The id matches what the GET
    handler returns as ``check["id"]`` (e.g.
    ``library_settings:FSEventLibraryUpdatesEnabled`` or
    ``vendor_extraction:5``).

    No server-side severity validation: critical checks always force
    back into the mustFix bucket on the frontend, so dismissing one is
    a harmless no-op rather than a safety hole. Issue #237.
    """
    from flask import request

    body = request.get_json(silent=True) or {}
    check_id = str(body.get("check_id") or "").strip()
    if not check_id:
        return jsonify({"ok": False, "error": "check_id is required"}), 400
    payload, status = _toggle_health_dismissal(server_id, check_id, dismiss=True)
    return jsonify(payload), status


@api.route("/servers/<server_id>/previews-readiness/undismiss", methods=["POST"])
@setup_or_auth_required
def undismiss_previews_readiness_check(server_id: str):
    """Inverse of :func:`dismiss_previews_readiness_check` — remove a
    check from the per-server ``health_dismissals`` list.

    Body: ``{"check_id": "<id>"}``. Idempotent.
    """
    from flask import request

    body = request.get_json(silent=True) or {}
    check_id = str(body.get("check_id") or "").strip()
    if not check_id:
        return jsonify({"ok": False, "error": "check_id is required"}), 400
    payload, status = _toggle_health_dismissal(server_id, check_id, dismiss=False)
    return jsonify(payload), status


@api.route("/servers/<server_id>/trickplay-fix-all", methods=["POST"])
@setup_or_auth_required
def jellyfin_trickplay_fix_all(server_id: str):
    """Auto-heal every Jellyfin readiness issue in one call.

    Body: ``{"install_plugin": bool}`` (default true). When true AND the
    plugin isn't installed, the flow installs + restarts Jellyfin before
    applying settings. When false, only the non-destructive steps
    (library flags + server TrickplayOptions geometry) run.

    Returns the same ``{"steps": [...], "ok": bool, "error": str}`` shape
    as ``install_plugin`` so the UI's step-list progress component can
    render both flows identically.
    """
    target, cfg, refused = _enabled_target(server_id)
    if refused is not None:
        return refused

    if cfg.type is not ServerType.JELLYFIN:
        return jsonify({"ok": False, "error": "trickplay-fix-all is Jellyfin-only"}), 400

    live = _instantiate_for_probe(cfg)
    if live is None or not hasattr(live, "trickplay_fix_all"):
        return jsonify({"ok": False, "error": "this Jellyfin client doesn't support fix-all"}), 400

    payload = request.get_json(silent=True) or {}
    install_plugin = bool(payload.get("install_plugin", True))

    try:
        result = live.trickplay_fix_all(install_plugin=install_plugin)
    except Exception as exc:
        logger.warning("Trickplay fix-all on {!r} raised: {}", cfg.name or cfg.id, exc)
        return jsonify({"ok": False, "error": str(exc)}), 200

    return jsonify(result)


@api.route("/servers/<server_id>/enabled", methods=["PATCH"])
@setup_or_auth_required
def set_server_enabled(server_id: str):
    """Toggle the saved server's enabled flag without a full PUT.

    Drives the on/off switch on the /servers page server cards.
    Body: ``{"enabled": bool}``.
    """
    payload = request.get_json(silent=True) or {}
    if "enabled" not in payload or not isinstance(payload["enabled"], bool):
        return jsonify({"error": "body must be {enabled: bool}"}), 400

    entry = _update_server_entry(server_id, lambda e: e.__setitem__("enabled", payload["enabled"]))
    if entry is None:
        return jsonify({"error": SERVER_NOT_FOUND}), 404
    logger.info("Server {!r} enabled={}", entry.get("name") or server_id, payload["enabled"])

    return jsonify({"server_id": server_id, "enabled": payload["enabled"]})


@api.route("/servers/<server_id>/vendor-extraction", methods=["POST"])
@setup_or_auth_required
def set_vendor_extraction(server_id: str):
    """Disable (or re-enable) the vendor's own scan-time preview generation.

    Drives the "Vendor-side preview generation" panel on the Edit
    Server modal. When this app handles preview generation, the
    vendor's own scanner-thumbnail step is wasted CPU. Body:
    ``{"scan_extraction": bool}``.

    Behaviour per vendor:
      * Plex: flips ``scannerThumbnailVideoFiles`` per library section.
      * Emby: flips ``Extract*ImagesDuringLibraryScan`` per library.
      * Jellyfin: flips ``ExtractTrickplayImagesDuringLibraryScan`` AND
        ``SaveTrickplayWithMedia`` per library. Always KEEPS
        ``EnableTrickplayImageExtraction = True`` (D38: that flag is
        destructive — Jellyfin deletes our published trickplay when
        it's False). This route does NOT touch the daily
        "Refresh Trickplay Images" scheduled task — that's clearable
        via ``POST /api/servers/<id>/scheduled-trickplay``, and the
        readiness card only exposes the disable button for Mode-A
        (Bridge plugin installed) configurations where the plugin
        handles registration. Mode-B configurations (no plugin) never
        see a disable button because clearing the task there silently
        breaks tile registration entirely.
    """
    request_body = request.get_json(silent=True) or {}
    if "scan_extraction" not in request_body or not isinstance(request_body["scan_extraction"], bool):
        return jsonify({"error": "body must be {scan_extraction: bool}"}), 400

    # Optional per-library scoping. Plex's previews-readiness panel emits
    # one row per library, each carrying ``library_ids: [section_key]``
    # so Disable buttons act on a single library at a time. Validate the
    # shape before passing through — both the type guard AND the empty-
    # list guard are load-bearing:
    #   - wrong types (int, dict) would bypass the server-side method's
    #     internal filter and apply server-wide (surprising scope
    #     blow-up).
    #   - an empty list is falsy at ``plex.py:349`` (``set(library_ids)
    #     if library_ids else None``), so ``set_vendor_extraction``
    #     interprets it as "every library" — the OPPOSITE of "no
    #     libraries". A client posting ``[]`` would mass-toggle every
    #     library when it meant the intent was "none of them". Reject
    #     here so the route's behaviour matches the obvious reading of
    #     the body shape.
    library_ids: list[str] | None = None
    raw_library_ids = request_body.get("library_ids")
    if raw_library_ids is not None:
        if not isinstance(raw_library_ids, list) or not all(isinstance(x, str) for x in raw_library_ids):
            return jsonify({"error": "library_ids must be a list of strings"}), 400
        if len(raw_library_ids) == 0:
            return jsonify(
                {
                    "error": (
                        "library_ids must be non-empty: omit the field entirely to apply server-wide. "
                        "An empty list is rejected because it would widen scope to every library."
                    )
                }
            ), 400
        library_ids = raw_library_ids

    target, cfg, refused = _enabled_target(server_id)
    if refused is not None:
        return refused

    live = _instantiate_for_probe(cfg)
    if live is None or not hasattr(live, "set_vendor_extraction"):
        return jsonify(
            {"error": f"{cfg.type.value.capitalize()} servers don't have a built-in preview setting to turn off"}
        ), 400

    try:
        kwargs: dict[str, Any] = {"scan_extraction": request_body["scan_extraction"]}
        if library_ids is not None:
            kwargs["library_ids"] = library_ids
        results = live.set_vendor_extraction(**kwargs)
    except Exception as exc:
        logger.warning(
            "Could not toggle vendor extraction on {!r}: {}",
            cfg.name or cfg.id,
            exc,
        )
        return jsonify({"ok": False, "error": str(exc)}), 200

    ok_count = sum(1 for v in results.values() if v == "ok")
    skipped_count = sum(1 for v in results.values() if v.startswith("skipped"))
    error_count = sum(1 for v in results.values() if v.startswith("error"))
    total = len(results)

    # Skipped libraries (Plex custom-agent sections, in particular) are
    # not errors per se, but for a TARGETED call they mean "the thing the
    # user just asked us to toggle did not actually toggle". Reporting
    # ok=true purely on the absence of errors would make the frontend
    # show a green "Setting updated" toast while the row stays unchanged
    # — exactly the silent-success symptom that was reported. When
    # library_ids was supplied, demand that every requested library
    # produced a real "ok" result; surface the per-library reason as the
    # error so the toast tells the user WHY (typically: custom-agent
    # library, toggle manually in Plex web UI). Server-wide calls keep
    # the lenient semantics: skipped custom-agent libraries co-existing
    # with successfully-toggled built-ins is still a partial success.
    response_error: str | None = None
    if library_ids is not None:
        requested = set(library_ids)
        fulfilled = {k for k, v in results.items() if v == "ok"}
        unfulfilled = sorted(requested - fulfilled)
        response_ok = error_count == 0 and not unfulfilled
        if unfulfilled:
            reasons = [results.get(key) or f"library {key} not found on server" for key in unfulfilled]
            response_error = "; ".join(reasons)
    else:
        response_ok = error_count == 0

    payload: dict[str, Any] = {
        "ok": response_ok,
        "results": results,
        "ok_count": ok_count,
        "skipped_count": skipped_count,
        "error_count": error_count,
        "total": total,
        "scan_extraction": request_body["scan_extraction"],
    }
    if response_error:
        payload["error"] = response_error
    return jsonify(payload)


def _plex_marker_target(server_id: str) -> tuple[ServerConfig | None, Any]:
    """The Plex server a Setup Health marker-setting fix may write, or the response refusing it.

    Returns:
        ``(config, None)`` for a Plex server that exists and is enabled, else ``(None, response)``.
    """
    _target, cfg, refused = _enabled_target(server_id)
    if refused is not None:
        return None, refused
    if cfg.type is not ServerType.PLEX:
        return None, (
            jsonify({"ok": False, "error": "This server isn't Plex. Marker settings only apply to Plex."}),
            400,
        )
    return cfg, None


@api.route("/servers/<server_id>/plex-library-markers", methods=["POST"])
@setup_or_auth_required
def turn_on_plex_library_markers(server_id: str):
    """Turn one library's own "Intro markers" and/or "Credits markers" setting back on (Setup Health's "Turn on").

    While one is off, Plex serves no marker of that type in the library — its own or ours — so no skip button shows.

    Body: ``{"library_id": str, "prefs": [str, ...]}``, ``prefs`` being one or both of
    ``enableIntroMarkerGeneration`` / ``enableCreditsMarkerGeneration``. Only a library in this server's Intro &
    Credits selection is accepted, and only that library's own settings are written. Returns ``{"ok": bool,
    "error": str}`` like the other readiness actions.
    """
    from ...markers.ownership import marker_libraries
    from ...servers.plex import LIBRARY_MARKER_DETECTION_PREFS

    body = request.get_json(silent=True) or {}
    library_id = body.get("library_id")
    prefs = body.get("prefs")
    allowed = sorted(LIBRARY_MARKER_DETECTION_PREFS.values())
    if not isinstance(library_id, str) or not library_id.strip():
        return jsonify({"ok": False, "error": "library_id must be a non-empty string"}), 400
    if not isinstance(prefs, list) or not prefs or not all(isinstance(p, str) and p in allowed for p in prefs):
        return jsonify({"ok": False, "error": f"prefs must be a non-empty list drawn from {allowed}"}), 400

    cfg, refused = _plex_marker_target(server_id)
    if refused is not None:
        return refused
    cfg = cast(ServerConfig, cfg)
    if library_id not in {str(lib.id) for lib in marker_libraries(cfg)}:
        return jsonify(
            {"ok": False, "error": f"library {library_id!r} isn't one Intro & Credits goes to on this server"}
        ), 400

    live = _instantiate_for_probe(cfg)
    if live is None or not hasattr(live, "turn_on_library_marker_detection"):
        return jsonify({"ok": False, "error": SERVER_CLIENT_FAILED}), 400
    try:
        error = live.turn_on_library_marker_detection(library_id, prefs)
    except Exception as exc:
        logger.warning("Turning on Plex library marker settings on {!r} raised: {}", cfg.name or cfg.id, exc)
        return jsonify({"ok": False, "error": str(exc)}), 200
    if error:
        return jsonify({"ok": False, "error": error}), 200
    return jsonify({"ok": True, "library_id": library_id, "prefs": list(dict.fromkeys(prefs))})


@api.route("/servers/<server_id>/plex-marker-detection", methods=["POST"])
@setup_or_auth_required
def set_plex_marker_detection_never(server_id: str):
    """Set Plex's server-wide intro and/or credits detection to Never (Setup Health's "Set server-wide to Never").

    Stops Plex's own detection in every library while every library keeps serving its skip markers — what turning a
    library's own setting off can't do, since that hides them.

    Body: ``{"types": ["intro", "credits"]}`` (one or both). Only for a Plex server with Intro & Credits on. Sends
    ``PUT /:/prefs?GenerateIntroMarkerBehavior=never&GenerateCreditsMarkerBehavior=never`` for the types given.
    Returns ``{"ok": bool, "error": str}`` like the other readiness actions.
    """
    from ...markers.ownership import marker_libraries
    from ...servers.plex import SERVER_MARKER_DETECTION_PREFS

    body = request.get_json(silent=True) or {}
    types = body.get("types")
    allowed = list(SERVER_MARKER_DETECTION_PREFS)
    if not isinstance(types, list) or not types or not all(isinstance(t, str) and t in allowed for t in types):
        return jsonify({"ok": False, "error": f"types must be a non-empty list drawn from {allowed}"}), 400

    cfg, refused = _plex_marker_target(server_id)
    if refused is not None:
        return refused
    cfg = cast(ServerConfig, cfg)
    if not marker_libraries(cfg):
        return jsonify({"ok": False, "error": "Intro & Credits is off for this server"}), 400

    live = _instantiate_for_probe(cfg)
    if live is None or not hasattr(live, "set_marker_detection_never"):
        return jsonify({"ok": False, "error": SERVER_CLIENT_FAILED}), 400
    try:
        error = live.set_marker_detection_never(types)
    except Exception as exc:
        logger.warning("Setting Plex's own marker detection to Never on {!r} raised: {}", cfg.name or cfg.id, exc)
        return jsonify({"ok": False, "error": str(exc)}), 200
    if error:
        return jsonify({"ok": False, "error": error}), 200
    return jsonify({"ok": True, "types": list(dict.fromkeys(types))})


@api.route("/servers/<server_id>/plex-loudness-analysis", methods=["POST"])
@setup_or_auth_required
def set_plex_loudness_analysis_never(server_id: str):
    """Set Plex's server-wide loudness analysis to Never (Setup Health's "Set to Never" on the Plex loudness row).

    Only for an enabled Plex server with selected loudness libraries and a currently ready local writer. Returns ``{"ok": bool, "error": str}`` like the other readiness actions.
    """
    from ...loudness.guard import loudness_capability
    from ...loudness.settings import load_server_loudness, loudness_libraries
    from ...utils import redact_secrets

    cfg, refused = _plex_marker_target(server_id)
    if refused is not None:
        return refused
    cfg = cast(ServerConfig, cfg)
    if not load_server_loudness(cfg).enabled:
        return jsonify({"ok": False, "error": "Loudness is off for this server"}), 400
    if not loudness_libraries(cfg):
        return jsonify(
            {
                "ok": False,
                "error": LOUDNESS_NO_LIBRARIES,
            }
        ), 409
    from ..settings_manager import get_settings_manager
    from .api_worker_groups import future_job_capacity

    if not future_job_capacity(get_settings_manager(), "loudness"):
        return jsonify(
            {
                "ok": False,
                "error": LOUDNESS_NO_CPU_GROUP,
            }
        ), 409
    live = _instantiate_for_probe(cfg)
    if live is None or not hasattr(live, "set_loudness_analysis_never"):
        return jsonify({"ok": False, "error": SERVER_CLIENT_FAILED}), 400
    # Setup Health may have been opened before a settings, mount or Plex change. Reuse the writer's current
    # capability check immediately before disabling the server-wide native fallback.
    try:
        report = loudness_capability(live, cfg)
    except Exception as exc:
        logger.debug("Loudness readiness probe failed for {} ({})", cfg.id, type(exc).__name__)
        return jsonify(
            {
                "ok": False,
                "error": LOUDNESS_CHECK_FAILED,
            }
        ), 409
    if not report.ready:
        return jsonify({"ok": False, "error": redact_secrets(report.message)}), 409
    try:
        error = live.set_loudness_analysis_never()
    except Exception as exc:
        logger.warning("Setting Plex's loudness analysis to Never on {!r} raised: {}", cfg.name or cfg.id, exc)
        return jsonify({"ok": False, "error": str(exc)}), 200
    return jsonify({"ok": not error, "error": error or ""}), 200


def _plex_voice_target(server_id: str, library_ids: list[str] | None = None):
    """Check a request to change Plex's own voice activity job; returns ``(live client, None)`` or ``(None, refusal)``.

    The refusals mirror the loudness fixes: voice on for the server, libraries chosen (and ``library_ids`` among
    them), a CPU worker group, and a writer that is ready right now.
    """
    from ...utils import redact_secrets
    from ...voice import guard
    from ...voice.settings import load_server_voice, voice_libraries
    from ..settings_manager import get_settings_manager
    from .api_worker_groups import future_job_capacity

    cfg, refused = _plex_marker_target(server_id)
    if refused is not None:
        return None, refused
    cfg = cast(ServerConfig, cfg)
    if not load_server_voice(cfg).enabled:
        return None, (jsonify({"ok": False, "error": "Voice activity is off for this server"}), 400)
    selected = voice_libraries(cfg)
    if not selected:
        return None, (jsonify({"ok": False, "error": VOICE_NO_LIBRARIES}), 409)
    if library_ids is not None and not set(library_ids) <= {str(lib.id) for lib in selected}:
        return None, (
            jsonify({"ok": False, "error": "library_ids must be libraries this app's voice activity uses"}),
            400,
        )
    if not future_job_capacity(get_settings_manager(), "voice"):
        return None, (jsonify({"ok": False, "error": VOICE_NO_CPU_GROUP}), 409)
    live = _instantiate_for_probe(cfg)
    if live is None or not hasattr(live, "set_voice_activity_never"):
        return None, (jsonify({"ok": False, "error": SERVER_CLIENT_FAILED}), 400)
    # Setup Health may have been opened before a settings, mount or Plex change: check the writer again now.
    try:
        report = guard.voice_capability(live, cfg)
    except Exception as exc:
        logger.debug("Voice activity readiness probe failed for {} ({})", cfg.id, type(exc).__name__)
        return None, (jsonify({"ok": False, "error": VOICE_CHECK_FAILED}), 409)
    if not report.ready:
        return None, (jsonify({"ok": False, "error": redact_secrets(report.message)}), 409)
    return live, None


@api.route("/servers/<server_id>/plex-voice-activity", methods=["POST"])
@setup_or_auth_required
def set_plex_voice_activity_never(server_id: str):
    """Set Plex's server-wide voice activity detection to Never (Setup Health's "Set to Never" on the voice row).

    Same guards as :func:`set_plex_loudness_analysis_never`. Returns ``{"ok": bool, "error": str}``.
    """
    from ...utils import redact_secrets

    live, refused = _plex_voice_target(server_id)
    if refused is not None:
        return refused
    try:
        error = live.set_voice_activity_never()
    except Exception as exc:
        logger.warning("Setting Plex's voice activity to Never on {!r} raised: {}", server_id, redact_secrets(str(exc)))
        return jsonify({"ok": False, "error": redact_secrets(str(exc))}), 200
    return jsonify({"ok": not error, "error": error or ""}), 200


@api.route("/servers/<server_id>/plex-voice-library-activity", methods=["POST"])
@setup_or_auth_required
def set_plex_voice_library_activity_off(server_id: str):
    """Turn Plex's per-library voice activity off in this app's voice libraries (Setup Health's fix).

    Body: ``{"library_ids": [...]}``, each one of the server's selected voice libraries. Same guards as
    :func:`set_plex_loudness_library_analysis_off`. Returns ``{"ok": bool, "error": str}``.
    """
    from ...utils import redact_secrets

    body = request.get_json(silent=True) or {}
    library_ids = body.get("library_ids")
    if (
        not isinstance(library_ids, list)
        or not library_ids
        or not all(isinstance(i, str) and i.strip() for i in library_ids)
    ):
        return jsonify({"ok": False, "error": "library_ids must be a non-empty list of library ids"}), 400
    live, refused = _plex_voice_target(server_id, library_ids)
    if refused is not None:
        return refused
    try:
        error = live.set_library_voice_activity_off(library_ids)
    except Exception as exc:
        logger.warning(
            "Turning off Plex's voice activity per library on {!r} raised: {}", server_id, redact_secrets(str(exc))
        )
        return jsonify({"ok": False, "error": redact_secrets(str(exc))}), 200
    return jsonify({"ok": not error, "error": error or ""}), 200


@api.route("/servers/<server_id>/plex-scheduled-jobs", methods=["POST"])
@setup_or_auth_required
def set_plex_scheduled_jobs(server_id: str):
    """Set Plex's scheduled jobs so new previews show without waiting for its maintenance window.

    The values are worked out here from Plex's current settings, never taken from the request. Returns
    ``{"ok": bool, "error": str}`` like the other readiness actions.
    """
    from ...servers import plex_scheduled_jobs

    cfg, refused = _plex_marker_target(server_id)
    if refused is not None:
        return refused
    cfg = cast(ServerConfig, cfg)
    live = _instantiate_for_probe(cfg)
    if live is None or not hasattr(live, "set_jobs_for_previews"):
        return jsonify({"ok": False, "error": SERVER_CLIENT_FAILED}), 400
    try:
        prefs = plex_scheduled_jobs.wanted_prefs(live, cfg)
        if not prefs:
            return jsonify({"ok": False, "error": "No Plex jobs are waiting on a maintenance window"}), 409
        error = live.set_jobs_for_previews(prefs)
    except Exception as exc:
        logger.warning("Setting Plex's scheduled jobs on {!r} raised: {}", cfg.name or cfg.id, exc)
        return jsonify({"ok": False, "error": str(exc)}), 200
    plex_scheduled_jobs.invalidate(live.id)
    return jsonify({"ok": not error, "error": error or ""}), 200


@api.route("/servers/<server_id>/scheduled-trickplay", methods=["POST"])
@setup_or_auth_required
def set_scheduled_trickplay(server_id: str):
    """Toggle the Emby/Jellyfin scheduled trickplay task.

    Body: ``{"enabled": bool}``.

    ``enabled=False`` clears every trigger so the task only fires on
    manual invocation. ``enabled=True`` restores the vendor default
    (one Daily trigger at 03:00) so a user who flip-flops doesn't end
    up with a permanently-armed-but-no-trigger task. Returns 200 with
    ``{"ok": bool, "error": str}`` — the readiness card's standard
    failure-surfacing pattern.
    """
    payload = request.get_json(silent=True) or {}
    if "enabled" not in payload or not isinstance(payload["enabled"], bool):
        return jsonify({"error": "body must be {enabled: bool}"}), 400

    target, cfg, refused = _enabled_target(server_id)
    if refused is not None:
        return refused

    live = _instantiate_for_probe(cfg)
    if live is None or not hasattr(live, "set_scheduled_trickplay_triggers"):
        return jsonify({"error": f"{cfg.type.value.capitalize()} servers don't have a scheduled trickplay task"}), 400

    try:
        result = live.set_scheduled_trickplay_triggers(enabled=bool(payload["enabled"]))
    except Exception as exc:
        logger.warning(
            "Could not toggle scheduled trickplay task on {!r}: {}",
            cfg.name or cfg.id,
            exc,
        )
        return jsonify({"ok": False, "error": str(exc)}), 200

    return jsonify({"ok": bool(result.get("ok")), "error": result.get("error") or None}), 200


@api.route("/servers/<server_id>/vendor-extraction/status", methods=["GET"])
@setup_or_auth_required
def get_vendor_extraction_status(server_id: str):
    """Per-library count of vendor-side preview generation state.

    Returns ``{extracting_count, stopped_count, skipped_count, total}``
    so the Edit Server modal can render a single state-appropriate CTA
    (Disable when libraries are still generating; Re-enable when all are
    already stopped) instead of always showing both buttons.
    """
    target, cfg, refused = _enabled_target(server_id)
    if refused is not None:
        return refused

    live = _instantiate_for_probe(cfg)
    if live is None:
        return jsonify({"error": SERVER_CLIENT_FAILED}), 500

    try:
        status = live.get_vendor_extraction_status()
    except Exception as exc:
        logger.warning(
            "Vendor-extraction status probe failed for {!r}: {}: {}",
            cfg.name or server_id,
            type(exc).__name__,
            exc,
        )
        return jsonify({"error": str(exc)}), 502

    payload = dict(status)
    payload["vendor"] = cfg.type.value
    return jsonify(payload)


@api.route("/servers/<server_id>/health-check", methods=["GET"])
@setup_or_auth_required
def get_server_health_check(server_id: str):
    """Generic per-server settings audit.

    Replaces the Jellyfin-specific ``trickplay-status`` endpoint
    over time — same shape, all vendors. Returns:

    .. code-block:: json

        {
          "issues": [
            {
              "library_id": "...", "library_name": "Movies",
              "flag": "EnableRealtimeMonitor", "label": "Auto-detect new files",
              "current": false, "recommended": true,
              "severity": "recommended", "fixable": true,
              "rationale": "Without this, ..."
            },
            ...
          ],
          "issue_count": <int>, "fixable_count": <int>,
          "vendor": "jellyfin"
        }

    Empty ``issues`` means "all good — render the green checkmark".
    Vendors that don't yet implement ``check_settings_health`` return
    an empty list (the default in :class:`MediaServer`).
    """
    target, cfg, refused = _enabled_target(server_id)
    if refused is not None:
        return refused

    live = _instantiate_for_probe(cfg)
    if live is None:
        return jsonify({"error": SERVER_CLIENT_FAILED}), 500

    # Warm the plugin cache BEFORE check_settings_health on Jellyfin.
    # Fresh JellyfinServer instance → cold cache → _recommended_settings
    # defaults to "plugin absent" → recommends scan-extraction=True →
    # sees current state False (Mode A) → falsely reports 2 issues.
    # Symptom: server-card health pill shows "2 issues" when the Edit
    # modal shows all-green. Same bug class as /health-check/apply.
    if cfg.type is ServerType.JELLYFIN and hasattr(live, "check_plugin_installed"):
        try:
            live.check_plugin_installed()
        except Exception as exc:
            logger.debug("Plugin cache warm on health-check failed for {!r}: {}", cfg.name, exc)

    try:
        issues = live.check_settings_health()
    except Exception as exc:
        logger.warning(
            "Health check failed for server {!r}: {}: {}",
            cfg.name or server_id,
            type(exc).__name__,
            exc,
        )
        return jsonify({"error": str(exc)}), 502

    payload = [
        {
            "library_id": i.library_id,
            "library_name": i.library_name,
            "flag": i.flag,
            "label": i.label,
            "rationale": i.rationale,
            "current": i.current,
            "recommended": i.recommended,
            "severity": i.severity,
            "fixable": i.fixable,
        }
        for i in issues
    ]
    return jsonify(
        {
            "vendor": cfg.type.value,
            "issues": payload,
            "issue_count": len(payload),
            "fixable_count": sum(1 for i in payload if i["fixable"]),
        }
    )


@api.route("/servers/<server_id>/health-check/apply", methods=["POST"])
@setup_or_auth_required
def apply_server_health_fixes(server_id: str):
    """Apply settings to one or more flags.

    Accepts three body shapes (all backwards-compatible):

    * ``{}`` — legacy: fix every issue at its recommended value.
    * ``{"flags": ["EnableRealtimeMonitor", ...]}`` — legacy: restrict
      to specific flags; still uses the recommended value per flag.
    * ``{"set": [{"flag": "...", "value": true|false,
                  "library_ids": [...] | null}]}`` — NEW: set each
      flag to the explicit value. Supports flipping a flag AWAY from
      its recommended state (per-check disable toggles on the
      Previews readiness card).

    Returns ``{"ok": bool, "results": {"<lib_id>:<flag>": "ok"|...}}``.
    """
    target, cfg, refused = _enabled_target(server_id)
    if refused is not None:
        return refused

    live = _instantiate_for_probe(cfg)
    if live is None:
        return jsonify({"error": SERVER_CLIENT_FAILED}), 500

    body = request.get_json(silent=True) or {}
    if not isinstance(body, dict):
        return jsonify({"error": "request body must be a JSON object"}), 400

    set_rows = body.get("set")
    flags = body.get("flags")

    if set_rows is not None and not isinstance(set_rows, list):
        return jsonify({"error": "set must be a list of {flag, value, library_ids?} objects"}), 400
    if flags is not None and not isinstance(flags, list):
        return jsonify({"error": "flags must be a list of strings"}), 400

    # Warm the plugin cache BEFORE apply on Jellyfin. Fresh
    # JellyfinServer instance → cold cache → recommendations default
    # to "plugin absent" → wrong apply target. Same bug class across
    # all three Jellyfin health paths (readiness, health-check,
    # health-check/apply).
    if cfg.type is ServerType.JELLYFIN and hasattr(live, "check_plugin_installed"):
        try:
            live.check_plugin_installed()
        except Exception as exc:
            logger.debug("Plugin cache warm on apply failed for {!r}: {}", cfg.name, exc)

    try:
        if set_rows is not None:
            # NEW explicit-value schema. Validate each row carries a
            # non-empty flag name and an explicit value — protects
            # apply_flag_values from malformed input.
            normalised: list[dict[str, Any]] = []
            for idx, row in enumerate(set_rows):
                if not isinstance(row, dict):
                    return jsonify({"error": f"set[{idx}] must be an object"}), 400
                flag = str(row.get("flag") or "").strip()
                if not flag:
                    return jsonify({"error": f"set[{idx}] requires a non-empty 'flag'"}), 400
                if "value" not in row:
                    return jsonify({"error": f"set[{idx}] requires an explicit 'value'"}), 400
                lib_ids = row.get("library_ids")
                if lib_ids is not None and not isinstance(lib_ids, list):
                    return jsonify({"error": f"set[{idx}].library_ids must be a list or null"}), 400
                normalised.append({"flag": flag, "value": row["value"], "library_ids": lib_ids})
            # Server-side enforcement of the destructive-toggle
            # typed-confirm guardrail. The UI modal is UX gloss — a
            # curl/bookmarklet/XHR replay that skips it MUST still
            # carry the phrase in the body or this route 400s. See
            # MediaServer.destructive_confirm_phrase for the contract.
            confirm_map = body.get("confirm") or {}
            if not isinstance(confirm_map, dict):
                return jsonify({"error": "confirm must be an object keyed by flag name"}), 400
            for row in normalised:
                required = live.destructive_confirm_phrase(row["flag"], row["value"])
                if required is not None:
                    supplied = str(confirm_map.get(row["flag"]) or "").strip()
                    if supplied != required:
                        logger.warning(
                            "Destructive apply rejected on {!r}: flag={!r} value={!r} requires confirm={!r}, got={!r}",
                            cfg.name or cfg.id,
                            row["flag"],
                            row["value"],
                            required,
                            supplied or "<missing>",
                        )
                        return jsonify(
                            {
                                "error": (
                                    f"Setting {row['flag']!r} to {row['value']!r} deletes previews, so it needs "
                                    "a typed confirmation. "
                                    f'Send {{"confirm": {{{row["flag"]!r}: <phrase>}}}} '
                                    "in the request body. The phrase is in actions.disable.confirm.phrase of "
                                    "the server's previews-readiness response."
                                )
                            }
                        ), 400
            if not hasattr(live, "apply_flag_values"):
                return jsonify(
                    {"error": f"{cfg.type.value.capitalize()} servers don't support setting these values"}
                ), 400
            results = live.apply_flag_values(normalised)
        else:
            results = live.apply_recommended_settings(flags=flags)
    except NotImplementedError as exc:
        return jsonify({"ok": False, "error": str(exc)}), 400
    except Exception as exc:
        logger.warning(
            "Health-check apply failed for server {!r}: {}: {}",
            cfg.name or server_id,
            type(exc).__name__,
            exc,
        )
        return jsonify({"ok": False, "error": str(exc)}), 502

    all_ok = all(v == "ok" for v in results.values()) if results else True
    return jsonify({"ok": all_ok, "results": results})


@api.route("/servers/<server_id>/output-status", methods=["GET"])
@setup_or_auth_required
def get_output_status(server_id: str):
    """Report whether output files exist for a given canonical path on this server.

    Diagnostic endpoint used by the multi-server BIF viewer + by users who
    want to verify "did the publisher actually write something for this
    file?" without shelling into the container.

    Query params:
        path: Absolute local file path. Required.

    Returns:
        ``{server_id, server_type, adapter, paths, exists, missing_paths}``.
        ``exists`` is True only when *every* path the adapter would write
        is present on disk; ``missing_paths`` lists any that aren't.
        Multi-file formats like Jellyfin trickplay therefore correctly
        report ``exists=False`` until the manifest *and* the sheets are
        all there.
    """
    from pathlib import Path as _Path

    from ...processing.multi_server import _adapter_for_server
    from ...utils import sanitize_path

    raw_path = (request.args.get("path") or "").strip()
    if not raw_path:
        return jsonify({"error": "path query parameter required"}), 400
    canonical_path = sanitize_path(raw_path)

    target, cfg, refused = _enabled_target(server_id)
    if refused is not None:
        return refused

    adapter = _adapter_for_server(cfg)
    if adapter is None:
        return jsonify({"error": f"no adapter wired for server type {cfg.type.value}"}), 400

    # Output paths are local. Only off-media Jellyfin requires an item ID.
    from ...output import BifBundle

    bundle = BifBundle(
        canonical_path=canonical_path,
        frame_dir=_Path("."),  # unused — only canonical_path is read
        bif_path=None,
        frame_interval=resolve_frame_interval(cfg.output),
        width=int((cfg.output or {}).get("width") or 320),
        height=180,
        frame_count=0,
    )
    item_id = request.args.get("item_id") or None

    try:
        paths = adapter.compute_output_paths(bundle, server=None, item_id=item_id)
    except ValueError as exc:
        # Adapter rejected — typically means item_id was missing for
        # an adapter that requires it. Surface the reason in the
        # response shape so the UI can prompt the user.
        return jsonify(
            {
                "server_id": server_id,
                "server_type": cfg.type.value,
                "adapter": adapter.name,
                "paths": [],
                "exists": False,
                "missing_paths": [],
                "needs_item_id": "item_id" in str(exc).lower(),
                "message": str(exc),
            }
        )
    except Exception as exc:
        return jsonify({"error": f"Couldn't work out where previews are saved: {exc}"}), 400

    str_paths = [str(p) for p in paths]
    missing = [str(p) for p in paths if not p.exists()]
    # Jellyfin manifests reference a sibling directory of tile sheets that
    # also must exist; check the convention.
    if cfg.type is ServerType.JELLYFIN and paths:
        sheets_dir = paths[0].with_suffix("")
        if not sheets_dir.exists():
            missing.append(str(sheets_dir))
        else:
            # Surface that the directory exists for callers who want it.
            str_paths.append(str(sheets_dir) + "/")

    return jsonify(
        {
            "server_id": server_id,
            "server_type": cfg.type.value,
            "adapter": adapter.name,
            "paths": str_paths,
            "exists": len(missing) == 0 and bool(paths),
            "missing_paths": missing,
        }
    )


@api.route("/servers/<server_id>/plex-loudness-library-analysis", methods=["POST"])
@setup_or_auth_required
def set_plex_loudness_library_analysis_off(server_id: str):
    """Turn Plex's per-library loudness analysis off in this app's loudness libraries (Setup Health's fix).

    Body: ``{"library_ids": [...]}``, each one of the server's selected loudness libraries. Same guards as
    :func:`set_plex_loudness_analysis_never`. Returns ``{"ok": bool, "error": str}``.
    """
    from ...loudness.guard import loudness_capability
    from ...loudness.settings import load_server_loudness, loudness_libraries
    from ...utils import redact_secrets

    body = request.get_json(silent=True) or {}
    library_ids = body.get("library_ids")
    if (
        not isinstance(library_ids, list)
        or not library_ids
        or not all(isinstance(i, str) and i.strip() for i in library_ids)
    ):
        return jsonify({"ok": False, "error": "library_ids must be a non-empty list of library ids"}), 400

    cfg, refused = _plex_marker_target(server_id)
    if refused is not None:
        return refused
    cfg = cast(ServerConfig, cfg)
    if not load_server_loudness(cfg).enabled:
        return jsonify({"ok": False, "error": "Loudness is off for this server"}), 400
    selected = loudness_libraries(cfg)
    if not selected:
        return jsonify(
            {
                "ok": False,
                "error": LOUDNESS_NO_LIBRARIES,
            }
        ), 409
    if not set(library_ids) <= {str(lib.id) for lib in selected}:
        return jsonify({"ok": False, "error": "library_ids must be libraries this app's loudness analysis uses"}), 400
    from ..settings_manager import get_settings_manager
    from .api_worker_groups import future_job_capacity

    if not future_job_capacity(get_settings_manager(), "loudness"):
        return jsonify(
            {
                "ok": False,
                "error": LOUDNESS_NO_CPU_GROUP,
            }
        ), 409
    live = _instantiate_for_probe(cfg)
    if live is None or not hasattr(live, "set_library_loudness_analysis_off"):
        return jsonify({"ok": False, "error": SERVER_CLIENT_FAILED}), 400
    try:
        report = loudness_capability(live, cfg)
    except Exception as exc:
        logger.debug("Loudness readiness probe failed for {} ({})", cfg.id, type(exc).__name__)
        return jsonify(
            {
                "ok": False,
                "error": LOUDNESS_CHECK_FAILED,
            }
        ), 409
    if not report.ready:
        return jsonify({"ok": False, "error": redact_secrets(report.message)}), 409
    try:
        error = live.set_library_loudness_analysis_off(library_ids)
    except Exception as exc:
        logger.warning("Turning off Plex's loudness analysis per library on {!r} raised: {}", cfg.name or cfg.id, exc)
        return jsonify({"ok": False, "error": redact_secrets(str(exc))}), 200
    return jsonify({"ok": not error, "error": error or ""}), 200
