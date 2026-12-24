"""Job management and authentication API routes."""

import math
import os
import re
from concurrent.futures import ThreadPoolExecutor
from datetime import datetime
from typing import TYPE_CHECKING, Any, cast

from flask import Response, current_app, jsonify, request, session
from loguru import logger

from ...config import MAX_CPU_THREADS
from ...job_kinds import JOB_KIND_INTRO_CREDITS, JOB_KINDS
from ...results_versions.registry import redo_scope
from ...scan_filters import FILTER_CONFIG_KEYS, normalize_scan_filter_config
from ..auth import (
    api_token_required,
    get_auth_method,
    is_authenticated,
    regenerate_token,
    start_signed_in_session,
    validate_token,
)
from ..jobs import (
    PAUSED_BY_SCHEDULE,
    PRIORITY_NORMAL,
    RETRY_STATE_CONFIG_KEYS,
    SLOT_WAIT_SINCE,
    JobStatus,
    chapter_artifact_statuses,
    get_job_manager,
    is_user_visible_job,
)
from . import api
from ._helpers import (
    MEDIA_ROOT,
    PATH_OUTSIDE_MEDIA_ROOT,
    SERVER_NOT_FOUND,
    _ensure_gpu_cache,
    _param_to_bool,
    limit_failed_sign_ins,
    limiter,
    note_failed_sign_in,
    read_json_object,
    read_priority,
    refuse,
    user_path_within,
)
from .job_runner import _start_job_async

if TYPE_CHECKING:
    from ...markers.reconcile import ReconcileQueued
    from ..jobs import Job


def _parse_worker_request(data: dict) -> tuple[str, int] | tuple[None, tuple]:
    """Parse worker_type + count from a worker-scaling request body.

    Returns ``(worker_type, count)`` on success, or ``(None, (error_body, status))``
    on validation failure. Handles non-string/non-numeric inputs without
    raising — returning a 400 response shape instead so a malformed UI POST
    doesn't surface as an opaque 500.
    """
    raw_type = data.get("worker_type", "CPU")
    raw_count = data.get("count", 1)
    try:
        worker_type = str(raw_type).upper()
    except Exception:
        return None, ({"error": "worker_type must be a string"}, 400)
    try:
        count = int(raw_count)
    except (TypeError, ValueError):
        return None, ({"error": f"count must be an integer (got {raw_count!r})"}, 400)
    if count <= 0:
        return None, ({"error": "count must be greater than 0"}, 400)
    if worker_type not in {"GPU", "CPU"}:
        return None, ({"error": "Invalid worker_type"}, 400)
    return worker_type, count


def _requested_server(server_id: str | None) -> tuple[str | None, str | None, str | None]:
    """The ``(id, name, type)`` of the server a request names, or three Nones when it names none (every server).

    An id that isn't configured ends the request with a 400: without its pin the job would publish to servers the
    caller didn't ask for.
    """
    if not server_id:
        return None, None, None
    from ..settings_manager import get_settings_manager

    servers = get_settings_manager().get("media_servers") or []
    entry = next((e for e in servers if isinstance(e, dict) and e.get("id") == server_id), None)
    if entry is None:
        refuse(SERVER_NOT_FOUND)
    return (
        entry.get("id"),
        entry.get("name") or entry.get("id"),
        (entry.get("type") or "").lower() or None,
    )


def _infer_server_from_library_id(library_id: str) -> tuple[str | None, str | None, str | None]:
    """Find the configured media server that owns ``library_id``.

    Returns (server_id, server_name, server_type) or (None, None, None)
    when the id matches no configured library OR when two or more
    enabled servers share the same library id (Plex assigns library
    ids sequentially per-server starting at "1", so multi-Plex installs
    almost always have id collisions — silently picking the first
    match was the cause of issue #244's wrong-server scans).

    Used by the manual job creation path to attribute single-library
    jobs to their server even when the caller didn't pass server_id
    (older /Start New Job submissions and any external API caller
    that sends only library_ids). Modern UI sends ``server_id``
    explicitly; the inference is a fallback for un-updated clients and
    must refuse rather than guess when it can't disambiguate.

    Disabled servers don't compete for the id — they're off-air and
    can't satisfy a job either way.
    """
    if not library_id:
        return None, None, None
    needle = str(library_id)
    try:
        from ..settings_manager import get_settings_manager

        raw = get_settings_manager().get("media_servers") or []
    except Exception:
        return None, None, None
    if not isinstance(raw, list):
        return None, None, None
    matches: list[dict] = []
    for entry in raw:
        if not isinstance(entry, dict) or not entry.get("enabled", True):
            continue
        for lib in entry.get("libraries") or []:
            if isinstance(lib, dict) and str(lib.get("id") or "") == needle:
                matches.append(entry)
                break  # one library match per server is enough
    if len(matches) != 1:
        # Zero matches → unknown id. Multiple → ambiguous (multi-Plex
        # id collision); refuse to guess so the caller / UI is forced
        # to pass server_id explicitly.
        return None, None, None
    entry = matches[0]
    return (
        entry.get("id"),
        entry.get("name") or entry.get("id"),
        (entry.get("type") or "").lower() or None,
    )


def _infer_server_from_library_ids(
    library_ids: list[str],
) -> tuple[str | None, str | None, str | None]:
    """Infer a single-server scope from a list of selected library ids.

    If every ``library_id`` in the list maps to the same configured
    server, return that server's attribution tuple so the caller can
    pin the dispatch. Returns ``(None, None, None)`` when the list is
    empty, when any id is unknown, or when the ids span multiple
    servers (mixed selection → unpinned peer-equal dispatch is the
    correct fall-back behaviour).

    This is the multi-library generalisation of
    :func:`_infer_server_from_library_id`. Without it, picking three
    Plex libraries (e.g. Movies + Sports + TV Shows) leaves
    ``server_id`` unset, ``server_id_filter`` propagates as ``None``,
    and the multi-server dispatcher fans out every file to Emby and
    Jellyfin too — which surprised a user who expected
    "selected Plex libraries" to mean "only touch Plex".
    """
    if not library_ids:
        return None, None, None
    first = _infer_server_from_library_id(library_ids[0])
    if not first[0]:
        return None, None, None
    for lid in library_ids[1:]:
        sid, _, _ = _infer_server_from_library_id(lid)
        if sid != first[0]:
            return None, None, None
    return first


@api.route("/auth/status")
def auth_status():
    """Check authentication status and auth method."""
    return jsonify(
        {
            "authenticated": is_authenticated(),
            "auth_method": get_auth_method(),
        }
    )


@api.route("/auth/login", methods=["POST"])
@limit_failed_sign_ins("10 per minute")
def api_login():
    """Sign in with the access token."""
    data = read_json_object()
    token = data.get("token", "")

    if isinstance(token, str) and validate_token(token):
        start_signed_in_session()
        return jsonify({"success": True})

    note_failed_sign_in()
    return jsonify({"success": False, "error": "Invalid access token"}), 401


@api.route("/auth/logout", methods=["POST"])
def api_logout():
    """API logout endpoint."""
    session.clear()
    return jsonify({"success": True})


def _token_env_controlled_response() -> tuple[Response, int] | None:
    """The 409 for changing a token that ``WEB_AUTH_TOKEN`` sets (the variable always wins); None otherwise."""
    from ..auth import is_token_env_controlled

    if not is_token_env_controlled():
        return None
    return jsonify(
        {
            "success": False,
            "error": (
                "The access token is currently set by the WEB_AUTH_TOKEN environment variable. "
                "Remove that variable from your docker-compose / docker run command and restart "
                "the container before setting a custom access token from the UI."
            ),
        }
    ), 409


@api.route("/token/regenerate", methods=["POST"])
@api_token_required
def api_regenerate_token():
    """Replace the access token and answer with the new one, the only time it is shown.

    The session is cleared, so every open tab has to sign in with it. 409 when ``WEB_AUTH_TOKEN`` sets the token.
    """
    refused = _token_env_controlled_response()
    if refused is not None:
        return refused
    new_token = regenerate_token()
    session.clear()
    response = jsonify({"success": True, "token": new_token})
    response.headers["Cache-Control"] = "no-store"
    return response


@api.route("/token/set", methods=["POST"])
@api_token_required
def api_set_token():
    """Set a custom authentication token (post-setup).

    Requires the existing valid token in ``X-Auth-Token`` (enforced by
    ``@api_token_required``) so a passive observer can't take over the app
    by hitting this endpoint. Body shape mirrors the setup endpoint:
    ``{token, confirm_token}``. Validates length >=8 and rejects when
    ``WEB_AUTH_TOKEN`` env var is set (env always wins; tell the user to
    remove it first).

    On success the session is cleared so all open browser tabs land on the
    login page and have to re-enter the new token — same behaviour as
    /api/token/regenerate.
    """
    from ..auth import set_auth_token

    refused = _token_env_controlled_response()
    if refused is not None:
        return refused

    data = read_json_object()
    new_token = str(data.get("token") or "").strip()
    confirm_token = str(data.get("confirm_token") or "").strip()

    if not new_token:
        return jsonify({"success": False, "error": "Access token is required."}), 400
    if new_token != confirm_token:
        return jsonify({"success": False, "error": "Access tokens do not match."}), 400

    result = set_auth_token(new_token)
    if not result.get("success"):
        return jsonify(result), 400

    session.clear()
    masked = "****" + new_token[-4:] if len(new_token) > 4 else "****"
    return jsonify({"success": True, "token": masked})


# ============================================================================
# API Routes - Jobs
# ============================================================================


def _job_rows(
    jobs: list, configs: list | None = None, scopes: dict | None = None, path_cache: dict | None = None
) -> list[dict]:
    """The jobs as the Jobs page reads them: each job's fields plus ``library_names``, the libraries it covers
    (``job_details.job_library_names``; empty where its config names none)."""
    rows = [j.to_dict() for j in jobs]
    try:
        from ..job_details import job_file_paths, job_library_names, job_library_scope, saved_server_configs
        from ..settings_manager import get_settings_manager

        if configs is None:
            configs = saved_server_configs(get_settings_manager().get("media_servers"))
        selections = {j.id: job_file_paths(j) for j in jobs if j.config.get("file_paths_ref")}
        names = [job_library_names(j, configs, selections.get(j.id)) for j in jobs]
        associations = [
            scopes[j.id]
            if scopes is not None and j.id in scopes
            else job_library_scope(j, configs, path_cache, selections.get(j.id))
            for j in jobs
        ]
    except Exception as exc:
        # A library tag is a label: an unreadable server config must not empty the queue.
        logger.debug("Couldn't work out the jobs' libraries: {}: {}", type(exc).__name__, exc)
        names = [[] for _ in jobs]
        associations = [[] for _ in jobs]
    for row, library_names, library_scope in zip(rows, names, associations, strict=True):
        row["library_names"] = library_names
        row["library_scope"] = library_scope
    return rows


# What a job's saved ``source`` is called in the Jobs search; the badge on the row (app.js) uses the same names.
_SOURCE_LABELS = {
    "plex": "Plex Direct",
    "emby": "Emby Webhook",
    "jellyfin": "Jellyfin Webhook",
    "custom": "Custom Webhook",
    "scheduled": "Scheduled",
    "schedule": "Scheduled",
    "recently_added": "Recently Added",
    "scheduled_recently_added": "Scheduled scan",
    "theintrodb_recheck": "TheIntroDB recheck",
    "version_rerun": "App update",
    "library_health": "Library Health",
    "manual": "Manual",
    "inspector": "Inspector",
    "inspector_season": "Inspector",
    "reconcile": "Check servers",
    "results_versions": "Redo older results",
    "retry": "Retry",
    "verify": "Check",
}


def _filter_jobs_by_query(
    jobs: list, query: str, configs: list | None = None, scopes: dict | None = None, path_cache: dict | None = None
) -> list:
    """Match queue labels across all pages without consulting media servers."""
    from ..job_details import job_library_names, job_library_scope, saved_server_configs
    from ..settings_manager import get_settings_manager

    if configs is None:
        try:
            configs = saved_server_configs(get_settings_manager().get("media_servers"))
        except Exception as exc:
            logger.debug("Couldn't load server labels for job search: {}", type(exc).__name__)
            configs = []
    server_names = {cfg.id: cfg.name for cfg in configs}
    if scopes is None:
        scopes = {}
    if path_cache is None:
        path_cache = {}
    kind_labels = {
        "previews": "Video previews",
        "intro_credits": "Intro & Credits",
        "loudness": "Plex loudness",
        "voice": "Plex voice activity",
    }
    matched = []
    for job in jobs:
        cfg = job.config or {}
        labels = [job.id, job.library_name, job.server_name, job.server_type, job.kind]
        labels.extend((kind_labels.get(job.kind, ""), _SOURCE_LABELS.get(cast(str, cfg.get("source")), "")))
        labels.extend(job_library_names(job, configs))
        if job.id not in scopes:
            scopes[job.id] = job_library_scope(job, configs, path_cache)
        for pair in scopes[job.id]:
            labels.extend((pair["server_name"], pair["library_name"]))
        labels.append(server_names.get(job.server_id, ""))
        labels.extend(cfg.get(key, "") for key in ("source", "webhook_source", "title"))
        for pair in cfg.get("libraries") or []:
            if isinstance(pair, dict):
                labels.append(server_names.get(str(pair.get("server_id") or ""), ""))
        for publisher in job.publishers or []:
            if isinstance(publisher, dict):
                labels.extend(publisher.get(key, "") for key in ("server_name", "server_type"))
        if any(query in str(label or "").casefold() for label in labels):
            matched.append(job)
    return matched


@api.route("/jobs")
@api_token_required
def get_jobs() -> Any:
    """Get jobs with optional pagination.

    Query params:
        page: Page number (default 1). Use 0 to return all jobs unpaginated.
        per_page: Items per page (default 50, max 200).
        status: Optional active, running, pending, completed, failed, cancelled, paused, or chapter_warnings filter.
        q: Optional case-insensitive search of job, library, source and server labels.
        kind: Optional previews, intro_credits, loudness, or voice filter.
        server_id: Originating or selected/path-associated server, not publication success.
        library_server_id, library_id: An exact server/library pair; both are required.
        include_retry_attempts: Set to ``1`` to include per-attempt retry
            Jobs (``config.is_retry_attempt``) in the response. Default
            is to hide them so the dashboard shows ONE row per file
            (the chain row); per-attempt drill-down is accessible from
            the chain row's modal via ``/jobs/<chain_id>/attempts``.

    Returns:
        JSON with ``jobs`` list and pagination metadata (``total``, ``page``,
        ``per_page``, ``pages``).

    """
    try:
        job_manager = get_job_manager()
        all_jobs = job_manager.get_all_jobs()
        from ..job_details import job_has_chapter_warning, job_library_scope, saved_server_configs
        from ..settings_manager import get_settings_manager

        try:
            configs = saved_server_configs(get_settings_manager().get("media_servers"))
        except Exception as exc:
            logger.debug("Couldn't load saved job filter labels: {}", type(exc).__name__)
            configs = []
        scopes: dict[str, list[dict]] = {}
        path_cache: dict = {}

        def scope(job: "Job") -> list[dict]:
            if job.id not in scopes:
                scopes[job.id] = job_library_scope(job, configs, path_cache)
            return scopes[job.id]

        server_options = {cfg.id: {"id": cfg.id, "name": cfg.name, "type": cfg.type.value} for cfg in configs}
        for job in all_jobs:
            if job.server_id and job.server_id not in server_options:
                server_options[job.server_id] = {
                    "id": job.server_id,
                    "name": job.server_name or job.server_id,
                    "type": job.server_type or "",
                }
        filter_options = {
            "servers": list(server_options.values()),
            "libraries": [
                {"id": str(lib.id), "name": lib.name, "server_id": cfg.id, "server_name": cfg.name}
                for cfg in configs
                for lib in cfg.libraries
            ],
        }

        include_attempts = request.args.get("include_retry_attempts") == "1"
        if not include_attempts:
            # Hide retry firings — they're visible only via the chain
            # Job's modal Attempts dropdown. The visibility rule lives
            # in ``jobs.is_user_visible_job`` so the Job Statistics KPI
            # tile (``JobManager.get_stats``) and this list stay in lock-step;
            # otherwise discussion #239 repeats — the queue collapses
            # children but the KPI keeps counting them.
            all_jobs = [j for j in all_jobs if is_user_visible_job(j)]

        # This is a history notice, independent of the current page or queue filters.
        chapter_warning_count = sum(job_has_chapter_warning(job) for job in all_jobs)
        status_filter = (request.args.get("status") or "").strip().lower()
        if status_filter and status_filter != "all":
            if status_filter == "active":
                all_jobs = [j for j in all_jobs if j.status in (JobStatus.PENDING, JobStatus.RUNNING)]
            elif status_filter == "chapter_warnings":
                all_jobs = [j for j in all_jobs if job_has_chapter_warning(j)]
            elif status_filter == "paused":
                all_jobs = [j for j in all_jobs if j.status in (JobStatus.PENDING, JobStatus.RUNNING) and j.paused]
            elif status_filter in {status.value for status in JobStatus}:
                all_jobs = [j for j in all_jobs if j.status.value == status_filter]
            else:
                return jsonify({"error": "Invalid job status filter"}), 400
        query = (request.args.get("q") or "").strip().casefold()
        if query:
            all_jobs = _filter_jobs_by_query(all_jobs, query, configs, scopes, path_cache)

        kind = (request.args.get("kind") or "").strip()
        if kind:
            if kind not in JOB_KINDS:
                return jsonify({"error": "Invalid job type filter"}), 400
            all_jobs = [job for job in all_jobs if job.kind == kind]
        server_id = (request.args.get("server_id") or "").strip()
        library_server_id = (request.args.get("library_server_id") or "").strip()
        library_id = (request.args.get("library_id") or "").strip()
        if bool(library_server_id) != bool(library_id):
            return jsonify({"error": "Library filtering requires both library_server_id and library_id"}), 400
        if server_id:
            all_jobs = [
                job
                for job in all_jobs
                if job.server_id == server_id
                or str(job.config.get("server_id") or "") == server_id
                or any(pair["server_id"] == server_id for pair in scope(job))
            ]
        if library_id:
            all_jobs = [
                job
                for job in all_jobs
                if any(
                    pair["server_id"] == library_server_id and pair["library_id"] == library_id for pair in scope(job)
                )
            ]

        running = [j for j in all_jobs if j.status == JobStatus.RUNNING]
        pending = sorted(
            (j for j in all_jobs if j.status == JobStatus.PENDING),
            key=lambda j: (j.priority, j.created_at or ""),
        )
        terminal = sorted(
            (j for j in all_jobs if j.status in (JobStatus.COMPLETED, JobStatus.FAILED, JobStatus.CANCELLED)),
            key=lambda j: j.completed_at or j.created_at or "",
            reverse=True,
        )
        sorted_jobs = running + pending + terminal

        page = request.args.get("page", 1, type=int)
        per_page = min(request.args.get("per_page", 50, type=int), 200)
        per_page = max(per_page, 1)

        total = len(sorted_jobs)

        if page == 0:
            return jsonify(
                {
                    "jobs": _job_rows(sorted_jobs, configs, scopes, path_cache),
                    "filter_options": filter_options,
                    "chapter_warning_count": chapter_warning_count,
                    "total": total,
                    "page": 0,
                    "per_page": total,
                    "pages": 1,
                }
            )

        page = max(page, 1)
        pages = max(math.ceil(total / per_page), 1)
        start = (page - 1) * per_page
        page_jobs = sorted_jobs[start : start + per_page]

        return jsonify(
            {
                "jobs": _job_rows(page_jobs, configs, scopes, path_cache),
                "filter_options": filter_options,
                "chapter_warning_count": chapter_warning_count,
                "total": total,
                "page": page,
                "per_page": per_page,
                "pages": pages,
            }
        )
    except Exception:
        logger.exception(
            "Could not load the jobs list for the dashboard. "
            "The Jobs page will show empty until this is resolved: running jobs are unaffected. "
            "The traceback above identifies the cause; if it persists, please open a GitHub issue "
            "with these lines."
        )
        return jsonify({"error": "Couldn't load jobs", "jobs": []}), 500


@api.route("/jobs/<job_id>")
@api_token_required
def get_job(job_id):
    """Get a specific job."""
    job_manager = get_job_manager()
    job = job_manager.get_job(job_id)
    if job:
        return jsonify(job.to_dict())
    return jsonify({"error": "Job not found"}), 404


def _saved_number(config: dict, key: str) -> int:
    """A whole number from a job's saved config; 0 when it's missing or damaged (a hand-edited or half-written row)."""
    try:
        return int(config.get(key) or 0)
    except (TypeError, ValueError, OverflowError):
        return 0


@api.route("/jobs/<chain_id>/attempts")
@api_token_required
def get_chain_attempts(chain_id: str) -> Any:
    """Return the full lifecycle of a retry chain for the modal Attempts dropdown.

    The chain row IS the originating dispatch Job (same UUID). Each
    retry attempt is a separate Job with ``is_retry=True`` and
    ``parent_job_id == chain_id``; those Jobs are hidden from /api/jobs
    but surfaced here as the chain's lineage.

    Returns:
        ``{"chain_id": str, "attempts": [{...metadata}], "max_attempts": int}``
        with the originating dispatch as the first entry
        (``retry_attempt: 0``, ``is_originating: true``) followed by
        each retry Job sorted by ``retry_attempt`` ascending.
        404 if ``chain_id`` is not a retry-chain Job.
    """
    job_manager = get_job_manager()
    chain = job_manager.get_job(chain_id)
    if chain is None or not chain.config.get("is_retry_chain"):
        return jsonify({"error": "Not a retry-chain job"}), 404

    # Post-2026-05-13 retry children: ``is_retry=True`` + ``parent_job_id``.
    # Legacy children (created by the deleted per-file retry queue):
    # ``is_retry_attempt=True`` + ``parent_chain_id``. Walk both so the
    # Attempts modal still works for chains created before the refactor.
    # Dedup by Job ID guards against a row that happens to carry both
    # flag pairs (migration path overlap).
    def _is_child(j):
        cfg = j.config or {}
        if cfg.get("is_retry") and cfg.get("parent_job_id") == chain_id:
            return True
        if cfg.get("is_retry_attempt") and cfg.get("parent_chain_id") == chain_id:
            return True
        return False

    seen_child_ids: set[str] = set()
    children = []
    for j in job_manager.get_all_jobs():
        if _is_child(j) and j.id not in seen_child_ids:
            seen_child_ids.add(j.id)
            children.append((_saved_number(j.config, "retry_attempt"), j))
    children.sort(key=lambda child: (child[0], child[1].created_at or ""))

    def _duration_sec(j, end_iso: str | None = None) -> float | None:
        # Wall-clock time from job creation to terminal state. Used
        # in the dropdown option label so the user can see at a glance
        # which attempt was a 30s nope vs a 5min real publish.
        # ``end_iso`` overrides completed_at: Run 1 ended when retry 1 was spawned, not when the chain finished.
        end_value = end_iso or j.completed_at
        if not end_value or not j.created_at:
            return None
        try:
            start = datetime.fromisoformat(j.created_at)
            end = datetime.fromisoformat(end_value)
            return max(0.0, (end - start).total_seconds())
        except (TypeError, ValueError):
            return None

    # Retry eligibility is shared with the scheduler; a failed chapter attempt may be retryable.
    from ...job_kinds import JOB_KIND_LOUDNESS, JOB_KIND_VOICE
    from ...loudness.job import NOT_IN_LIBRARY, WAITING
    from ...processing.retry_queue import publisher_needs_retry, publisher_retry_count
    from ...voice import job as voice_job

    def _pending_servers(job_obj) -> list[dict]:
        """Derive the list of per-server "still pending" counts from
        the job's ``publishers`` snapshot.

        Returns an empty list when nothing is pending. Each entry:
        ``{"server_id", "server_name", "server_type", "count"}``.
        The frontend renders one badge per entry on the matching
        attempt pill so the user sees "Jellyfin was the holdout"
        without opening per-attempt logs.

        Defensive against malformed ``publishers`` entries — the field
        is typed ``list[dict]`` but persisted to disk, so a partial
        write or hand-edited row could surface non-dict elements that
        would raise ``AttributeError`` on ``.get()`` and 500 the whole
        ``/attempts`` response. Skip those entries quietly.
        """
        rows: list[dict] = []
        for pub in (job_obj.publishers or []) if job_obj else []:
            if not isinstance(pub, dict):
                continue
            counts = pub.get("counts") or {}
            if not isinstance(counts, dict):
                continue
            if job_obj.kind == JOB_KIND_LOUDNESS:
                n = sum(counts.get(status, 0) for status in (WAITING, NOT_IN_LIBRARY))
            elif job_obj.kind == JOB_KIND_VOICE:
                n = sum(counts.get(status, 0) for status in (voice_job.WAITING, voice_job.NOT_IN_LIBRARY))
            else:
                n = publisher_retry_count(pub)
            if n > 0:
                rows.append(
                    {
                        "server_id": pub.get("server_id"),
                        "server_name": pub.get("server_name"),
                        "server_type": (pub.get("server_type") or "").lower(),
                        "count": int(n),
                    }
                )
        return rows

    attempts: list[dict] = []

    # First entry: the originating dispatch == the chain Job itself.
    # Selecting it in the dropdown loads /api/jobs/<chain_id>/logs,
    # which serves the original dispatch's log file (FFmpeg + Plex/Emby
    # publish lines + the PUBLISHED_PENDING_REGISTRATION message
    # that triggered the chain). The chain's status field reflects
    # the WHOLE lifecycle (PENDING while between firings, RUNNING
    # during a firing, COMPLETED when chain succeeds, FAILED on
    # exhaustion), so the dropdown label shows the right glyph.
    #
    # ``pending_servers`` is unconditionally empty on the originating
    # entry: the chain head's ``publishers`` snapshot is refreshed at
    # terminal (Hook 3 in job_runner.py), so by the time the user
    # looks it reflects post-retry truth, not what was pending after
    # the initial dispatch. The "why" lives on the retry pills and
    # the chain-summary subtitle; reconstructing the initial pending
    # state isn't worth the complexity.
    attempts.append(
        {
            "id": chain.id,
            "retry_attempt": 0,
            "status": chain.status.value if hasattr(chain.status, "value") else str(chain.status),
            "created_at": chain.created_at,
            "started_at": chain.started_at,
            "completed_at": chain.completed_at,
            "error": chain.error,
            "duration_sec": _duration_sec(chain, end_iso=(chain.config or {}).get("retry_started_at")),
            "is_originating": True,
            "pending_servers": [],
        }
    )

    def _reconstruct_retry_reason(child_job, attempt_num: int) -> dict | None:
        """Best-effort backfill of ``retry_reason`` for legacy chains
        that ran before this field was persisted on config (the chain completed but the modal banner
        was blank because no child carried a structured reason).

        The chain head's per-file JSONL preserves the historical pending
        statuses for paths that reached the per-file orchestrator — the
        in-memory ``publishers`` ``best_per_path`` merge only affects
        display, not the JSONL — so we can rebuild ``pending_by_server``
        and ``stale_paths`` for those rows.

        Known limitation: ``unresolved`` is hard-coded to 0 because an
        unresolved path leaves NO JSONL row (the Plex resolver
        short-circuits before per-file dispatch). Legacy chains whose
        ONLY retry trigger was unresolved paths will still render a
        blank banner — there's no signal left to reconstruct from.
        Publisher-pending and stale-path triggers (the common cases)
        reconstruct correctly.

        Limited to ``retry_attempt == 1``: subsequent attempts would
        need temporal slicing of JSONL rows by ``ts`` against each
        child's ``started_at`` — brittle for the marginal value. The
        first child's reason captures the dominant signal for the vast
        majority of real chains (1-2 retries before terminal).
        """
        if attempt_num != 1:
            return None
        child_paths_raw = child_job.config.get("webhook_paths") or []
        child_paths = {p for p in child_paths_raw if isinstance(p, str)}
        pending_by_server: dict[str, int] = {}
        stale_paths = 0
        seen_files: set[str] = set()
        for fr in job_manager.get_file_results(chain.id, dedup_by_path=False):
            file_path = fr.get("file")
            if not file_path or file_path in seen_files:
                continue
            # The first row per file captures the ORIGINAL dispatch's
            # state — exactly the data that drove the retry decision.
            # Filter out files that aren't part of this child's scope so
            # a chain with 8 paths but only 2 retried doesn't surface
            # blockers from the 6 successful paths.
            if child_paths and file_path not in child_paths:
                continue
            seen_files.add(file_path)
            if fr.get("outcome") == "skipped_file_not_found":
                stale_paths += 1
                continue
            for s in fr.get("servers") or []:
                if publisher_needs_retry(s):
                    name = s.get("name") or "?"
                    pending_by_server[name] = pending_by_server.get(name, 0) + 1
        if not pending_by_server and stale_paths == 0:
            return None
        return {
            "unresolved": 0,
            "stale_paths": stale_paths,
            "pending_by_server": pending_by_server,
        }

    for attempt_num, j in children:
        # ``retry_reason`` is the structured trigger captured at spawn
        # time by ``job_runner._spawn_retry_job``. The modal's
        # "Retried Nx because…" banner derives its summary from these
        # entries — required because the live ``publishers`` snapshot
        # gets refreshed away from pending statuses once the chain
        # succeeds. For legacy children
        # without the field, fall back to a JSONL reconstruction so
        # historical chains in the DB don't render blank banners.
        retry_reason_value = j.config.get("retry_reason")
        if retry_reason_value is None:
            retry_reason_value = _reconstruct_retry_reason(j, attempt_num)
        attempts.append(
            {
                "id": j.id,
                "retry_attempt": attempt_num,
                "status": j.status.value if hasattr(j.status, "value") else str(j.status),
                "created_at": j.created_at,
                "started_at": j.started_at,
                "completed_at": j.completed_at,
                "error": j.error,
                "duration_sec": _duration_sec(j),
                "is_originating": False,
                "pending_servers": _pending_servers(j),
                "retry_reason": retry_reason_value,
            }
        )

    return jsonify(
        {
            "chain_id": chain_id,
            "max_attempts": int(chain.config.get("retry_max_attempts") or 0),
            "attempts": attempts,
        }
    )


def _config_unwritable_response():
    """Return a 503 (payload, status) tuple when /config isn't writable, else None.

    Starting a scan on a read-only /config lets FFmpeg burn CPU while every
    job-state persist to jobs.db fails and the UI looks frozen (issue #278).
    Refuse up front with the actionable fix instead. Returns ``None`` when
    the config dir is writable so callers can proceed.
    """
    from ..config_health import probe_config_health

    config_dir = current_app.config.get("CONFIG_DIR", "/config")
    health = probe_config_health(config_dir)
    if health["writable"]:
        return None
    logger.error(
        "Refusing to start a job: {} {}",
        health["detail"],
        health["hint"],
    )
    return jsonify({"error": health["detail"], "hint": health["hint"], "config_health": health}), 503


def _check_servers_answer(queued: "ReconcileQueued") -> tuple[Response, int]:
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


@api.route("/jobs", methods=["POST"])
@api_token_required
def create_job() -> Any:
    """Create a new job.

    Accepts any of (in priority order):
    * ``libraries: [{server_id, library_id}]`` — exact libraries, so the same id on two servers stays distinct.
      Picks on one server make a job pinned to it; picks on several servers make ONE unpinned job carrying the
      pairs, so a file shared by two servers is processed once and published to each owner.
    * ``library_ids: list[str]`` — flat ids, applied to whichever server the job runs on.
    * ``library_names: list[str]`` — back-compat from older clients.
    * ``library_id: str`` — back-compat single-library shape.
    """
    blocked = _config_unwritable_response()
    if blocked is not None:
        return blocked

    data = read_json_object()
    try:
        raw_config = normalize_scan_filter_config(data.get("config"))
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    pairs = data.get("libraries")
    if pairs is not None:
        if not isinstance(pairs, list) or not all(
            isinstance(x, dict) and str(x.get("server_id") or "").strip() and str(x.get("library_id") or "").strip()
            for x in pairs
        ):
            return jsonify({"error": "libraries must be a list of {server_id, library_id}"}), 400
        ids_by_server: dict[str, list[str]] = {}
        for pair in pairs:
            ids = ids_by_server.setdefault(str(pair["server_id"]).strip(), [])
            library_id = str(pair["library_id"]).strip()
            if library_id not in ids:
                ids.append(library_id)
        for sid in ids_by_server:
            _requested_server(sid)
        if len(ids_by_server) == 1:
            ((server_id, ids),) = ids_by_server.items()
            job = _create_scan_job(data, raw_config, [], server_id, ids, data.get("library_name", ""))
            return jsonify(job.to_dict()), 201
        if ids_by_server:
            picks = [{"server_id": sid, "library_id": lid} for sid, ids in ids_by_server.items() for lid in ids]
            job = _create_scan_job(data, raw_config, [], None, [], "", picks=picks)
            return jsonify(job.to_dict()), 201

    library_ids = _text_list(data, "library_ids")
    library_names = _text_list(data, "library_names")
    if not library_ids and not library_names:
        single = data.get("library_id")
        if single:
            library_ids = [str(single)]

    job = _create_scan_job(
        data, raw_config, library_names, data.get("server_id"), library_ids, data.get("library_name", "")
    )
    return jsonify(job.to_dict()), 201


def _text_list(data: dict, field: str) -> list[str]:
    """A body field that holds a list of text values, empty when it isn't sent; a JSON 400 for anything else."""
    values = data.get(field)
    if values is None:
        return []
    if not isinstance(values, list) or not all(isinstance(value, str) for value in values):
        refuse(f"{field} must be a list of text values")
    return values


def _create_scan_job(
    data: dict,
    raw_config: dict,
    library_names: list[str],
    requested_server_id: str | None,
    library_ids: list[str],
    library_name: str,
    picks: list[dict[str, str]] | None = None,
):
    """Create and start one library-scan job, pinned to ``requested_server_id`` when given.

    ``picks`` (exact ``{server_id, library_id}`` pairs on several servers) make an unpinned job that scans each
    server's own libraries.
    """
    priority = read_priority(data, PRIORITY_NORMAL)
    server_id, server_name, server_type = _requested_server(requested_server_id)

    # With no server_id but libraries from a single server, infer it so the Jobs row gets a server chip and
    # publishing is scoped to that server (otherwise the multi-server fan-out also publishes to Emby/Jellyfin
    # servers owning the same files). Library ids spanning several servers stay unpinned.
    if not server_id and library_ids:
        server_id, server_name, server_type = _infer_server_from_library_ids(library_ids)

    # Job.library_id is a display field — keep it for the single-library case
    # so the existing UI shows the ID, otherwise leave it None and let
    # library_name carry the human label (e.g. "3 Libraries").
    display_library_id = library_ids[0] if len(library_ids) == 1 else None

    # Allow-list of config keys the API accepts as job overrides. Anything
    # else (notably credentials like ``plex_token`` / ``plex_url`` /
    # ``plex_config_folder``, or ``ffmpeg_path``) is dropped before the job
    # is saved: revival, resume and Reprocess replay the saved config as
    # overrides, so a key saved here would reach the worker's Config later.
    _ALLOWED_OVERRIDES = {
        *FILTER_CONFIG_KEYS,
        "force_generate",
        "regenerate_thumbnails",
        "redo_older",
        "sort_by",
        "selected_libraries",
        "selected_library_ids",
    }
    config_overrides = {k: v for k, v in raw_config.items() if k in _ALLOWED_OVERRIDES}
    if "redo_older" in config_overrides:
        config_overrides["redo_older"] = redo_scope(config_overrides["redo_older"])
    dropped = sorted(str(k) for k in raw_config if k not in _ALLOWED_OVERRIDES)
    if dropped:
        logger.warning("New job: ignored config key(s) a job can't set: {!r}", dropped)
    if picks:
        config_overrides["libraries"] = picks
    elif library_ids:
        config_overrides["selected_library_ids"] = library_ids
    elif library_names:
        config_overrides["selected_libraries"] = library_names
    else:
        config_overrides["selected_libraries"] = []
    if server_id:
        # Pin the dispatcher to this server only — handled in job_runner.
        config_overrides["server_id"] = server_id

    job_manager = get_job_manager()
    job = job_manager.create_job(
        library_id=display_library_id,
        library_name=library_name,
        config=dict(config_overrides),
        priority=priority,
        server_id=server_id,
        server_name=server_name,
        server_type=server_type,
    )

    _start_job_async(job.id, config_overrides)
    return job


@api.route("/jobs/manual", methods=["POST"])
@api_token_required
def create_manual_job() -> Any:
    """Create a job that processes specific file paths.

    Accepts a JSON body with ``file_paths`` (list of absolute media paths)
    and optional ``force_regenerate`` and ``redo_older`` (a list of feature keys,
    ``results_versions.registry.FEATURES``: redo only what an earlier results
    version made for those features) options.  Paths are validated against
    MEDIA_ROOT to prevent directory traversal.

    Returns:
        201 with job dict on success, 400 on validation failure.

    """
    blocked = _config_unwritable_response()
    if blocked is not None:
        return blocked

    data = read_json_object()
    raw_paths = data.get("file_paths") or []
    if not isinstance(raw_paths, list):
        return jsonify({"error": "file_paths must be a list of paths"}), 400
    force_regenerate = _param_to_bool(data.get("force_regenerate"), False)
    redo_older = redo_scope(data.get("redo_older"))
    priority = read_priority(data, PRIORITY_NORMAL)

    if not raw_paths:
        return jsonify({"error": "file_paths is required and must not be empty"}), 400

    paths: list[str] = []
    for raw in raw_paths:
        path_str = str(raw).strip()
        if not path_str:
            continue
        path = user_path_within(path_str, MEDIA_ROOT)
        if path is None:
            return jsonify({"error": f"{PATH_OUTSIDE_MEDIA_ROOT} ({path_str})"}), 400
        paths.append(path)

    if not paths:
        return jsonify({"error": "No valid file paths provided"}), 400

    if len(paths) == 1:
        label = f"Manual: {os.path.basename(paths[0])}"
    else:
        label = f"Manual: {len(paths)} files"

    server_id, server_name, server_type = _requested_server(data.get("server_id"))

    # The saved config carries the pin too: a restart before the job's thread starts revives the job from it.
    config_overrides = {
        "webhook_paths": paths,
        "force_generate": force_regenerate,
        **({"redo_older": redo_older} if redo_older else {}),
        **({"server_id": server_id} if server_id else {}),
    }
    job = get_job_manager().create_job(
        library_name=label,
        config=dict(config_overrides),
        priority=priority,
        server_id=server_id,
        server_name=server_name,
        server_type=server_type,
    )
    _start_job_async(job.id, config_overrides)

    return jsonify(job.to_dict()), 201


_MEDIA_SEARCH_LIMIT = 25


@api.route("/media/search")
@api_token_required
@limiter.limit("20 per minute")
def media_search() -> Any:
    """Search enabled media servers for shows, movies and episodes.

    Powers the Manual Generation typeahead. Each hit carries its **local**
    container path(s) — shows resolve to their folder(s) (which the dispatcher
    later expands into episodes), movies/episodes to their file — so the user
    never has to know the server-vs-container path translation that trips up
    free-text entry.

    Query params:
        q: search string (min 2 chars).
        server_id: optional — restrict the search to one server (mirrors the
            Manual modal's "publish to which server" scope). Omitted/blank
            searches every enabled server.

    Returns JSON ``{"query", "results": [{kind, title, year, paths,
    child_count, servers: [{id, name, type}]}]}`` where identical hits from
    multiple servers are collapsed into one row whose ``servers`` lists each.
    """
    from ...servers import ServerRegistry
    from ...servers.base import MediaSuggestion
    from ...servers.ownership import apply_path_mappings
    from ..settings_manager import get_settings_manager

    query = (request.args.get("q") or "").strip()
    if len(query) < 2:
        return jsonify({"query": query, "results": [], "error": "Query must be at least 2 characters"}), 400

    scope_id = (request.args.get("server_id") or "").strip()

    settings = get_settings_manager()
    raw_servers = settings.get("media_servers") or []
    if not isinstance(raw_servers, list):
        raw_servers = []
    registry = ServerRegistry.from_settings(raw_servers)

    targets = []
    for cfg in registry.configs():
        if not cfg.enabled:
            continue
        if scope_id and cfg.id != scope_id:
            continue
        server = registry.get(cfg.id)
        if server is not None:
            targets.append((cfg, server))

    # Collapse hits for the same logical item that several servers report.
    # We merge by identity (kind + normalised title) rather than by exact path
    # set, because vendors describe the same show's folders differently: Plex
    # returns all disk folders in one row, Emby returns one merged folder, and
    # Jellyfin emits a separate Series row per folder. Keying on paths would
    # leave ~5 "Ben 10" rows across 3 servers (verified live, 3-server setup).
    # The merged row's ``paths`` is the UNION of every server's folders and its
    # ``servers`` lists each owner — so picking it once processes the whole show
    # and publishes to whoever owns each file.
    #
    # Year is NOT part of the key: vendors disagree on it (Plex reports
    # ProductionYear; Emby/Jellyfin frequently omit it → ``None``), so keying on
    # year would re-split the same show into one row per vendor — the exact
    # duplication this merge exists to kill. Instead each title bucket holds the
    # rows seen so far and a hit merges into the first row with a *compatible*
    # year (equal, or either side unknown); two genuinely different items that
    # share a title (e.g. a 1994 vs 2019 remake, both years known and differing)
    # still get their own rows.
    #
    # A clip is identified by its file: every phone has an IMG_0001, so equal titles say nothing.
    buckets: dict[tuple[str, str], list[dict]] = {}
    order: list[dict] = []

    def _norm_title(title: str) -> str:
        return re.sub(r"[^a-z0-9]+", "", (title or "").lower())

    def _local_paths(suggestion: MediaSuggestion, mappings: list[dict]) -> list[str]:
        # apply_path_mappings returns every plausible local candidate for a
        # multi-mount remote; keep them all so a show whose folder maps to
        # several local mounts isn't silently truncated to one.
        locals_: list[str] = []
        for remote in suggestion.remote_paths:
            if not remote:
                continue
            for local in apply_path_mappings(remote, mappings) or [remote]:
                if local not in locals_:
                    locals_.append(local)
        return locals_

    # Fan the per-server searches out concurrently — each vendor's search API
    # is a 2-3s network round-trip, so a sequential loop made a 3-server
    # typeahead feel sluggish (~8s). ThreadPoolExecutor.map preserves input
    # order, so the merge below stays deterministic regardless of which server
    # responds first; a server that errors yields ``None`` and is skipped.
    def _fetch(target: tuple) -> tuple:
        cfg, server = target
        try:
            return cfg, server.search_suggestions(query, limit=_MEDIA_SEARCH_LIMIT)
        except Exception as exc:
            logger.warning(
                "Media search on server {!r} failed ({}: {}). Other servers still return results; "
                "verify this server's URL/credentials on the Servers page.",
                cfg.name,
                type(exc).__name__,
                exc,
            )
            return cfg, None

    if targets:
        with ThreadPoolExecutor(max_workers=min(len(targets), 8)) as pool:
            fetched = list(pool.map(_fetch, targets))
    else:
        fetched = []

    for cfg, suggestions in fetched:
        if suggestions is None:
            continue
        mappings = list(cfg.path_mappings or [])
        server_tag = {"id": cfg.id, "name": cfg.name, "type": cfg.type.value}
        for sug in suggestions:
            paths = _local_paths(sug, mappings)
            if not paths:
                continue
            identity = paths[0] if sug.kind == "clip" else _norm_title(sug.title)
            bucket = buckets.setdefault((sug.kind, identity), [])
            row = next(
                (r for r in bucket if r["year"] is None or sug.year is None or r["year"] == sug.year),
                None,
            )
            if row is None:
                row = {
                    "kind": sug.kind,
                    "title": sug.title,
                    "year": sug.year,
                    "paths": list(paths),
                    "child_count": sug.child_count,
                    "servers": [server_tag],
                }
                bucket.append(row)
                order.append(row)
            else:
                for p in paths:
                    if p not in row["paths"]:
                        row["paths"].append(p)
                if not any(s["id"] == cfg.id for s in row["servers"]):
                    row["servers"].append(server_tag)
                # A vendor that reports year/episode-count fills in for one
                # (e.g. Jellyfin) that omits ProductionYear / RecursiveItemCount.
                if row["year"] is None and sug.year is not None:
                    row["year"] = sug.year
                if row["child_count"] is None and sug.child_count is not None:
                    row["child_count"] = sug.child_count

    results = list(order)

    # Drop episode rows whose show is already a result, UNLESS the user typed an
    # explicit S##E## (then they want that episode). Vendors disagree wildly on
    # episode volume for a plain show-name query — Plex/Jellyfin return one or
    # two, Emby's searchTerm returns every episode whose series name contains
    # the query (~25 "Ben 10" rows, verified live). Picking the show already
    # covers them, so the flood is pure noise under the show the user wants.
    typed_episode = bool(re.search(r"\bS\d{1,2}E\d{1,3}\b", query, re.IGNORECASE))
    if not typed_episode:
        show_titles = {_norm_title(r["title"]) for r in results if r["kind"] == "show"}
        ep_suffix = re.compile(r"\s+S\d{1,2}E\d{1,3}\b.*$", re.IGNORECASE)
        results = [
            r
            for r in results
            if not (r["kind"] == "episode" and _norm_title(ep_suffix.sub("", r["title"])) in show_titles)
        ]

    # Stable, predictable ordering: shows, then movies, clips and episodes, each
    # preserving per-server rank order.
    kind_rank = {"show": 0, "movie": 1, "clip": 2, "episode": 3}
    results.sort(key=lambda r: kind_rank.get(r["kind"], 9))
    return jsonify({"query": query, "results": results[:_MEDIA_SEARCH_LIMIT], "error": None})


@api.route("/jobs/chapter-warnings/dismiss", methods=["POST"])
@api_token_required
def dismiss_chapter_warnings() -> Any:
    """Hide the dashboard's chapter-issue banner for every job that raises it now.

    Later jobs with chapter issues are not marked, so they raise the banner again.

    Returns:
        ``{"dismissed": n}`` with the number of jobs marked.
    """
    job_manager = get_job_manager()
    dismissed = 0
    for job in job_manager.get_all_jobs():
        if job_manager.dismiss_chapter_warning(job.id):
            dismissed += 1
    return jsonify({"dismissed": dismissed})


_BULK_CANCEL_MAX = 500


@api.route("/jobs/<job_id>/cancel", methods=["POST"])
@api_token_required
def cancel_job(job_id):
    """Cancel a job."""
    job_manager = get_job_manager()
    job = job_manager.get_job(job_id)
    if not job:
        return jsonify({"error": "Job not found"}), 404

    updated = _cancel_job_by_user(job_manager, job_id)
    return jsonify((updated or job).to_dict())


def _cancel_job_by_user(job_manager, job_id: str):
    """Flag, log and cancel one job; shared by the single and bulk cancel routes.

    Args:
        job_manager: The job manager holding the job.
        job_id: Id of an existing job.

    Returns:
        The updated job, or None when the manager no longer has it.
    """
    job_manager.request_cancellation(job_id)
    job_manager.add_log(job_id, "WARNING - Cancellation requested by user")
    return job_manager.cancel_job(job_id)


@api.route("/jobs/cancel-bulk", methods=["POST"])
@api_token_required
def cancel_jobs_bulk() -> Any:
    """Cancel several queued or running jobs at once, as the row Cancel button would.

    Body: ``{"job_ids": ["<id>", ...]}`` with 1 to ``_BULK_CANCEL_MAX`` ids.
    Finished and unknown jobs are skipped.

    Returns:
        ``{"cancelled": [ids], "skipped": [{"id": id, "reason": str}]}``
    """
    data = read_json_object()
    job_ids = data.get("job_ids")
    if not isinstance(job_ids, list) or not job_ids or not all(isinstance(i, str) for i in job_ids):
        return jsonify({"error": "job_ids must be a non-empty list of job id strings"}), 400
    if len(job_ids) > _BULK_CANCEL_MAX:
        return jsonify({"error": f"At most {_BULK_CANCEL_MAX} jobs can be cancelled at once"}), 400

    job_manager = get_job_manager()
    cancelled: list[str] = []
    skipped: list[dict[str, str]] = []
    for job_id in dict.fromkeys(job_ids):
        _job, reason = job_manager.cancel_job_if_active(job_id)
        if reason:
            skipped.append({"id": job_id, "reason": reason})
        else:
            cancelled.append(job_id)
    return jsonify({"cancelled": cancelled, "skipped": skipped})


@api.route("/jobs/<job_id>/retry-now", methods=["POST"])
@api_token_required
def retry_now(job_id):
    """Fire the next pending retry attempt immediately.

    Operator action surfaced in the modal footer for chain heads whose
    back-off countdown is currently inflight. Without this the operator
    had to wait out the back-off (which deep in a chain is 15 min / 1 h)
    even when they knew the upstream server had caught up — typical
    case: Jellyfin's library scan completed but the chain is still
    waiting through the next scheduled retry.

    Mechanism: find the chain's pending retry child Job (is_retry=true,
    parent_job_id=chain, status=PENDING) and set ``force_fire_now`` on
    its config. The child's backoff-wait loop (job_runner.py:464-509)
    polls this flag each tick and breaks out early when set.

    Only valid on chain heads (``is_retry_chain``). Returns:
        200 + updated Job dict on successful fire
        404 when ``job_id`` is unknown
        400 when the job is not a chain head
        409 when no retry is currently pending (chain is terminal,
            cancelled, or between attempts but not awaiting a back-off)
    """
    job_manager = get_job_manager()
    job = job_manager.get_job(job_id)
    if not job:
        return jsonify({"error": "Job not found"}), 404
    if not job.config.get("is_retry_chain"):
        return jsonify({"error": "Not a retry-chain job"}), 400

    # Find the pending retry child for this chain. There should only
    # be ONE pending child at any time (the next scheduled attempt) —
    # the retry chain is serial.
    pending_child = None
    for j in job_manager.get_all_jobs():
        cfg = j.config or {}
        if cfg.get("is_retry") and cfg.get("parent_job_id") == job_id and j.status == JobStatus.PENDING:
            pending_child = j
            break

    if pending_child is None:
        return (
            jsonify(
                {
                    "error": "No pending retry to fire",
                    "hint": ("This retry already ran, was cancelled, or is running now. Refresh to see its state."),
                }
            ),
            409,
        )

    # Signal the pending child's backoff-wait loop to skip the rest of
    # its countdown. Merged into existing config so other fields are
    # preserved.
    new_cfg = dict(pending_child.config or {})
    new_cfg["force_fire_now"] = True
    job_manager.update_job_config(pending_child.id, new_cfg)

    # The child's wait loop only reacts on its next poll, and the chain head (the row the queue shows) keeps its
    # countdown until then, so stop the countdown on the head now.
    job_manager.update_progress(job_id, current_item="Retrying now", retry_eta=None)

    job_manager.add_log(job_id, "INFO - Retry started by you (Retry now)")
    return jsonify({"fired": True, "job_id": job_id, "retry_job_id": pending_child.id})


@api.route("/jobs/<job_id>/fire-webhook-now", methods=["POST"])
@api_token_required
def fire_webhook_now(job_id):
    """Skip the debounce window for a webhook-batch Job and dispatch
    immediately.

    Per-job equivalent of the legacy
    ``/api/webhooks/pending/<debounce_key>/fire-now`` endpoint. The row
    on the dashboard knows the ``job_id`` but not the in-memory
    ``debounce_key`` (which is a server+source composite), so this
    route does the lookup and delegates to the shared helper. Keeps
    the older debounce-key route working for any external callers.

    Returns:
        202 + ``{"fired": True, "job_id": ...}`` when the batch was
            cancelled-and-dispatched.
        404 when the Job exists but has no live pending batch (already
            fired, never had one, or container restart cleared the
            in-memory dict — the user just needs to refresh).
    """
    from ..webhooks import _fire_pending_batch_now, find_pending_batch_key_for_job

    job_manager = get_job_manager()
    job = job_manager.get_job(job_id)
    if not job:
        return jsonify({"error": "Job not found"}), 404

    debounce_key = find_pending_batch_key_for_job(job_id)
    if debounce_key is None:
        return (
            jsonify(
                {
                    "error": "No pending webhook batch to fire",
                    "hint": (
                        "The batch may have already started, or the app restarted after the "
                        "webhook arrived. Refresh the Dashboard to see its state."
                    ),
                }
            ),
            404,
        )

    if not _fire_pending_batch_now(debounce_key, job_id=job_id):
        # Race: another caller fired between the lookup and the
        # cancel. Return 404 so the frontend re-fetches.
        return jsonify({"error": "Batch already fired"}), 404

    job_manager.add_log(job_id, "INFO - Webhook batch started by you (Fire now)")
    return jsonify({"fired": True, "job_id": job_id, "debounce_key": debounce_key}), 202


@api.route("/jobs/<job_id>/pause", methods=["POST"])
@api_token_required
def pause_job(job_id):
    """Add this job's manual hold without changing global or schedule holds."""
    job_manager = get_job_manager()
    job = job_manager.get_job(job_id)
    if not job:
        return jsonify({"error": "Job not found"}), 404
    if not job_manager.request_pause(job_id):
        return jsonify({"error": "Only pending or running jobs can be paused"}), 409
    return jsonify(job_manager.get_job(job_id).to_dict())


@api.route("/jobs/<job_id>/resume", methods=["POST"])
@api_token_required
def resume_job(job_id):
    """Clear this job's manual hold, retaining its schedule and global holds."""
    job_manager = get_job_manager()
    job = job_manager.get_job(job_id)
    if not job:
        return jsonify({"error": "Job not found"}), 404
    from ..settings_manager import get_settings_manager

    if not job_manager.request_resume(job_id):
        return jsonify({"error": "Only pending or running jobs can be resumed"}), 409
    global_paused = bool(get_settings_manager().processing_paused)
    current = job_manager.get_job(job_id)
    if current.status == JobStatus.PENDING and not global_paused and not job_manager.is_pause_requested(job_id):
        _start_job_async(job_id, current.config)
    body = current.to_dict()
    body["processing_paused"] = global_paused
    return jsonify(body)


@api.route("/jobs/<job_id>/priority", methods=["POST"])
@api_token_required
def set_job_priority(job_id):
    """Update the dispatch priority of a job.

    Accepts JSON body: {"priority": "high"|"normal"|"low"} or {"priority": 1|2|3}.
    Anything else is a 400. Updates the job model and, if the job is running, the dispatcher tracker.
    """
    data = read_json_object()
    if "priority" not in data:
        return jsonify({"error": "priority is required"}), 400
    priority = read_priority(data, PRIORITY_NORMAL)

    job_manager = get_job_manager()
    job = job_manager.update_job_priority(job_id, priority)
    if not job:
        return jsonify({"error": "Job not found"}), 404

    from ..job_gate import get_job_gate

    get_job_gate().reprioritize(job_id, priority)
    if job.status == JobStatus.RUNNING:
        try:
            from ...jobs.dispatcher import get_dispatcher

            dispatcher = get_dispatcher()
            if dispatcher is not None:
                dispatcher.update_job_priority(job_id, priority)
        except Exception:
            logger.debug("Could not update dispatcher priority", exc_info=True)

    return jsonify(job.to_dict())


@api.route("/processing/state", methods=["GET"])
@api_token_required
def get_processing_state():
    """Return global processing pause state."""
    from ..settings_manager import get_settings_manager

    sm = get_settings_manager()
    return jsonify({"paused": sm.processing_paused, "reasons": sm.processing_pause_reasons})


@api.route("/processing/pause", methods=["POST"])
@api_token_required
def pause_processing():
    """Add a manual global processing hold, independent of each job's holds."""
    from ..settings_manager import get_settings_manager

    sm = get_settings_manager()
    job_manager = get_job_manager()
    sm.processing_paused = True
    job_manager.emit_processing_paused_changed(True)
    logger.info("Global processing paused")
    return jsonify({"paused": True})


@api.route("/processing/resume", methods=["POST"])
@api_token_required
def resume_processing():
    """Clear only the manual global hold and wake pending jobs when no global hold remains."""
    from ..settings_manager import get_settings_manager
    from .job_runner import resume_running_and_drain_pending

    sm = get_settings_manager()
    job_manager = get_job_manager()
    from ...jobs.admission import prepare_admissions

    prepare_admissions(job_manager, job_manager.get_pending_jobs())
    sm.processing_paused = False
    job_manager.emit_processing_paused_changed(sm.processing_paused)
    if not sm.processing_paused:
        logger.info("Manual global pause cleared")
        resume_running_and_drain_pending()
    return jsonify({"paused": sm.processing_paused, "reasons": sm.processing_pause_reasons})


def _change_saved_cpu_worker_count(worker_pool, delta: int) -> tuple[dict, int, int] | tuple[None, int, int]:
    """Add ``delta`` to the saved ``cpu_threads`` and resize the live pool to it, as a Settings save does.

    Saving it means the next Settings save (which always sends ``cpu_threads``) keeps this change. The read, the
    save and the resize all run under the settings lock, so two concurrent requests can't both start from the same
    count, and the pool is resized in the same order the counts were saved.

    Args:
        worker_pool: The shared WorkerPool.
        delta: Workers to add (positive) or remove (negative). The count doesn't go below 0, and a decrease
            from a count saved above ``MAX_CPU_THREADS`` (before the cap existed) lands on the maximum at most.

    Returns:
        ``(summary, previous, target)``: the pool's reconcile summary (``added``, ``removed``, ``deferred``,
        ``retiring``), the saved count before and the count now saved. ``summary`` is None, and nothing is saved,
        when adding would take the count above ``MAX_CPU_THREADS``.
    """
    from ..settings_manager import get_settings_manager

    with get_settings_manager().locked() as settings:
        previous = settings.cpu_threads
        target = max(0, previous + delta)
        if delta < 0:
            target = min(target, MAX_CPU_THREADS)
        elif target > MAX_CPU_THREADS:
            return None, previous, target
        settings.cpu_threads = target
        return worker_pool.reconcile_cpu_workers(target), previous, target


def _scale_group_for_legacy_request(data: dict, worker_type: str, delta: int):
    """Keep old scaling endpoints useful when their resource identifies one group member."""
    from ..settings_manager import get_settings_manager
    from .api_worker_groups import ScaleRefused, live_member_rows, reconcile_group_settings, scale_saved_group

    settings = get_settings_manager()
    if not isinstance(settings.get("worker_groups"), list):
        return None

    def finishing(group_id: str, member_id: str) -> int:
        row = live_member_rows(_get_shared_worker_pool()).get((group_id, member_id))
        return (row or {}).get("finishing", 0)

    with settings.locked():
        candidates = [
            (group, member)
            for group in settings.worker_groups
            for member in group["members"]
            if member["resource"] == worker_type.lower()
        ]
        requested_group = data.get("group_id")
        requested_member = data.get("member_id")
        if requested_group:
            candidates = [(g, m) for g, m in candidates if g["id"] == requested_group]
        if requested_member:
            candidates = [(g, m) for g, m in candidates if m["id"] == requested_member]
        if len(candidates) != 1:
            return jsonify(
                {
                    "error": "Choose a named worker group to scale under Workers",
                    "groups": sorted({g["id"] for g, _ in candidates}),
                    "members": [{"group_id": g["id"], "member_id": m["id"]} for g, m in candidates],
                }
            ), 409
        group, member = candidates[0]
        group_id, member_id = group["id"], member["id"]
        before = member["count"] if group["enabled"] else 0
        prior_finishing = finishing(group_id, member_id)
        try:
            scale_saved_group(group_id, delta=delta, member_id=member_id if len(group["members"]) > 1 else None)
        except ScaleRefused as exc:
            return jsonify({"error": str(exc), **exc.extra}), exc.status
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400
    warning = reconcile_group_settings(settings)
    response = {
        "success": True,
        "group_id": group_id,
        "member_id": member_id,
        "worker_type": worker_type,
        "requested": abs(delta),
    }
    if delta > 0:
        response["added"] = delta
    else:
        scheduled = min(before, -delta, max(0, finishing(group_id, member_id) - prior_finishing))
        response.update(
            {
                "removed": min(before, -delta) - scheduled,
                "scheduled_removal": scheduled,
                "unavailable": max(0, -delta - before),
            }
        )
    if warning:
        response["warning"] = warning
    return jsonify(response)


@api.route("/workers/add", methods=["POST"])
@api_token_required
def add_workers_global():
    """Add workers to the shared pool (not scoped to any job); a CPU change is saved as the CPU worker count."""
    data = read_json_object(may_be_empty=True)
    parsed_type, parsed_count = _parse_worker_request(data)
    if parsed_type is None:
        body, status = parsed_count
        return jsonify(body), status
    worker_type, count = parsed_type, parsed_count
    grouped = _scale_group_for_legacy_request(data, worker_type, count)
    if grouped is not None:
        return grouped

    worker_pool = _get_shared_worker_pool()
    if worker_pool is None:
        return jsonify({"error": "Worker pool is not available"}), 409

    if worker_type == "CPU":
        summary, previous, target = _change_saved_cpu_worker_count(worker_pool, count)
        if summary is None:
            return jsonify(
                {
                    "error": f"cpu_threads must be between 0 and {MAX_CPU_THREADS}; "
                    f"adding {count} to {previous} would make {target}"
                }
            ), 400
        added = count
    else:
        try:
            added = worker_pool.add_workers(worker_type, count)
        except ValueError as e:
            return jsonify({"error": str(e)}), 400

    return jsonify(
        {
            "success": True,
            "worker_type": worker_type,
            "requested": count,
            "added": added,
        }
    )


@api.route("/workers/remove", methods=["POST"])
@api_token_required
def remove_workers_global():
    """Remove workers from the shared pool (not scoped to any job); a CPU change is saved as the CPU worker count."""
    data = read_json_object(may_be_empty=True)
    parsed_type, parsed_count = _parse_worker_request(data)
    if parsed_type is None:
        body, status = parsed_count
        return jsonify(body), status
    worker_type, count = parsed_type, parsed_count
    grouped = _scale_group_for_legacy_request(data, worker_type, -count)
    if grouped is not None:
        return grouped

    worker_pool = _get_shared_worker_pool()
    if worker_pool is None:
        return jsonify({"error": "Worker pool is not available"}), 409

    if worker_type == "CPU":
        summary, previous, target = _change_saved_cpu_worker_count(worker_pool, -count)
        result = {
            "removed": summary["removed"],
            "scheduled": summary["deferred"],
            "unavailable": max(0, count - previous),
        }
    else:
        result = worker_pool.remove_workers(worker_type, count)
    return jsonify(
        {
            "success": True,
            "worker_type": worker_type,
            "requested": count,
            "removed": result.get("removed", 0),
            "scheduled_removal": result.get("scheduled", 0),
            "unavailable": result.get("unavailable", 0),
        }
    )


def _get_shared_worker_pool():
    """Get the shared worker pool from the job manager or dispatcher.

    Checks the job manager first (active job pools), then falls back
    to the dispatcher's persistent pool.

    Returns:
        WorkerPool or None if no pool exists.

    """
    pool = get_job_manager().get_active_worker_pool()
    if pool is not None:
        return pool
    try:
        from ...jobs.dispatcher import get_dispatcher

        dispatcher = get_dispatcher()
        if dispatcher is not None:
            return dispatcher.worker_pool
    except Exception:
        logger.debug("Could not retrieve worker pool from dispatcher", exc_info=True)
    return None


def _require_running_job(job_id: str):
    """Return a 400 response unless the job is running, else ``None``."""
    job = get_job_manager().get_job(job_id)
    if not job or job.status != JobStatus.RUNNING:
        return jsonify({"error": "Job is not running"}), 400
    return None


@api.route("/jobs/<job_id>/workers/add", methods=["POST"])
@api_token_required
def add_job_workers(job_id):
    """Alias of ``/workers/add`` for a running job; the shared pool is not scoped to the job."""
    return _require_running_job(job_id) or add_workers_global()


@api.route("/jobs/<job_id>/workers/remove", methods=["POST"])
@api_token_required
def remove_job_workers(job_id):
    """Alias of ``/workers/remove`` for a running job; the shared pool is not scoped to the job."""
    return _require_running_job(job_id) or remove_workers_global()


@api.route("/jobs/<job_id>/logs", methods=["GET"])
@api_token_required
def get_job_logs(job_id):
    """Get logs for a specific job with optional offset/limit pagination.

    Query params:
        offset: 0-based line index to start from (default 0).
        limit: Max lines to return (default: all). Capped at 5000.
        last: Return only the last N lines (legacy; ignored if offset is set).
    """
    from ..jobs import LOG_RETENTION_CLEARED_MESSAGE

    job_manager = get_job_manager()
    job = job_manager.get_job(job_id)
    if not job:
        return jsonify({"error": "Job not found"}), 404

    offset = request.args.get("offset", type=int)
    limit = request.args.get("limit", type=int)
    last_n = request.args.get("last", type=int)

    if offset is not None or limit is not None:
        result = job_manager.get_logs_paginated(
            job_id,
            offset=offset if offset is not None else 0,
            limit=min(limit, 5000) if limit is not None else None,
        )
        logs = result["lines"]
        total_lines = result["total_lines"]
        actual_offset = result["offset"]
    else:
        logs = job_manager.get_logs(job_id, last_n)
        total_lines = len(logs)
        actual_offset = 0

    log_cleared_by_retention = len(logs) == 1 and logs[0] == LOG_RETENTION_CLEARED_MESSAGE

    return jsonify(
        {
            "job_id": job_id,
            "logs": logs,
            "count": len(logs),
            "total_lines": total_lines,
            "offset": actual_offset,
            "log_cleared_by_retention": log_cleared_by_retention,
        }
    )


@api.route("/jobs/<job_id>/files", methods=["GET"])
@api_token_required
def get_job_file_results(job_id: str) -> Any:
    """Get per-file processing results for a job with server-side pagination.

    Query params:
        outcome: Filter by outcome value (e.g. "failed", "generated").
        search: Case-insensitive filename substring search.
        page: 1-based page number (default 1).
        per_page: Results per page (default 100, max 500).
        view: "requested" lists the exact selected paths instead of processing results.
    """
    job_manager = get_job_manager()
    job = job_manager.get_job(job_id)
    if not job:
        return jsonify({"error": "Job not found"}), 404

    outcome_filter = request.args.get("outcome", "").strip()
    search = request.args.get("search", "").strip()
    page = max(1, request.args.get("page", 1, type=int))
    per_page = min(500, max(1, request.args.get("per_page", 100, type=int)))

    if request.args.get("view") == "requested":
        from ...audio_jobs.inputs import read_file_paths

        try:
            paths = (job.config or {}).get("webhook_paths") or read_file_paths(job_manager.config_dir, job.config or {})
        except (OSError, ValueError):
            return jsonify({"error": "Could not read this job's requested paths. Try again or check its logs."}), 503
        matches = [path for path in paths if search.lower() in path.lower()] if search else paths
        total_pages = max(1, math.ceil(len(matches) / per_page))
        page = min(page, total_pages)
        start = (page - 1) * per_page
        return jsonify(
            {
                "job_id": job_id,
                "files": [{"file": path} for path in matches[start : start + per_page]],
                "total": len(paths),
                "filtered_count": len(matches),
                "page": page,
                "per_page": per_page,
                "total_pages": total_pages,
            }
        )

    all_results = job_manager.get_file_results(job_id)

    # The per-job JSONL is soft-capped per-outcome at
    # ``_FILE_RESULTS_PER_OUTCOME_CAP`` entries (see
    # ``JobManager.record_file_result``). Past that, a one-shot
    # ``"truncated:<outcome>"`` marker row is written and later rows
    # with that outcome are dropped — but aggregate counters on
    # ``job.progress.outcome`` keep counting. The UI needs both numbers
    # to render "Generated: 5,000 of 95,318 shown · Failed: all 47
    # shown" on huge scans.
    #
    # Pre-fix runs wrote a generic ``"truncated"`` marker with no
    # per-outcome suffix; keep matching that too so historical jobs
    # still render the legacy banner.
    truncated_outcomes_set: set[str] = set()
    legacy_truncated = False
    for r in all_results:
        oc = r.get("outcome", "")
        if oc == "truncated":
            legacy_truncated = True
        elif oc.startswith("truncated:"):
            truncated_outcomes_set.add(oc[len("truncated:") :])
    truncated_outcomes = sorted(truncated_outcomes_set)
    list_truncated = legacy_truncated or bool(truncated_outcomes)
    processed_total = sum((job.progress.outcome or {}).values()) if job.progress else 0

    filtered = all_results
    if outcome_filter.startswith("chapters_"):
        wanted = outcome_filter[len("chapters_") :]
        filtered = [r for r in filtered if wanted in chapter_artifact_statuses(r.get("servers"))]
    elif outcome_filter:
        filtered = [r for r in filtered if r.get("outcome") == outcome_filter]
    if search:
        search_lower = search.lower()
        filtered = [r for r in filtered if search_lower in r.get("file", "").lower()]

    filtered_count = len(filtered)
    total_pages = max(1, math.ceil(filtered_count / per_page))
    page = min(page, total_pages)
    start = (page - 1) * per_page
    page_slice = filtered[start : start + per_page]

    return jsonify(
        {
            "job_id": job_id,
            "files": page_slice,
            "count": len(page_slice),
            "filtered_count": filtered_count,
            "total": len(all_results),
            "processed_total": processed_total,
            "list_truncated": list_truncated,
            # Per-outcome list — which outcome buckets hit their cap on
            # this job. Empty when nothing was truncated. The UI can use
            # this to render bucket-specific "X of Y shown" messaging
            # instead of one global banner.
            "truncated_outcomes": truncated_outcomes,
            "page": page,
            "per_page": per_page,
            "total_pages": total_pages,
        }
    )


# The files a queue row lists before "and N more".
_FILE_LIST_LIMIT = 10


@api.route("/jobs/<job_id>/file-list", methods=["GET"])
@api_token_required
def get_job_file_list(job_id):
    """The first files of a job for its expanded row on the Jobs page, each with the title its job log uses.

    Query params:
        limit: The most files returned (default 10, max 50).

    Returns:
        JSON ``{"files": [{"title", "name", "path"}], "total": N}``; 404 when the job doesn't exist.
    """
    from ..job_details import job_file_list

    job_manager = get_job_manager()
    job = job_manager.get_job(job_id)
    if not job:
        return jsonify({"error": "Job not found"}), 404
    limit = min(50, max(1, request.args.get("limit", _FILE_LIST_LIMIT, type=int)))
    files, total = job_file_list(job, job_manager.get_file_results(job_id), limit)
    return jsonify({"files": files, "total": total})


@api.route("/jobs/workers", methods=["GET"])
@api_token_required
def get_worker_statuses():
    """Get status of all workers.

    User's mental model: workers are always-present slots that jobs
    feed items into — the panel should ALWAYS show the configured
    workers (idle when no job, transitioning to processing as the
    dispatcher claims them). So the resolution order is:

    1. ``_worker_statuses`` has live state (any dispatcher actively
       emitting) — return that.
    2. A job IS running but ``_worker_statuses`` is empty
       (enumeration phase — the multi-server dispatcher builds slots
       and emits only AFTER enumeration finishes, which can take
       30-60s on a 118k-item Jellyfin library) — synthesise idle
       workers from the saved config using the SAME 1-based ID
       scheme the dispatcher will use. When the real force-emit
       lands, same keys are updated in place; no DOM swap.
    3. No job running — fall back to the legacy dispatcher pool
       (which itself falls through to ``_build_idle_workers_from_config``
       when no pool exists).

    History:
    * Commit 49dcd7b added a "return [] during running job" gate
      to avoid mixing legacy 0-based fallback IDs with multi-server
      1-based IDs at dispatch start (the "cards jumping" symptom).
    * That gate left the panel BLANK for
      tens of seconds during enumeration of large libraries. The
      user reported "kick off a jelly full lib scan on shows, the
      workers disappear, cancel the job and they come back."
    * This rewrite resolves both: synth idle uses the same 1-based
      IDs the dispatcher emits, so no flip; the panel is never
      blank during a running job; legacy fallback still serves the
      idle-app case identically.
    """
    try:
        job_manager = get_job_manager()
        workers = job_manager.get_worker_statuses()

        if not workers:
            if job_manager.get_running_jobs():
                workers = _build_idle_workers_from_config()
            else:
                workers = _get_dispatcher_worker_statuses()

        return jsonify({"workers": [w.to_dict() if hasattr(w, "to_dict") else w for w in workers]})
    except Exception:
        logger.exception(
            "Could not load the worker statuses for the dashboard. "
            "The 'Workers' panel will be empty until this is resolved: "
            "actual job processing is unaffected. "
            "The traceback above identifies the cause."
        )
        return jsonify({"error": "Couldn't load worker statuses", "workers": []}), 500


def _get_dispatcher_worker_statuses():
    """Query the global dispatcher's pool for current worker statuses.

    When a dispatcher exists, delegates to its ``_build_worker_statuses()``
    (which acquires the progress lock for thread safety).  When no pool
    exists yet (before the first job), builds synthetic idle entries from
    the saved config so the UI always shows the configured workers.

    Returns:
        List of worker status dicts, or empty list on error.

    """
    try:
        from ...jobs.dispatcher import get_dispatcher

        dispatcher = get_dispatcher()
        if dispatcher is not None:
            return dispatcher._build_worker_statuses()
    except Exception:
        logger.debug("Could not get dispatcher worker statuses", exc_info=True)
        return []

    return _build_idle_workers_from_config()


def _build_idle_workers_from_config():
    """Build idle worker status dicts from saved settings.

    Used before any job has been submitted (no WorkerPool exists yet)
    so the UI still shows the configured workers as idle.  Uses the
    cached GPU detection results and gpu_config for per-GPU worker counts.

    Returns:
        List of worker status dicts.

    """
    try:
        from ..settings_manager import get_settings_manager

        settings = get_settings_manager()
        gpu_config = settings.gpu_config
        cpu_count = settings.cpu_threads
    except Exception:
        logger.debug("Could not read worker counts from settings", exc_info=True)
        return []

    gpu_infos = _ensure_gpu_cache()

    # Mirror the dispatcher's _build_worker_statuses() idle-branch contract
    # so the synthesised idle list (used before any pool exists) has the
    # SAME key set as live dispatcher rows. Without this, a regression that
    # drops a field from one path but not the other would silently flip
    # the UI between rendering modes when the dispatcher takes over.
    idle_entry = {
        "status": "idle",
        "job_id": None,
        "current_file": "",
        "current_title": "",
        "library_name": "",
        "progress_percent": 0,
        "speed": "0.0x",
        "remaining_time": 0.0,
        "fallback_active": False,
        "fallback_reason": None,
        "fallback_title": "",
        "fallback_until": None,
        "ffmpeg_started": False,
        "current_phase": "",
        "chapter_progress": None,
        "node": None,
        "node_state": None,
        "node_cause": None,
    }

    # Use the shared label helper so the panel reads identically whether
    # this synthesised idle list is on screen or the live dispatcher's
    # rows are. Without this the row labels visibly flipped between
    # "GPU Worker 1 (NVIDIA RTX 4090)" (mid-job) and
    # "NVIDIA RTX 4090 #1" (idle, after the job ended).
    from ...jobs.worker_naming import (
        cpu_worker_label,
        friendly_device_label,
        gpu_worker_label,
        node_worker_label,
    )

    statuses = []
    worker_id = 0
    gpu_seq = 0
    cpu_seq = 0

    if isinstance(settings.get("worker_groups"), list):
        from ...jobs.node_members import read_node_hardware
        from ...worker_groups import group_is_available, group_resource_key, member_policies

        devices = {info.get("device") for info in gpu_infos if info.get("status") != "failed"}
        policies = member_policies(settings.worker_groups)
        nodes = read_node_hardware(policies)
        node_seq: dict[tuple[str, str], int] = {}
        for policy in policies:
            if not policy["enabled"] or not group_is_available(policy):
                continue
            node = policy.get("node")
            hardware = nodes.member(policy) if node else None
            if hardware is not None and not hardware.available:
                continue
            if not node and policy["resource"] == "gpu" and policy["device"] not in devices:
                continue
            for index in range(policy["count"]):
                worker_id += 1
                entry = {
                    **idle_entry,
                    "worker_id": worker_id,
                    "slot_number": index + 1,
                    "worker_type": policy["resource"].upper(),
                    "worker_name": f"{policy['name']} {index + 1}",
                    "group_id": policy["group_id"],
                    "member_id": policy["member_id"],
                    "group_name": policy["name"],
                    "group_resource": policy["resource"],
                    "retiring": False,
                }
                if hardware is not None:
                    seq_key = (node, policy["resource"])
                    node_seq[seq_key] = node_seq.get(seq_key, 0) + 1
                    if policy["resource"] == "gpu":
                        gpu = hardware.gpu or {}
                        device_label = friendly_device_label(gpu, policy["device"], gpu.get("type"))
                        label = gpu_worker_label(node_seq[seq_key], device_label)
                    else:
                        label = cpu_worker_label(node_seq[seq_key])
                    entry["worker_name"] = node_worker_label(hardware.node_name, label)
                    entry["group_resource"] = group_resource_key(policy)
                    entry["node"] = nodes.node_ref(node)
                    entry["node_state"] = nodes.node_state(node)
                    entry["node_cause"] = nodes.node_cause(node)
                statuses.append(entry)
        return statuses

    config_by_device = {
        entry["device"]: entry for entry in gpu_config if isinstance(entry, dict) and entry.get("device")
    }

    for gpu_info in gpu_infos:
        device = gpu_info.get("device", "")
        entry = config_by_device.get(device)
        if entry is not None:
            if not entry.get("enabled", True):
                continue
            workers_for_gpu = entry.get("workers", 1)
        elif gpu_config:
            continue
        else:
            workers_for_gpu = 1
        device_label = friendly_device_label(gpu_info, device, gpu_info.get("type"))
        for _ in range(workers_for_gpu):
            worker_id += 1
            gpu_seq += 1
            statuses.append(
                {
                    "worker_id": worker_id,
                    "slot_number": gpu_seq,
                    "worker_type": "GPU",
                    "worker_name": gpu_worker_label(gpu_seq, device_label),
                    **idle_entry,
                }
            )

    for _ in range(cpu_count):
        worker_id += 1
        cpu_seq += 1
        statuses.append(
            {
                "worker_id": worker_id,
                "slot_number": cpu_seq,
                "worker_type": "CPU",
                "worker_name": cpu_worker_label(cpu_seq),
                **idle_entry,
            }
        )

    return statuses


@api.route("/jobs/<job_id>", methods=["DELETE"])
@api_token_required
def delete_job(job_id):
    """Delete a job."""
    job_manager = get_job_manager()
    if job_manager.delete_job(job_id):
        return jsonify({"success": True})
    return jsonify({"error": "Job not found or is running"}), 404


@api.route("/jobs/<job_id>/reprocess", methods=["POST"])
@api_token_required
def reprocess_job(job_id):
    """Create and start a new job with the same parameters as the given job.

    When reprocessing a retry job, recovers the full file set and library
    name from the original parent job so every file is retried — not just
    the subset that remained unresolved. An Intro & Credits job keeps its
    schedule; a Check servers job is queued like ``POST /api/markers/reconcile``
    and answers the same way (202, reusing one already queued or running).
    """
    job_manager = get_job_manager()
    job = job_manager.get_job(job_id)
    if not job:
        return jsonify({"error": "Job not found"}), 404
    if job.status in (JobStatus.RUNNING, JobStatus.PENDING):
        return (
            jsonify({"error": "Cannot reprocess job that is running or pending"}),
            409,
        )
    if job.kind == JOB_KIND_INTRO_CREDITS and (job.config or {}).get("reconcile"):
        # Check servers runs one at a time: a Re-run goes through the same queueing as a click or a schedule tick.
        # Pause all is cleared first: a job started while it's still on returns at once and could be left PENDING.
        from ...markers.reconcile import run_markers_reconcile
        from ...markers.triggers import markers_enabled_anywhere

        if markers_enabled_anywhere():
            _clear_pause_all_for_rerun()
        return _check_servers_answer(run_markers_reconcile(priority=job.priority))
    new_config = dict(job.config or {})
    new_config.pop("chapter_warning_dismissed", None)

    # When reprocessing a retry, restore the original job's full file set
    # and library name so all files are processed again.
    parent_id = new_config.get("parent_job_id")
    library_name = job.library_name
    if parent_id:
        parent_job = job_manager.get_job(parent_id)
        if parent_job:
            parent_cfg = parent_job.config or {}
            if parent_cfg.get("webhook_paths"):
                new_config["webhook_paths"] = parent_cfg["webhook_paths"]
            if parent_cfg.get("webhook_basenames"):
                new_config["webhook_basenames"] = parent_cfg["webhook_basenames"]
            if parent_cfg.get("path_count"):
                new_config["path_count"] = parent_cfg["path_count"]
            library_name = parent_job.library_name or library_name

    # Strip every retry-related key the old job's config might carry.
    # Issue #242: leaving ``is_retry_chain`` set on the new job routed
    # ``complete_job`` into the "chain drives lifecycle" branch
    # (jobs.py:1677), which skips the COMPLETED transition entirely
    # and left manually-rerun jobs stuck in RUNNING forever once the
    # all-fresh fast path (no retries needed) was taken. The key set
    # is owned by ``RETRY_STATE_CONFIG_KEYS`` (jobs.py) so this list
    # can't drift from the actual writes ``upsert_retry_chain_job``
    # and ``_spawn_retry_job`` perform.
    for key in RETRY_STATE_CONFIG_KEYS:
        new_config.pop(key, None)
    from ...markers.job_runner import FILES_SEALED

    # The seal belongs to the old run's read of its files. Copied, it would keep a reprocessed webhook follow-up from
    # taking the episodes that arrive while it waits (they'd get jobs of their own), and a reprocessed Season job from
    # counting as waiting, so a Season request would list its files in another job too.
    new_config.pop(FILES_SEALED, None)
    # The new job was never paused by its schedule's stop time, so that schedule's start doesn't resume it.
    new_config.pop(PAUSED_BY_SCHEDULE, None)
    # The new job hasn't waited for a slot yet: a restart must age it from its own wait, not the old job's.
    new_config.pop(SLOT_WAIT_SINCE, None)
    for key in (
        "webhook_debounce_pending",
        "webhook_delay_mode",
        "webhook_fire_at",
        "webhook_server_id",
        "webhook_batch_opened_at",
        "webhook_batch_max_wait",
    ):
        new_config.pop(key, None)
    new_job = job_manager.create_job(
        library_id=job.library_id,
        library_name=library_name,
        config=new_config,
        priority=job.priority,
        server_id=job.server_id,
        server_name=job.server_name,
        server_type=job.server_type,
        # A scheduled Intro & Credits job's Re-run stays the schedule's: its "unfinished" check and stop time see it.
        parent_schedule_id=job.parent_schedule_id if job.kind == JOB_KIND_INTRO_CREDITS else "",
        kind=job.kind,
    )
    if not _clear_pause_all_for_rerun():
        _start_job_async(new_job.id, new_job.config)
    return jsonify(new_job.to_dict()), 201


def _clear_pause_all_for_rerun() -> bool:
    """Clear Pause all for a Re-run (the user's explicit intent to run) and resume the whole queue.

    Clearing it must fully resume the queue — draining every PENDING job,
    not just the new one — or jobs revived PENDING-while-paused at boot
    (pause now survives restarts) would strand. resume_running_and_drain_
    pending starts the new job too (it's PENDING; job starts are
    idempotent), so no double-start.

    Returns:
        True when Pause all was on and is now cleared; False when it was off (the caller starts its job itself).
    """
    from ..settings_manager import get_settings_manager
    from .job_runner import resume_running_and_drain_pending

    sm = get_settings_manager()
    if not sm.processing_paused:
        return False
    sm.processing_paused = False
    get_job_manager().emit_processing_paused_changed(sm.processing_paused)
    logger.info("Manual processing pause cleared: user requested reprocess")
    resume_running_and_drain_pending()
    return True


@api.route("/jobs/clear", methods=["POST"])
@api_token_required
def clear_jobs():
    """Clear finished jobs by status, or only the selected ones.

    Accepts optional JSON body: {"statuses": ["completed", "failed", "cancelled"]}
    to clear by status (all terminal statuses if omitted), or {"job_ids": [...]}
    to remove just those jobs. With ``job_ids`` only finished jobs are removed;
    running and queued ones come back in ``skipped``.
    """
    job_manager = get_job_manager()
    data = read_json_object(may_be_empty=True)
    job_ids = data.get("job_ids")
    if job_ids is not None:
        if not isinstance(job_ids, list) or not all(isinstance(j, str) for j in job_ids):
            return jsonify({"error": "job_ids must be a list of strings"}), 400
        if "statuses" in data:
            return jsonify({"error": "send either job_ids or statuses, not both"}), 400
        removed = job_manager.clear_finished_jobs_by_id(job_ids)
        removed_set = set(removed)
        skipped = []
        for job_id in dict.fromkeys(job_ids):
            if job_id in removed_set:
                continue
            job = job_manager.get_job(job_id)
            if job is None:
                skipped.append({"id": job_id, "reason": "not_found"})
            elif job.status in (JobStatus.COMPLETED, JobStatus.FAILED, JobStatus.CANCELLED):
                skipped.append({"id": job_id, "reason": "retry_in_progress"})
            else:
                skipped.append({"id": job_id, "reason": f"not_finished ({job.status.value})"})
        return jsonify({"success": True, "cleared": len(removed), "removed": removed, "skipped": skipped})

    statuses = data.get("statuses")
    if statuses is not None:
        if not isinstance(statuses, list):
            return jsonify({"error": "statuses must be a list"}), 400
        valid = {s.value for s in JobStatus}
        bad = [s for s in statuses if not isinstance(s, str) or s not in valid]
        if bad:
            return jsonify({"error": f"unknown status(es): {bad}. Valid statuses: {sorted(valid)}"}), 400
    count = job_manager.clear_completed_jobs(statuses=statuses)
    return jsonify({"success": True, "cleared": count})


@api.route("/jobs/stats")
@api_token_required
def get_job_stats():
    """Get job statistics."""
    try:
        job_manager = get_job_manager()
        return jsonify(job_manager.get_stats())
    except Exception:
        logger.exception(
            "Could not compute job statistics for the dashboard. "
            "The stat counters will show empty until this is resolved: "
            "running jobs are unaffected. "
            "The traceback above identifies the cause."
        )
        return jsonify({"error": "Couldn't load job statistics"}), 500
