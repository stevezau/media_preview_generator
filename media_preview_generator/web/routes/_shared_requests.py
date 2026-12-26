"""What more than one route module reads from a request, looks up for it, does for it, or answers it with."""

from __future__ import annotations

import os
from typing import TYPE_CHECKING, Any, cast

from flask import Response, jsonify

from ...allowed_paths import (
    MEDIA_ROOT,
    PATH_OUTSIDE_MEDIA_ROOT,
    library_roots,
    path_under_roots,
    safe_resolve_within,
    user_path_within,
)
from ...config.limits import DEFAULT_SERVER_TIMEOUT
from ...job_kinds import PRIORITY_LOW
from ...scan_filters import FILTER_CONFIG_KEYS, normalize_scan_filter_config, pick_filter_config
from ..jobs import get_job_manager
from ..server_entry import SECRET_AUTH_KEYS
from ..settings_manager import saved_server, saved_server_labels
from ._helpers import SERVER_NOT_FOUND, config_unwritable_response, read_json_object, read_priority, refuse

if TYPE_CHECKING:
    from ...markers.reconcile import ReconcileQueued

_ACTIVE_STATUSES = ("pending", "running")
_MASK = "****"


def requested_server(server_id: str | None) -> tuple[str | None, str | None, str | None]:
    """The ``(id, name, type)`` of the server a request names, or three Nones when it names none (every server).

    An id that isn't configured ends the request with a 400: without its pin the job would publish to servers the
    caller didn't ask for.
    """
    if not server_id:
        return None, None, None
    labels = saved_server_labels(server_id)
    if not labels:
        refuse(SERVER_NOT_FOUND)
    return labels["server_id"], labels["server_name"], labels["server_type"]


def find_server_entry(server_id: str, expected_type: str) -> tuple[dict | None, str | None, int | None]:
    """Look up a configured server by id, requiring it to be of ``expected_type``.

    Returns:
        ``(entry, None, None)`` on success, else ``(None, error_message, http_status)``.
    """
    match = saved_server(server_id)
    if not match:
        return None, f"Server {server_id!r} not configured", 404
    actual_type = (match.get("type") or "").lower()
    if actual_type != expected_type:
        return (
            None,
            f"Server {server_id!r} is type {actual_type!r}, expected {expected_type!r} (this endpoint is {expected_type.title()}-only)",
            400,
        )
    return match, None, None


def server_registry(*, timeout_s: int | None = None) -> Any:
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
        return min(int(cast(Any, stored) or DEFAULT_SERVER_TIMEOUT), cap)
    except (TypeError, ValueError):
        return cap


def without_secrets(value: Any, registry: Any) -> Any:
    """``value`` with every configured server credential replaced by ``****`` (error text can echo a request)."""
    secrets = sorted(
        {
            str(cfg.auth.get(key))
            for cfg in registry.configs()
            for key in SECRET_AUTH_KEYS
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


def get_plex_config_folder() -> str:
    """Return the Plex config folder from user settings."""
    from ..settings_manager import get_settings_manager

    return get_settings_manager().plex_config_folder or "/plex"


def validate_path_under_any_server(file_path: str, allowed_roots: list[str]) -> str | None:
    """The normalised path of an existing file or folder inside one of ``allowed_roots``, else None.

    The caller checks which of the two it got: an Emby or Plex preview is a file, a Jellyfin one a folder.
    """
    path = path_under_roots(file_path, allowed_roots)
    if path is None or not (os.path.isfile(path) or os.path.isdir(path)):
        return None
    return path


def library_file(path: object, registry: Any) -> str | None:
    """A file inside a server library (and the media root), normalised; None for anything else."""
    if not isinstance(path, str) or not path.strip():
        return None
    safe = validate_path_under_any_server(path, library_roots(registry))
    if safe is None or not os.path.isfile(safe) or safe_resolve_within(safe, MEDIA_ROOT) is None:
        return None
    return safe


def job_title(label: str, library_name: str | None, libraries: list, paths: list) -> str:
    """A started job's title: the one sent, else ``<label>: N files``, ``<label>: N libraries`` or all libraries."""
    if (library_name or "").strip():
        return cast(str, library_name).strip()
    if paths:
        count = len(paths)
        return f"{label}: {count} file{'' if count == 1 else 's'}"
    if libraries:
        count = len(libraries)
        return f"{label}: {count} librar{'y' if count == 1 else 'ies'}"
    return f"{label}: all libraries"


def parse_job_request():
    """Read a "start a job" body: ``libraries`` or ``file_paths``, ``priority`` and ``library_name``.

    Returns:
        ``((libraries, paths, priority, library_name, data), None)``, or ``(None, response)`` for an invalid
        body or an unwritable config directory.
    """
    blocked = config_unwritable_response()
    if blocked is not None:
        return None, blocked
    data = read_json_object(may_be_empty=True)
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
    priority = read_priority(data, PRIORITY_LOW)
    library_name = data.get("library_name")
    if library_name is not None and not isinstance(library_name, str):
        return None, (jsonify({"error": "library_name must be a string"}), 400)
    paths = []
    for raw in file_paths:
        path = user_path_within(raw.strip(), MEDIA_ROOT)
        if path is None:
            return None, (jsonify({"error": f"{PATH_OUTSIDE_MEDIA_ROOT} ({raw.strip()})"}), 400)
        paths.append(path)
    libraries = [{"server_id": str(x["server_id"]), "library_id": str(x["library_id"])} for x in libraries]
    for pair in libraries:
        requested_server(pair["server_id"])  # 400 for a server that isn't configured
    return (libraries, paths, priority, library_name, data), None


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


def clear_manual_pause() -> list[str]:
    """Clear Pause all and, when nothing else holds the queue, start every job that waited.

    Admissions are prepared while the queue is still held, so the waiting jobs start in priority order.

    Returns:
        The reasons that still hold the queue (``quiet_hours`` for a Pause schedule); empty when it is running.
    """
    from ...jobs.admission import prepare_admissions
    from ...jobs.start import start_pending_jobs
    from ..settings_manager import get_settings_manager

    sm = get_settings_manager()
    job_manager = get_job_manager()
    prepare_admissions(job_manager, job_manager.get_pending_jobs())
    sm.processing_paused = False
    job_manager.emit_processing_paused_changed(sm.processing_paused)
    if not sm.processing_paused:
        start_pending_jobs()
    return sm.processing_pause_reasons


def check_servers_answer(queued: ReconcileQueued) -> tuple[Response, int]:
    """The answer to a Check servers request: ``POST /api/markers/reconcile`` and a Check servers job's Re-run.

    Args:
        queued: What ``run_markers_reconcile`` did.

    Returns:
        202 with ``{"job_id", "already_queued"}`` plus ``"paused": true`` when the job already there is paused, or
        200 with ``{"job_id": null, "reason"}`` when Intro & Credits is off on every server.
    """
    if queued.job_id is None:
        return jsonify({"job_id": None, "reason": "Intro & Credits is off on every server"}), 200
    body = {"job_id": queued.job_id, "already_queued": not queued.created}
    existing = get_job_manager().get_job(queued.job_id) if not queued.created else None
    if existing is not None and existing.paused:
        body["paused"] = True
    return jsonify(body), 202


def active_job_for(path: str) -> dict | None:
    """The queued or running job that works on ``path``: one started for it, or one whose worker has it now.

    Args:
        path: The file's local path.

    Returns:
        ``id``, ``kind``, ``status``, ``name`` (the job's title) and ``percent``, running jobs first; None when no job
        has it.
    """
    from ..job_details import job_file_paths
    from ..jobs import get_job_manager

    manager = get_job_manager()
    # A scan's config names no files, so only its workers' live rows say which ones it has.
    on_workers = {row.job_id for row in manager.get_worker_statuses() if row.current_file == path}
    found = []
    for job in manager.get_all_jobs():
        status = getattr(job.status, "value", job.status)
        if status not in _ACTIVE_STATUSES:
            continue
        cfg = job.config or {}
        listed = path in job_file_paths(job) or path in (cfg.get("webhook_paths") or [])
        in_progress = path == job.progress.current_file or path in job.progress.current_files
        if listed or in_progress or job.id in on_workers:
            found.append((status != "running", job))
    if not found:
        return None
    _pending, job = sorted(found, key=lambda pair: pair[0])[0]
    return {
        "id": job.id,
        "kind": job.kind,
        "status": getattr(job.status, "value", job.status),
        "name": job.library_name,
        "percent": round(float(job.progress.percent or 0.0), 1),
    }
