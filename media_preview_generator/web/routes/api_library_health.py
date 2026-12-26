"""Library Health API: the cached check results, starting/cancelling a check, and the to-do file lists."""

from __future__ import annotations

from flask import jsonify, request

from ...library_health.models import Feature, ServerResult
from ...library_health.runner import FILES_PER_JOB, get_runner
from ...library_health.store import default_store
from ...results_versions import actions, report
from ...servers.base import ServerType, chapter_thumbnails_on
from ..auth import api_token_required
from ..builtin_jobs import LIBRARY_HEALTH_ID, load_builtin_jobs
from ..scheduler import LIBRARY_HEALTH_NIGHTLY, job_next_run
from . import api
from ._helpers import SERVER_NOT_FOUND, read_json_object, require_writable_config
from ._request import int_arg

_TYPE_ORDER = {"plex": 0, "emby": 1, "jellyfin": 2}
_MAX_QUERY_LENGTH = 200
_MAX_LIMIT = 500


def _server_sort_key(server: ServerResult) -> tuple[int, str]:
    return _TYPE_ORDER.get(server.type, len(_TYPE_ORDER)), server.name.lower()


def _next_nightly_iso() -> str | None:
    next_run = job_next_run(LIBRARY_HEALTH_NIGHTLY)
    return next_run.isoformat() if next_run else None


def _show_older_results(servers: list[dict]) -> None:
    """Hide the older counts while no redo is on offer, and say which libraries a redo is reading now.

    The page polls this every 2 s during a check: settings and the job list only.
    """
    offered = report.redo_since("intro_credits") is not None
    redos = actions.live_older_redos()
    for server in servers:
        for library in server["libraries"]:
            running = actions.redo_covering(redos, server["server_id"], library["library_id"]) is not None
            for feature in (Feature.INTRO, Feature.CREDITS):
                cell = library["cells"].get(feature.value)
                if cell is None:
                    continue
                if not offered:
                    cell["older"] = 0
                cell["redo_running"] = running


def _configured_server_count() -> int:
    """How many enabled media servers are saved."""
    from ...servers.registry import saved_server_configs
    from ..settings_manager import get_settings_manager

    return sum(server.enabled for server in saved_server_configs(get_settings_manager().get("media_servers")))


@api.route("/library-health", methods=["GET"])
@api_token_required
def get_library_health():
    """Cached check results for every server, plus the running check and next nightly run."""
    runner = get_runner()
    servers = sorted(default_store().load(), key=_server_sort_key)
    payload = []
    for server in servers:
        entry = server.to_dict()
        entry["error"] = runner.server_error(server.server_id) or entry.get("error", "")
        payload.append(entry)
    _show_older_results(payload)
    stored_ids = {server.server_id for server in servers}
    for server_id, name, server_type, error in runner.failed_servers():
        if server_id not in stored_ids:
            payload.append({"server_id": server_id, "name": name, "type": server_type, "libraries": [], "error": error})
    progress = runner.progress()
    return jsonify(
        {
            "servers": payload,
            "servers_configured": _configured_server_count(),
            "running": progress.to_dict() if progress else None,
            "last_error": runner.last_error(),
            "next_nightly_at": _next_nightly_iso(),
            "nightly_enabled": load_builtin_jobs()[LIBRARY_HEALTH_ID]["enabled"],
            "path_job_limit": FILES_PER_JOB,
        }
    )


@api.route("/library-health/check", methods=["POST"])
@api_token_required
def start_library_health_check():
    """Start a check of every server; started is false when one is already running."""
    started, progress = get_runner().start_check("manual")
    return jsonify({"started": started, "progress": progress.to_dict() if progress else None}), 202


@api.route("/library-health/cancel", methods=["POST"])
@api_token_required
def cancel_library_health_check():
    """Ask the running check to stop."""
    return jsonify({"cancelled": get_runner().cancel()})


@api.route("/library-health/files", methods=["GET"])
@api_token_required
def list_library_health_files():
    """One page of a library's to-do files for a feature.

    Query: ``server_id`` and ``library_id`` (required), ``feature``, ``q`` (max 200 chars), ``offset`` (>= 0),
    ``limit`` (default 100, clamped to 1-500), ``not_showing`` ("1" or "0").

    Returns:
        ``{"total", "files": [{"path", "title"}]}``; 400 for an invalid parameter.
    """
    server_id = request.args.get("server_id", "")
    library_id = request.args.get("library_id", "")
    if not server_id or not library_id:
        return jsonify({"error": "server_id and library_id are required"}), 400
    try:
        feature = Feature(request.args.get("feature", ""))
    except ValueError:
        return jsonify({"error": "unknown feature"}), 400
    query = request.args.get("q", "")
    if len(query) > _MAX_QUERY_LENGTH:
        return jsonify({"error": f"q must be at most {_MAX_QUERY_LENGTH} characters"}), 400
    offset = int_arg("offset", 0)
    limit = int_arg("limit", 100)
    if offset is None or offset < 0:
        return jsonify({"error": "offset must be a non-negative integer"}), 400
    if limit is None:
        return jsonify({"error": "limit must be an integer"}), 400
    limit = max(1, min(limit, _MAX_LIMIT))
    not_showing = request.args.get("not_showing", "0")
    if not_showing not in ("0", "1"):
        return jsonify({"error": "not_showing must be 0 or 1"}), 400

    total, files = default_store().list_todo(
        server_id, library_id, feature, q=query, offset=offset, limit=limit, not_showing=not_showing == "1"
    )
    return jsonify({"total": total, "files": [{"path": f.path, "title": f.title} for f in files]})


@api.route("/library-health/plex-reread", methods=["POST"])
@api_token_required
def start_plex_reread():
    """Ask Plex to re-read the items whose previews exist but aren't showing."""
    data = read_json_object()
    server_id = data.get("server_id")
    if not isinstance(server_id, str) or not server_id:
        return jsonify({"error": "server_id is required"}), 400
    started, result = get_runner().start_reread(server_id)
    if not started:
        return jsonify({"error": result.message}), result.status
    return jsonify({"started": True, "progress": result.to_dict()}), 202


@api.route("/library-health/chapters-job", methods=["POST"])
@api_token_required
@require_writable_config
def start_chapters_job():
    """Start preview jobs that make the chapter thumbnails a library still needs.

    Body: ``{"server_id", "library_id"}``. Each file goes with its Plex item id from the last check, which the
    chapter step needs for a file holding several episodes. Previews that already exist are skipped.

    Returns:
        ``{"started": true, "files": n}``; 400 when there's nothing to do or chapter thumbnails are off, 404 for an
        unknown server.
    """
    from ...library_health.runner import settings_registry, start_files_job

    data = read_json_object()
    server_id = data.get("server_id")
    library_id = data.get("library_id")
    if not isinstance(server_id, str) or not server_id or not isinstance(library_id, str) or not library_id:
        return jsonify({"error": "server_id and library_id are required"}), 400
    registry = settings_registry()
    cfg = next((c for c in registry.configs() if c.id == server_id), None) if registry else None
    if cfg is None:
        return jsonify({"error": SERVER_NOT_FOUND}), 404
    if cfg.type is not ServerType.PLEX or not chapter_thumbnails_on(cfg):
        return jsonify({"error": "Chapter thumbnails are off for this server"}), 400
    files = [(f.path, f.item_id) for f in default_store().todo_for(server_id, library_id, Feature.CHAPTERS)]
    if not files:
        return jsonify({"error": "Nothing left to do here: run Check again."}), 400
    library_name = next((lib.name for lib in cfg.libraries if lib.id == library_id), library_id)
    start_files_job(cfg, files, f"Chapter thumbnails for {library_name}")
    return jsonify({"started": True, "files": len(files)}), 202
