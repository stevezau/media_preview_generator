"""Intro & Credits API."""

from __future__ import annotations

import os
import re
from collections.abc import Callable
from dataclasses import dataclass
from typing import Any, cast

from flask import jsonify, request
from loguru import logger

from ...scan_filters import FILTER_CONFIG_KEYS, normalize_scan_filter_config, pick_filter_config
from ..auth import api_token_required
from ..jobs import PRIORITY_FROM_LABEL, PRIORITY_LABELS, PRIORITY_LOW
from . import api
from ._helpers import (
    MEDIA_ROOT,
    PATH_NOT_IN_LIBRARY,
    PATH_OUTSIDE_MEDIA_ROOT,
    SERVER_NOT_FOUND,
    _param_to_bool,
    _safe_resolve_within,
)
from .api_bif import _validate_path_under_any_server
from .api_jobs import _check_servers_answer, _config_unwritable_response

FILE_NOT_CHECKED = "Intro & Credits hasn't checked this file yet. Click Check Intro & Credits now first."
FILE_CHANGED_SINCE_CHECK = "This file changed on disk since Intro & Credits checked it. Check it again first."
_ONLINE_SOURCE_IDS = ("theintrodb", "introdb", "skipdb")
_AUTH_SECRET_KEYS = ("token", "api_key", "password", "access_token")
_MASK = "****"
# Item ids go into the media server's URL path: bare Plex rating keys, Jellyfin/Emby GUIDs (with or without dashes) or
# Emby's numeric ids. Anything else is refused before the server is asked. ASCII only: ``\d`` would also take other
# scripts' digits.
_PLEX_ITEM_ID_RE = re.compile(r"[0-9]+")
_EMBYISH_ITEM_ID_RE = re.compile(r"[0-9a-fA-F][0-9a-fA-F-]{0,35}|[0-9]+")


def _parse_job_priority(raw: object) -> int | None:
    """A priority from 1/2/3 or high/normal/low; None when it is anything else (bools included)."""
    if isinstance(raw, bool):
        return None
    if isinstance(raw, int):
        return raw if raw in PRIORITY_LABELS else None
    if isinstance(raw, str):
        return PRIORITY_FROM_LABEL.get(raw.strip().lower())
    return None


def job_title(label: str, library_name: str | None, libraries: list, resolved_paths: list) -> str:
    """A started job's title: the one sent, else ``<label>: N files``, ``<label>: N libraries`` or all libraries."""
    if (library_name or "").strip():
        return cast(str, library_name).strip()
    if resolved_paths:
        count = len(resolved_paths)
        return f"{label}: {count} file{'' if count == 1 else 's'}"
    if libraries:
        count = len(libraries)
        return f"{label}: {count} librar{'y' if count == 1 else 'ies'}"
    return f"{label}: all libraries"


def _optional_json_object() -> tuple[dict | None, tuple | None]:
    """Read a request body that may be empty: ``({}, None)`` when empty, else the JSON object.

    Returns:
        ``(data, None)``, or ``(None, error_response)`` for a body that isn't a JSON object.
    """
    data = request.get_json(silent=True)
    if data is None:
        # get_json answers None both for no body and for a body it can't read (no JSON content type, a trailing
        # comma); only an empty body means "no options".
        if request.content_length or request.get_data(cache=True):
            return None, (jsonify({"error": "The request body must be JSON"}), 400)
        return {}, None
    if not isinstance(data, dict):
        return None, (jsonify({"error": "The request body must be a JSON object"}), 400)
    return data, None


def parse_job_request():
    """Read a "start a job" body: ``libraries`` or ``file_paths``, ``priority`` and ``library_name``.

    Returns:
        ``((libraries, resolved_paths, priority, library_name, data), None)``, or ``(None, response)`` for an invalid
        body or an unwritable config directory.
    """
    blocked = _config_unwritable_response()
    if blocked is not None:
        return None, blocked
    data, bad_body = _optional_json_object()
    if bad_body is not None:
        return None, bad_body
    libraries = data.get("libraries") or []
    file_paths = data.get("file_paths") or []
    if not isinstance(libraries, list) or not all(
        isinstance(x, dict) and str(x.get("server_id") or "").strip() and str(x.get("library_id") or "").strip()
        for x in libraries
    ):
        return None, (jsonify({"error": "libraries must be a list of {server_id, library_id}"}), 400)
    if not isinstance(file_paths, list) or not all(isinstance(p, str) and p.strip() for p in file_paths):
        return None, (jsonify({"error": "file_paths must be a list of paths"}), 400)
    if libraries and file_paths:
        return None, (jsonify({"error": "Choose libraries or file_paths, not both"}), 400)
    priority = _parse_job_priority(data["priority"]) if "priority" in data else PRIORITY_LOW
    if priority is None:
        return None, (jsonify({"error": "priority must be 1, 2, 3, high, normal or low"}), 400)
    library_name = data.get("library_name")
    if library_name is not None and not isinstance(library_name, str):
        return None, (jsonify({"error": "library_name must be a string"}), 400)
    resolved_paths = []
    for raw in file_paths:
        resolved = _safe_resolve_within(raw.strip(), MEDIA_ROOT)
        if resolved is None:
            return None, (jsonify({"error": f"{PATH_OUTSIDE_MEDIA_ROOT} ({raw.strip()})"}), 400)
        resolved_paths.append(resolved)
    libraries = [{"server_id": str(x["server_id"]), "library_id": str(x["library_id"])} for x in libraries]
    return (libraries, resolved_paths, priority, library_name, data), None


def parse_scan_filters(data: dict) -> tuple[dict | None, Any]:
    """Read the optional ``scan_filters`` object of a "start a job" body.

    Returns:
        ``(filters, None)`` with the validated filter keys (empty when none were sent), or ``(None, response)`` for
        an invalid object.
    """
    raw = data.get("scan_filters")
    if raw is None:
        return {}, None
    if not isinstance(raw, dict):
        return None, (jsonify({"error": "scan_filters must be an object"}), 400)
    unknown = sorted(set(raw) - FILTER_CONFIG_KEYS)
    if unknown:
        return None, (jsonify({"error": f"Unknown scan_filters keys: {', '.join(unknown)}"}), 400)
    try:
        return pick_filter_config(normalize_scan_filter_config(raw, full_scan=True)), None
    except ValueError as exc:
        return None, (jsonify({"error": str(exc)}), 400)


@api.route("/markers/jobs", methods=["POST"])
@api_token_required
def create_marker_job():
    """Start an Intro & Credits job for chosen libraries, chosen files, or every library with markers turned on.

    Body: ``libraries`` (``[{"server_id", "library_id"}]``) or ``file_paths`` (files or folders inside
    ``MEDIA_ROOT``) — neither means every library Intro & Credits goes to; ``priority`` (1-3 or high/normal/low,
    default low); ``force`` (re-detect files already done); ``redo_older`` (read again only the answers an
    earlier version made); ``library_name`` (job title); ``scan_filters`` (added
    date, seasons, release year: which library files to list).

    Returns:
        201 with the job, 400 for an invalid body, 503 when the config directory isn't writable.
    """
    from ...markers.triggers import create_intro_credits_job

    parsed, error = parse_job_request()
    if error is not None:
        return error
    libraries, resolved_paths, priority, library_name, data = parsed
    scan_filters, bad_filters = parse_scan_filters(data)
    if bad_filters is not None:
        return bad_filters
    job = create_intro_credits_job(
        library_name=job_title("Intro & Credits", library_name, libraries, resolved_paths),
        priority=priority,
        source="manual",
        libraries=libraries,
        file_paths=resolved_paths,
        force=_param_to_bool(data.get("force"), False),
        redo_older=_param_to_bool(data.get("redo_older"), False),
        scan_filters=scan_filters,
    )
    return jsonify(job.to_dict()), 201


@api.route("/markers/reconcile", methods=["POST"])
@api_token_required
def marker_reconcile():
    """Queue Intro & Credits · Check servers now: read back what servers show and publish again where they changed.

    Body (optional): ``priority`` (1-3 or high/normal/low, default low).

    Returns:
        202 with ``{"job_id", "already_queued"}`` (a new job, or the one already queued or running, whatever priority
        was asked for; ``"paused": true`` when that one is paused); 200 with ``{"job_id": null, "reason"}`` when
        Intro & Credits is off on every server; 400 for an invalid body; 503 when the config directory isn't writable.
    """
    from ...markers.reconcile import run_markers_reconcile

    blocked = _config_unwritable_response()
    if blocked is not None:
        return blocked
    data, bad_body = _optional_json_object()
    if bad_body is not None:
        return bad_body
    priority = _parse_job_priority(data["priority"]) if "priority" in data else PRIORITY_LOW
    if priority is None:
        return jsonify({"error": "priority must be 1, 2, 3, high, normal or low"}), 400
    return _check_servers_answer(run_markers_reconcile(priority=priority))


def _registry(*, timeout_s: int | None = None) -> Any:
    """The configured servers.

    Args:
        timeout_s: Cap every server's request timeout at this many seconds. The editor's publish runs inside a web
            request, so it shortens the transport instead of inheriting the 30 s a job can afford; a
            server already configured below the cap keeps its own value.

    Returns:
        A ``ServerRegistry``.
    """
    from ...servers import ServerRegistry
    from ..settings_manager import get_settings_manager

    entries = list(get_settings_manager().get("media_servers") or [])
    if timeout_s is not None:
        entries = [{**entry, "timeout": _capped_timeout(entry.get("timeout"), timeout_s)} for entry in entries]
    return ServerRegistry.from_settings(entries)


def _capped_timeout(stored: object, cap: int) -> int:
    """``stored`` seconds, never above ``cap``; the cap alone when settings.json holds something that isn't a number."""
    try:
        return min(int(cast(Any, stored) or 30), cap)
    except (TypeError, ValueError):
        return cap


def _without_secrets(value: Any, registry: Any) -> Any:
    """``value`` with every configured server credential replaced by ``****`` (error text can echo a request)."""
    secrets = sorted(
        {
            str(cfg.auth.get(key))
            for cfg in registry.configs()
            for key in _AUTH_SECRET_KEYS
            if isinstance(cfg.auth, dict) and cfg.auth.get(key)
        },
        key=len,
        reverse=True,
    )

    def scrub(v: Any) -> Any:
        if isinstance(v, str):
            for secret in secrets:
                v = v.replace(secret, _MASK)
            return v
        if isinstance(v, dict):
            return {k: scrub(x) for k, x in v.items()}
        if isinstance(v, list | tuple):
            return [scrub(x) for x in v]
        return v

    return scrub(value) if secrets else value


def _library_roots(registry: Any) -> list[str]:
    """Local folders of every library on every enabled server, whatever the library's preview opt-in."""
    from ...servers.ownership import apply_path_mappings

    roots: list[str] = []
    for cfg in registry.configs():
        if not cfg.enabled:
            continue
        for lib in cfg.libraries:
            for remote in lib.remote_paths:
                if (remote or "").strip():
                    roots.extend(r for r in apply_path_mappings(remote, cfg.path_mappings or []) if (r or "").strip())
    return roots


def _library_file(path: object, registry: Any) -> str | None:
    """A file inside a server library (and the media root), normalised; None for anything else."""
    if not isinstance(path, str) or not path.strip():
        return None
    safe = _validate_path_under_any_server(path, _library_roots(registry))
    if safe is None or not os.path.isfile(safe) or _safe_resolve_within(safe, MEDIA_ROOT) is None:
        return None
    return safe


def _server_off_response(cfg: Any) -> tuple[Any, int]:
    message = f"{cfg.name or 'This server'} is disabled. Re-enable it on the Servers page first."
    return jsonify({"ok": False, "error": message}), 409


@api.route("/markers/servers/<server_id>/status", methods=["GET"])
@api_token_required
def marker_server_status(server_id: str):
    """Intro & Credits status for a server's Edit dialog.

    Query: ``refresh=1`` drops this server's cached answer first — the Plex marker agent's "Check again" button,
    where the point is to ask the agent again rather than read a few-seconds-old answer.

    Returns:
        200 with ``markers.inspect.server_status_payload`` (capability checked as if Intro & Credits were on, state
        ``unknown`` when the check failed; a server turned off on the Servers page isn't contacted), 404 for an unknown
        server, 500 with a JSON error when the status can't be built.
    """
    from ...markers import inspect

    registry = _registry()
    cfg = registry.get_config(server_id)
    if cfg is None:
        return jsonify({"error": SERVER_NOT_FOUND}), 404
    if _param_to_bool(request.args.get("refresh"), False):
        inspect.forget_capability(server_id)
    try:
        payload = inspect.server_status_payload(registry.get(server_id), cfg)
    except Exception as exc:
        logger.warning("Intro & Credits status for {} failed: {}", cfg.name, type(exc).__name__)
        return jsonify({"error": "Couldn't check this server's Intro & Credits status"}), 500
    return jsonify(_without_secrets(payload, registry))


@api.route("/markers/sources/usage", methods=["GET"])
@api_token_required
def marker_source_usage():
    """Today's (UTC) lookups per online source; TheIntroDB's limit and remaining come from its response headers.

    Returns:
        200 with ``{source_id: {"day", "used", "limit", "remaining", "has_key", "low_priority_exhausted",
        "resets_at"}}`` plus ``sharing``: ``{"sent_today", "waiting", "already_there"}`` counts of what this app shares
        with TheIntroDB. ``low_priority_exhausted`` is true once a backfill (LOW priority) lookup would be refused
        right now; ``resets_at`` is always the daily budget's day boundary in the user's words, never the source's
        own (untrustworthy) reset header. The TheIntroDB key itself is never returned, only whether one is stored.
    """
    from ...markers.settings import get_global_settings
    from ...markers.sources.ratelimit import RESET_TIME_LABEL, get_limiter, low_priority_exhausted
    from ...markers.store import get_marker_store

    settings = get_global_settings()
    store = get_marker_store()
    out = {}
    for source_id in _ONLINE_SOURCE_IDS:
        limiter = get_limiter(source_id)
        live = limiter.usage()
        day = live["day"]
        # A limiter starts from today's stored row when it is created (after a restart); the stored row still counts
        # when that read-back failed.
        stored = store.source_usage(source_id, day) or {}
        source = settings.source(source_id)
        limit = live["limit"] if live.get("limit") is not None else stored.get("limit")
        remaining = live["remaining"] if live.get("remaining") is not None else stored.get("remaining")
        out[source_id] = {
            "day": day,
            "used": max(live.get("used") or 0, stored.get("used") or 0),
            "limit": limit,
            "remaining": remaining,
            "has_key": bool(source_id == "theintrodb" and source is not None and source.api_key),
            # This source's own share, not the module default: mirrors what its live limiter would actually do.
            "low_priority_exhausted": low_priority_exhausted(
                limit=limit, remaining=remaining, reserve_fraction=limiter.reserve_fraction
            ),
            "resets_at": RESET_TIME_LABEL,
        }
    out["sharing"] = store.share_counts(out["theintrodb"]["day"])
    return jsonify(out)


def _resolve_item_path(get: Callable[[str], Any], registry: Any) -> tuple[str | None, tuple[Any, int] | None]:
    """A local file path from ``path``, or from ``server_id`` + ``item_id`` (+ ``version_file``).

    Args:
        get: Reads one request field (``request.args.get``, or a JSON body's ``get``).
        registry: The ``ServerRegistry``.

    Returns:
        ``(path, None)``, or ``(None, response)`` with the refusal to return as-is. The path is the server's answer,
        not yet checked against the library roots: the caller still runs it through ``_library_file``.
    """
    from ...markers import inspect
    from ...servers.base import ServerType

    path = get("path")
    if isinstance(path, str) and path.strip():
        return path, None
    server_id, item_id = get("server_id"), get("item_id")
    if not isinstance(server_id, str) or not isinstance(item_id, str) or not server_id or not item_id:
        return None, (jsonify({"error": "Give path, or server_id and item_id"}), 400)
    cfg = registry.get_config(server_id)
    server = registry.get(server_id)
    if cfg is None or server is None:
        return None, (jsonify({"error": SERVER_NOT_FOUND}), 404)
    item_id_re = _PLEX_ITEM_ID_RE if cfg.type is ServerType.PLEX else _EMBYISH_ITEM_ID_RE
    if not item_id_re.fullmatch(item_id):
        return None, (jsonify({"error": "item_id isn't an item id this server uses"}), 400)
    if not cfg.enabled:
        return None, _server_off_response(cfg)
    version_file = get("version_file")
    try:
        resolved = inspect.resolve_local_path(
            server, cfg, item_id, version_file=version_file if isinstance(version_file, str) else None
        )
    except inspect.VersionNotHereError:
        return None, (jsonify({"error": inspect.VERSION_NOT_HERE, "reason": "version_not_here"}), 404)
    if not resolved:
        return None, (jsonify({"error": "No file on this app's disk for that item"}), 404)
    return resolved, None


@api.route("/markers/item", methods=["GET"])
@api_token_required
def marker_item():
    """Inspector data for one file, by ``path`` or by ``server_id`` + ``item_id`` (+ ``version_file``, the version's file
    as the search row gave it: ``markers.inspect.resolve_local_path`` never opens another version in its place).

    Returns:
        200 with ``markers.inspect.item_payload`` (a server whose state can't be read gets a degraded row); 400 when the
        path isn't a file inside a server library, the query is incomplete or ``item_id`` isn't shaped like that
        server's ids; 404 for an unknown server or an item with no file here (``reason: version_not_here`` when the
        server has the version asked for but its file isn't on this disk); 409 when the server is off; 500 with a
        JSON error when the file's data can't be built.
    """
    from ...markers import inspect
    from ...markers.store import get_marker_store

    registry = _registry()
    path, refused = _resolve_item_path(request.args.get, registry)
    if refused is not None:
        return refused
    safe = _library_file(path, registry)
    if safe is None:
        return jsonify({"error": PATH_NOT_IN_LIBRARY}), 400
    try:
        payload = inspect.item_payload(safe, registry=registry, store=get_marker_store())
    except Exception as exc:
        # One server's failure only degrades its row; this is the file-level part (e.g. markers.db unreadable).
        logger.warning("Inspector data for a file failed: {}", type(exc).__name__)
        return jsonify({"error": "Couldn't build the Intro & Credits data for this file"}), 500
    return jsonify(_without_secrets(payload, registry))


@api.route("/markers/item/redetect", methods=["POST"])
@api_token_required
def marker_item_redetect():
    """Run Intro & Credits again for one file, asking every source again.

    Body: ``{"path"}``.

    Returns:
        202 with ``{"job_id"}`` (a HIGH priority, forced, single-file job; this file's re-detect still queued or
        running when there is one); 400 when the path isn't a file inside a server library; 503 when the config
        directory isn't writable.
    """
    from ...markers.triggers import submit_redetect

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "The request body must be a JSON object with a path"}), 400
    safe = _library_file(data.get("path"), _registry())
    if safe is None:
        return jsonify({"error": PATH_NOT_IN_LIBRARY}), 400
    blocked = _config_unwritable_response()
    if blocked is not None:
        return blocked
    return jsonify({"job_id": submit_redetect(safe)}), 202


JOB_WORKING_ON_FILE = "A job is working on this file. Try again when it finishes."


@dataclass(frozen=True)
class _ResetTarget:
    path: str
    file_id: int


def _reset_target(data: object, *, needs_idle: bool = True) -> _ResetTarget | tuple[Any, int]:
    """What the Reset menu's routes share: the file and its stored id, or the refusal to answer with.

    Args:
        data: The parsed request body.
        needs_idle: Refuse a file a job is working on (switching a preference off is the one exception).

    Returns:
        The target, or a ``(response, status)`` refusal (the caller returns it as it is).
    """
    from ...markers.store import get_marker_store
    from . import api_inspector

    if not isinstance(data, dict):
        return (jsonify({"error": "The request body must be a JSON object with a path"}), 400)
    safe = _library_file(data.get("path"), _registry())
    if safe is None:
        return (jsonify({"error": PATH_NOT_IN_LIBRARY}), 400)
    blocked = _config_unwritable_response()
    if blocked is not None:
        return blocked
    rec = get_marker_store().get_file(safe)
    if rec is None:
        return (jsonify({"error": FILE_NOT_CHECKED, "reason": "not_analysed"}), 409)
    if needs_idle and api_inspector.active_job_for(safe) is not None:
        return (jsonify({"error": JOB_WORKING_ON_FILE}), 409)
    return _ResetTarget(safe, rec.id)


@api.route("/markers/item/use-ours", methods=["POST"])
@api_token_required
def marker_item_use_ours():
    """Send this app's markers for one file to every server, or go back to each server's own setting for it.

    Body: ``{"path", "on": true|false}``. Turning it on reads the file again as a job, since the servers that keep
    their own markers were never given an answer to send.

    Returns:
        202 with ``{"use_ours": true, "job_id"}`` when turned on; 200 with ``{"use_ours": false}`` when turned off
        (no job: markers already sent stay until the next job); 400 for a body it can't read, a path outside every
        library or an ``on`` that isn't a boolean; 409 when the file was never checked or (turning on) a job is
        working on it; 503 when the config directory isn't writable.
    """
    from ...markers.store import get_marker_store
    from ...markers.triggers import submit_redetect

    data = request.get_json(silent=True)
    on = data.get("on") if isinstance(data, dict) else None
    if isinstance(data, dict) and not isinstance(on, bool):
        return jsonify({"error": "on must be true or false"}), 400
    target = _reset_target(data, needs_idle=on is not False)
    if not isinstance(target, _ResetTarget):
        return target
    get_marker_store().set_use_ours(target.file_id, on)
    if not on:
        return jsonify({"use_ours": False})
    return jsonify({"use_ours": True, "job_id": submit_redetect(target.path)}), 202


@api.route("/markers/item/forget", methods=["POST"])
@api_token_required
def marker_item_forget():
    """Clear everything this app found for one file, locked markers included, and read it again as a job.

    Body: ``{"path"}``. The "use this app's markers" choice stays: clearing it would make the re-read skip the file
    again. Servers keep showing what they show until the job finishes.

    Returns:
        202 with ``{"job_id"}``; 400 for a body it can't read or a path outside every library; 409 when the file was
        never checked or a job is working on it; 503 when the config directory isn't writable.
    """
    from ...markers.store import get_marker_store
    from ...markers.triggers import submit_redetect

    target = _reset_target(request.get_json(silent=True))
    if not isinstance(target, _ResetTarget):
        return target
    get_marker_store().forget_file(target.file_id)
    return jsonify({"job_id": submit_redetect(target.path)}), 202


NO_RECORD_TEXT = (
    "This app has no record of what it sent {name} for this file, so it can't tell its markers from {name}'s. "
    "Nothing was removed."
)


def _remove_row(target: Any, publisher: Any) -> dict:
    """Ask one Plex server to drop its own markers of the types it shows; the row for the answer (``error`` is set
    when the server couldn't be asked or refused)."""
    from ...markers.models import MarkerType
    from ...markers.publishers.base import PublishError

    name = target.cfg.name
    row: dict = {"server_id": target.cfg.id, "server_name": name, "removed": [], "message": ""}
    if not target.has_record:
        row["message"] = NO_RECORD_TEXT.format(name=name)
        return row
    try:
        removed = publisher.remove_server_markers(
            target.item_id, sorted(target.types, key=lambda t: t.value), previous=target.previous
        )
    except PublishError as exc:
        row["message"] = str(exc)
        row["error"] = True
        return row
    except Exception as exc:
        logger.warning("Removing Plex's own markers on {} failed: {}", name, type(exc).__name__)
        row["message"] = f"Couldn't remove {name}'s markers: see the container log."
        row["error"] = True
        return row
    row["removed"] = [t.value for t in MarkerType if t in removed]
    kinds = " and ".join(row["removed"])
    row["message"] = (
        f"Removed {name}'s own {kinds} markers." if removed else f"{name} had no markers of its own to remove."
    )
    return row


@api.route("/markers/item/remove-server-markers", methods=["POST"])
@api_token_required
def marker_item_remove_server_markers():
    """Delete the markers a Plex server shows of its own for one file, then read the file again as a job.

    Body: ``{"path", "server_id"?}``. Every owning Plex server whose item shows markers this app didn't send, or just
    ``server_id``. Markers this app sent stay. The job is queued only when something was removed.

    Returns:
        202 with ``{"job_id", "results": [{"server_id", "server_name", "removed", "message"}]}`` (``job_id`` null
        when nothing was removed); 400 for a body it can't read or a path outside every library; 409 when the file
        was never checked, a job is working on it, or every server asked failed (the rows are returned);
        503 when the config directory isn't writable.
    """
    from ...markers import inspect
    from ...markers.publishers.factory import publisher_for
    from ...markers.store import get_marker_store
    from ...markers.triggers import submit_redetect

    data = request.get_json(silent=True)
    target = _reset_target(data)
    if not isinstance(target, _ResetTarget):
        return target
    safe = target.path
    server_id = data.get("server_id")
    if server_id is not None and not isinstance(server_id, str):
        return jsonify({"error": "server_id must be a text id"}), 400
    registry = _registry()
    targets = inspect.own_marker_targets(safe, registry=registry, store=get_marker_store(), server_id=server_id)
    rows = []
    for target in targets:
        publisher = publisher_for(target.server, target.cfg, ui_details=False)
        if publisher is None:
            continue
        row = _remove_row(target, publisher)
        rows.append(row)
    if rows and all(row.get("error") for row in rows):
        # Nothing was removed and every server said why not: a failure, whatever the reason.
        return jsonify({"error": " ".join(row["message"] for row in rows), "results": rows}), 409
    job_id = submit_redetect(safe) if any(row["removed"] for row in rows) else None
    return jsonify({"job_id": job_id, "results": rows}), 202


def _span_dict(marker: Any, locked_at: str | None = None) -> dict:
    return {
        "start_ms": marker.start_ms,
        "end_ms": marker.end_ms,
        "decided_by": list(marker.decided_by),
        "locked": marker.locked,
        "locked_at": locked_at,
    }


def _stored_markers(store: Any, file_id: int) -> dict[str, list[dict]]:
    dates = store.locked_at(file_id)
    return {
        mtype.value: [_span_dict(span, dates.get(mtype)) for span in spans]
        for mtype, spans in store.get_markers(file_id).items()
    }


def _marker_types(raw: object) -> tuple[list[Any] | None, str]:
    """The ``types`` field as ``MarkerType``s, or the reason it isn't a list of them."""
    from ...markers.models import MarkerType

    names = [t.value for t in MarkerType]
    if not isinstance(raw, list) or not raw:
        return None, f"types must be a non-empty list of {', '.join(names)}"
    out = []
    for value in raw:
        if not isinstance(value, str) or value not in names:
            return None, f"types must be a non-empty list of {', '.join(names)}"
        out.append(MarkerType(value))
    return out, ""


def _user_markers(raw: object, duration_ms: int) -> tuple[list[Any] | None, str]:
    """The ``markers`` field as user markers, or the reason it can't be saved.

    Only the two bounds that a user's own marker keeps are enforced: inside the
    file, and ending after it starts. The 3 s minimum, the intro caps and the first-35 % / last-25 % windows exist to
    catch a source that is wrong, and a user marking a 2 s intro is not wrong — the editor warns, it doesn't refuse.
    """
    from ...markers.decide import EOF_CLAMP_MS
    from ...markers.models import Marker, MarkerType, Source, spans_problem

    names = [t.value for t in MarkerType]
    if not isinstance(raw, list) or not raw:
        return None, "markers must be a non-empty list of {type, start_ms, end_ms}"
    out: list[Any] = []
    for entry in raw:
        if not isinstance(entry, dict):
            return None, "markers must be a non-empty list of {type, start_ms, end_ms}"
        mtype = entry.get("type")
        if mtype not in names:
            return None, f"type must be one of {', '.join(names)}"
        start = entry.get("start_ms")
        if isinstance(start, bool) or not isinstance(start, int):
            return None, f"{mtype}: start_ms must be a whole number of milliseconds"
        end = entry.get("end_ms")
        # No end (or null) means "runs to the end of the file", the way the editor's right-hand handle reads.
        if end is None:
            end = duration_ms
        elif isinstance(end, bool) or not isinstance(end, int):
            return None, f"{mtype}: end_ms must be a whole number of milliseconds, or null for the end of the file"
        elif duration_ms < end <= duration_ms + EOF_CLAMP_MS:
            end = duration_ms  # the same clamp every candidate gets: a couple of seconds over is the file's end
        if start < 0 or start >= duration_ms or end > duration_ms:
            return None, f"{mtype}: the marker has to be inside the file (0 to {duration_ms} ms)"
        if end <= start:
            return None, f"{mtype}: the marker has to end after it starts"
        out.append(Marker(MarkerType(mtype), start, end, (Source.USER.value,)))
    for mtype in MarkerType:
        problem = spans_problem(mtype, [m for m in out if m.type is mtype])
        if problem:
            return None, f"Couldn't save the markers: {problem}"
    return out, ""


def _owning_configs(path: str, registry: Any) -> tuple[list[Any], set[str]]:
    """Every server whose library holds ``path``, and the ids of those with Intro & Credits on for it."""
    from ...markers.ownership import marker_matches, owning_servers

    configs = [cfg for cfg, _server, _matches in owning_servers(path, registry)]
    return configs, set(marker_matches(path, configs))


def _unshowable_type(saved: list[Any], configs: list[Any], enabled_ids: set[str]) -> str | None:
    """Why one of the saved types can't be published at all, or None when every type has an owner that shows it."""
    from ...markers.inspect import CAN_SHOW

    shown: set[str] = set()
    for cfg in configs:
        if cfg.id in enabled_ids:
            shown |= set(CAN_SHOW.get(cfg.type, ()))
    missing = [m.type.value for m in saved if m.type.value not in shown]
    if not missing:
        return None
    return f"No server with Intro & Credits turned on for this file can show a {' or '.join(sorted(missing))} marker"


# What the editor calls each per-server outcome. The rows themselves are a job's rows, unchanged.
# Every ServerStatus needs an entry: a missing one would leak the job's own `markers_*` wording into the editor.
# `test_api_markers_edit.py` asserts the two sets match, so a new status can't ship without a word for it here.
_EDITOR_RESULTS = {
    "markers_written": "written",
    "markers_up_to_date": "unchanged",
    "markers_waiting": "waiting",
    "markers_skipped": "not_enabled",
    "markers_none": "nothing_to_publish",
    "failed": "failed",
}


def _editor_server_row(
    row: dict, *, saved: list[Any], duration_ms: int, enabled_ids: set[str], registry: Any = None
) -> dict:
    """One publish row in the editor's words, with what this server can't show and its per-field notes.

    Args:
        row: The server's publish row (a job's row shape).
        saved: The markers just saved.
        duration_ms: The file's duration.
        enabled_ids: The servers with Intro & Credits on for this file.
    """
    from ...markers.inspect import CAN_SHOW
    from ...markers.models import MarkerType
    from ...markers.outcomes import REPLACED_OWN, ServerStatus
    from ...markers.publishers.emby import credits_note, native_credits_supported
    from ...servers.base import ServerType

    server_type = ServerType(row["server_type"])
    can_show = CAN_SHOW.get(server_type, ())
    result = _EDITOR_RESULTS.get(row["status"], row["status"])
    # A job calls both "skipped": a server Intro & Credits is off for, and one it is on for that couldn't take the
    # markers just now (down, plugin missing). Only the first is "off" -- telling the second to turn it on is wrong,
    # and the user's times still have to reach it, which is what "failed" says.
    if row["status"] == ServerStatus.SKIPPED.value and row["server_id"] in enabled_ids:
        result = "failed"
    notes = []
    # A note describes what the server will do with the marker, so it is only true of a server that took it.
    native = (
        server_type is ServerType.EMBY
        and registry is not None
        and native_credits_supported(registry.get(row["server_id"]))
    )
    if server_type is ServerType.EMBY and result not in ("not_enabled", "nothing_to_publish"):
        # On legacy Emby an edited credits END is accepted but published start-only, and any Emby shows one credits span,
        # so the editor says what Emby will do with it. `can_show` is type-level and can't carry this.
        note = credits_note(saved, duration_ms, native=native)
        if note:
            notes.append({"type": MarkerType.CREDITS.value, "field": "end", "note": note})
    return {
        "server_id": row["server_id"],
        "server_name": row["server_name"],
        "server_type": row["server_type"],
        "result": result,
        "message": row["message"],
        "can_show": list(can_show),
        "cant_show": [m.type.value for m in saved if m.type.value not in can_show],
        "notes": notes,
        # The types whose own markers this server lost to the user's lock although it is set to keep its own;
        # empty on every other server.
        "replaced_own": list(row.get(REPLACED_OWN, ())),
    }


@api.route("/markers/item/markers", methods=["POST"])
@api_token_required
def marker_item_save():
    """Save the user's own markers for one file, lock them, and publish to every owner inside this request.

    Body: ``path`` (or ``server_id`` + ``item_id``, and optionally ``version_file``), plus ``markers``: a list of
    ``{"type", "start_ms", "end_ms"}``, several entries of one type where the type allows (credits), ``end_ms`` null or missing meaning "runs to the end of the
    file". Saving is locking — there is no adjusted-but-unlocked state — and the save lands before any
    server is contacted, so a server that fails can't lose the edit.

    Returns:
        200 with ``markers`` (every stored marker for the file, the saved ones locked) and ``servers``: one row per
        owning server with ``result`` (``written``, ``unchanged``, ``waiting``, ``failed``, ``not_enabled``,
        or ``nothing_to_publish``), its ``message``, what it ``can_show``, the saved types it
        ``cant_show``, per-field ``notes`` (Emby's credits end), and the types whose own markers the lock
        ``replaced_own`` on a server set to keep its own, and ``queued_job_id``: the Intro &
        Credits job that delivers the save to the servers whose row is ``waiting`` or ``failed`` (null when every
        server took it). 400 for a body this can't be saved
        from, a path outside every server library, or a type no enabled owner can show; 404 for an unknown server
        or item; 409 when the server is off, no enabled owner has the file, or the file was never analysed or has
        changed since; 503 when the config directory isn't writable.
    """
    from ...markers import share
    from ...markers.pipeline import (
        PUBLISH_NOW_SERVER_TIMEOUT_S,
        FileChangedError,
        FileNotAnalysedError,
        identity_changed,
        publish_now,
    )
    from ...markers.settings import get_global_settings
    from ...markers.store import get_marker_store

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "The request body must be a JSON object"}), 400
    # One registry for the whole request: resolving the item already opens a session to the server the publish then
    # reuses, and the shortened timeout is as right for the lookup as it is for the write.
    registry = _registry(timeout_s=PUBLISH_NOW_SERVER_TIMEOUT_S)
    path, refused = _resolve_item_path(data.get, registry)
    if refused is not None:
        return refused
    safe = _library_file(path, registry)
    if safe is None:
        return jsonify({"error": PATH_NOT_IN_LIBRARY}), 400
    blocked = _config_unwritable_response()
    if blocked is not None:
        return blocked

    store = get_marker_store()
    rec = store.get_file(safe)
    if rec is None or not rec.duration_ms:
        return jsonify({"error": FILE_NOT_CHECKED, "reason": "not_analysed"}), 409
    if identity_changed(rec):
        # The stored duration describes the old file, so every bound below would be checked against the wrong length.
        return jsonify({"error": FILE_CHANGED_SINCE_CHECK, "reason": "file_changed"}), 409
    saved, problem = _user_markers(data.get("markers"), rec.duration_ms)
    if saved is None:
        return jsonify({"error": problem}), 400
    configs, enabled_ids = _owning_configs(safe, registry)
    if not enabled_ids:
        return jsonify(
            {
                "error": "No server with Intro & Credits turned on has this file",
                "reason": "no_marker_owner",
            }
        ), 409
    refusal = _unshowable_type(saved, configs, enabled_ids)
    if refusal is not None:
        return jsonify({"error": refusal}), 400

    store.save_user_markers(rec.id, saved, settings_fingerprint=get_global_settings().detection_fingerprint())
    share.send_soon(safe, rec.id, registry)
    try:
        rows = publish_now(safe, registry=registry)
    except FileNotAnalysedError:
        return jsonify({"error": FILE_NOT_CHECKED, "reason": "not_analysed"}), 409
    except FileChangedError:
        return jsonify({"error": FILE_CHANGED_SINCE_CHECK, "reason": "file_changed"}), 409
    server_rows = [
        _editor_server_row(row, saved=saved, duration_ms=rec.duration_ms, enabled_ids=enabled_ids, registry=registry)
        for row in rows
    ]
    payload = {
        "canonical_path": safe,
        "duration_ms": rec.duration_ms,
        "markers": _stored_markers(store, rec.id),
        "servers": server_rows,
        "queued_job_id": _queue_delivery(safe, server_rows),
    }
    return jsonify(_without_secrets(payload, registry))


def _queue_delivery(path: str, rows: list[dict]) -> str | None:
    """Queue the job that delivers the save to every server the editor shows waiting or failed (``submit_publish_retry``).

    Decided from the editor's words, so every row the user sees as not delivered gets the job: a server with Intro &
    Credits on that couldn't take the markers (down, plugin missing) reads "failed" too. Off and nothing to publish
    are nothing a job can deliver. Never raises: the save is stored and its answer stands whatever happens
    here.

    Args:
        path: The file's local path.
        rows: The editor's server rows (``_editor_server_row``).

    Returns:
        The queued (or reused) job's id; None when every server took it, or the job couldn't be queued.
    """
    if not any(row.get("result") in ("waiting", "failed") for row in rows):
        return None
    try:
        from ...markers.triggers import submit_publish_retry

        return submit_publish_retry(path)
    except Exception:
        logger.exception("Could not queue the job that delivers the saved markers of {}", path)
        return None


@api.route("/markers/item/markers", methods=["DELETE"])
@api_token_required
def marker_item_unlock():
    """Drop the user's lock on one or more marker types for a file.

    Body: ``path`` (or ``server_id`` + ``item_id``, and optionally ``version_file``) and ``types``
    (``["intro", "credits", "recap", "preview"]``). Nothing is published: the type is left undecided and the
    next Intro & Credits run decides and publishes it again.

    Returns:
        200 with ``unlocked`` (the types that were locked), the file's remaining ``markers`` and the ``decisions`` of
        the unlocked types; 400 for a body this can't be read or a path outside every server library; 404 for an
        unknown server or item; 409 when the server is off or the file was never analysed; 503 when the config
        directory isn't writable.
    """
    from ...markers.store import get_marker_store

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "The request body must be a JSON object"}), 400
    registry = _registry()
    path, refused = _resolve_item_path(data.get, registry)
    if refused is not None:
        return refused
    safe = _library_file(path, registry)
    if safe is None:
        return jsonify({"error": PATH_NOT_IN_LIBRARY}), 400
    types, problem = _marker_types(data.get("types"))
    if types is None:
        return jsonify({"error": problem}), 400
    blocked = _config_unwritable_response()
    if blocked is not None:
        return blocked
    store = get_marker_store()
    rec = store.get_file(safe)
    if rec is None:
        return jsonify({"error": FILE_NOT_CHECKED, "reason": "not_analysed"}), 409
    unlocked = store.unlock_markers(rec.id, types)
    decisions = store.get_decisions(rec.id)
    return jsonify(
        {
            "canonical_path": safe,
            "unlocked": [t.value for t in types if t in unlocked],
            "markers": _stored_markers(store, rec.id),
            "decisions": {
                t.value: {"status": decisions[t].status.value, "reason": decisions[t].reason}
                for t in types
                if t in decisions
            },
        }
    )


def _library_episode(path: object, registry: Any) -> tuple[str | None, tuple[Any, int] | None]:
    """A TV episode inside a server library, or the 400 response saying why it isn't one."""
    from ...markers.external_ids import ids_from_path

    safe = _library_file(path, registry)
    if safe is None:
        return None, (jsonify({"error": PATH_NOT_IN_LIBRARY}), 400)
    if not ids_from_path(safe).is_episode:
        return None, (jsonify({"error": "Not a TV episode"}), 400)
    return safe, None


@api.route("/markers/season", methods=["GET"])
@api_token_required
def marker_season():
    """Season view data for the season of one episode, from markers.db only (no server is contacted).

    Query: ``path`` (an episode file inside a server library).

    Returns:
        200 with ``markers.inspect.season_payload``; 400 when the path isn't a file inside a server library or isn't a
        TV episode; 500 with a JSON error when the data can't be built.
    """
    from ...markers import inspect
    from ...markers.store import get_marker_store

    registry = _registry()
    safe, refused = _library_episode(request.args.get("path"), registry)
    if refused is not None:
        return refused
    try:
        payload = inspect.season_payload(safe, registry=registry, store=get_marker_store())
    except Exception as exc:
        logger.warning("Season view data failed: {}", type(exc).__name__)
        return jsonify({"error": "Couldn't build the Season view for this file"}), 500
    return jsonify(_without_secrets(payload, registry))


@api.route("/markers/season/publish", methods=["POST"])
@api_token_required
def marker_season_publish():
    """Queue the Season view's "Publish": a NORMAL-priority Intro & Credits job over the episodes the Season view lists.

    Body: ``{"path"}`` (an episode of the season).

    Returns:
        202 with ``{"job_id"}`` (the Publish of the same episodes still queued or running when there is one); 400 when
        the path isn't a TV episode inside a server library; 503 when the config directory isn't writable.
    """
    from ...markers.triggers import submit_season_publish

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "The request body must be a JSON object with a path"}), 400
    safe, refused = _library_episode(data.get("path"), _registry())
    if refused is not None:
        return refused
    blocked = _config_unwritable_response()
    if blocked is not None:
        return blocked
    return jsonify({"job_id": submit_season_publish(safe)}), 202


@api.route("/markers/sources/local", methods=["GET"])
@api_token_required
def marker_local_sources():
    """Whether the local detectors can run in this container: season audio needs an ffmpeg with chromaprint, credit text
    ONNX Runtime, OpenCV and the text detection model.

    Returns:
        200 with ``{"season_audio": {"available", "ffmpeg", "message"}, "credits_text": {"available", "message"}}``;
        ``message`` says why when a source isn't available. A check that raises answers ``"available": null`` (not
        known) for its own source only, so the other source's row still shows.
    """
    from ...markers.audio import fingerprint
    from ...markers.credits import textdet_helper

    def season_audio() -> dict:
        # No setting to pass: jobs use jellyfin-ffmpeg, then ffmpeg on PATH, the order chromaprint_status tries.
        found, reason = fingerprint.chromaprint_status(None)
        return {"available": found is not None, "ffmpeg": found, "message": reason}

    def credits_text() -> dict:
        available, reason = textdet_helper.text_detection_status()
        return {"available": available, "message": reason}

    return jsonify(
        {
            "season_audio": _local_source_status("season audio", season_audio, {"ffmpeg": None}),
            "credits_text": _local_source_status("credit text", credits_text, {}),
        }
    )


def _local_source_status(name: str, check: Callable[[], dict], unknown_extra: dict) -> dict:
    """One local detector's status; ``available: None`` with a fixed message when its check raises."""
    try:
        return check()
    except Exception as exc:
        logger.warning("Couldn't check whether {} can run here: {}", name, type(exc).__name__)
        return {"available": None, **unknown_extra, "message": f"Couldn't check whether {name} can run here"}
