"""File check API: the results, and starting a check."""

from __future__ import annotations

import os

from flask import jsonify, request

from ...integrity.check import FILE_LABEL, NOT_PLAYED, VIDEO_LABEL
from ...integrity.scan import minute
from ...integrity.store import IntegrityStore
from ...job_kinds import JOB_KIND_INTEGRITY
from ..auth import api_token_required
from ..settings_manager import get_settings_manager
from . import api
from .api_library_health import _MAX_LIMIT, _MAX_QUERY_LENGTH, _int_param
from .api_markers import job_title, parse_job_request, parse_scan_filters
from .api_worker_groups import future_job_capacity

SHOWS = ("problems", "suspect", "all")


def _db_path() -> str:
    from ...integrity.job import db_path

    return db_path()


def _where(detail: dict) -> str:
    """Roughly where in the video the data is missing."""
    places = [start for start, _length in detail["runs"]] or detail["errors"]
    if not places:
        return ""
    first, last = minute(detail, places[0]), minute(detail, places[-1])
    return f"near {first}" if first == last else f"between {first} and {last}"


def _row(entry: dict) -> dict:
    detail, video = entry["detail"], entry["video"] or {"state": NOT_PLAYED, "reason": ""}
    state, reason = detail["state"], detail["reason"]
    return {
        "path": entry["path"],
        "name": os.path.basename(entry["path"]),
        "size": entry["size"],
        "checked_at": entry["checked_at"],
        "file": {
            "state": state,
            "label": FILE_LABEL[state],
            "reason": " ".join(part for part in (reason, _where(detail)) if part),
        },
        "video": {"state": video["state"], "label": VIDEO_LABEL[video["state"]], "reason": video.get("reason", "")},
    }


@api.route("/integrity/files", methods=["GET"])
@api_token_required
def list_integrity_files():
    """One page of file check results, the most recently checked first.

    Query: ``show`` (``problems``, ``suspect`` or ``all``), ``q`` (max 200 chars), ``offset`` (>= 0), ``limit``
    (default 100, clamped to 1-500).

    Returns:
        ``{"total", "summary", "has_workers", "files"}``; 400 for an invalid parameter.
    """
    show = request.args.get("show") or "problems"
    if show not in SHOWS:
        return jsonify({"error": f"show must be one of {', '.join(SHOWS)}"}), 400
    query = request.args.get("q", "")
    if len(query) > _MAX_QUERY_LENGTH:
        return jsonify({"error": f"q must be at most {_MAX_QUERY_LENGTH} characters"}), 400
    offset, limit = _int_param("offset", 0), _int_param("limit", 100)
    if offset is None or offset < 0:
        return jsonify({"error": "offset must be a non-negative integer"}), 400
    if limit is None:
        return jsonify({"error": "limit must be an integer"}), 400
    with IntegrityStore(_db_path()) as store:
        total, rows = store.page(show, query, min(offset, 10**9), max(1, min(limit, _MAX_LIMIT)))
        summary = store.summary()
    return jsonify(
        {
            "total": total,
            "summary": summary,
            "has_workers": bool(future_job_capacity(get_settings_manager(), JOB_KIND_INTEGRITY)),
            "files": [_row(row) for row in rows],
        }
    )


@api.route("/integrity/jobs", methods=["POST"])
@api_token_required
def create_integrity_job_route():
    """Start a file check job for chosen libraries, chosen files, or every movie and TV library.

    Body: as ``POST /voice/jobs``, with ``again`` (check files that already have a result too) instead of
    ``redo_older``. Library files go newest first unless ``sort_by`` says otherwise.

    Returns:
        201 with the job, 400 for an invalid body.
    """
    from ...integrity.job import LABEL, create_integrity_job
    from ._audio_jobs import SORT_ORDERS
    from ._helpers import _param_to_bool

    parsed, error = parse_job_request()
    if error is not None:
        return error
    libraries, resolved_paths, priority, library_name, data = parsed
    scan_filters, bad_filters = parse_scan_filters(data)
    if bad_filters is not None:
        return bad_filters
    sort_by = data.get("sort_by") or "newest"
    if sort_by not in SORT_ORDERS:
        return jsonify({"error": f"sort_by must be one of {', '.join(SORT_ORDERS)}"}), 400
    job = create_integrity_job(
        library_name=job_title(LABEL, library_name, libraries, resolved_paths),
        priority=priority,
        source="manual",
        libraries=libraries,
        file_paths=resolved_paths,
        scan_filters=scan_filters,
        sort_by=None if sort_by == "default" else sort_by,
        redo_older=_param_to_bool(data.get("again"), False),
    )
    return jsonify(job.to_dict()), 201
