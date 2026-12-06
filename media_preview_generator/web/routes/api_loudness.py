"""Plex loudness API."""

from __future__ import annotations

from flask import jsonify

from ..auth import api_token_required
from . import api
from .api_markers import _param_to_bool, job_title, parse_job_request, parse_scan_filters

SORT_ORDERS = ("default", "newest", "oldest", "random")


@api.route("/loudness/jobs", methods=["POST"])
@api_token_required
def create_loudness_job_route():
    """Start a Plex loudness job for chosen libraries, chosen files, or every library with loudness turned on.

    Body: ``libraries`` (``[{"server_id", "library_id"}]``) or ``file_paths`` (files or folders inside ``MEDIA_ROOT``)
    (neither means every library loudness goes to); ``priority`` (1-3 or high/normal/low, default low);
    ``library_name`` (job title); ``scan_filters`` (added date, seasons, release year: which library files to list);
    ``sort_by`` (``default``, ``newest``, ``oldest`` or ``random``: the order library files are checked in);
    ``redo_older`` (measure again only the streams an earlier version of this app measured).

    Returns:
        201 with the job, 400 for an invalid body, 503 when the config directory isn't writable.
    """
    from ...loudness.job import create_loudness_job

    parsed, error = parse_job_request()
    if error is not None:
        return error
    libraries, resolved_paths, priority, library_name, data = parsed
    scan_filters, bad_filters = parse_scan_filters(data)
    if bad_filters is not None:
        return bad_filters
    sort_by = data.get("sort_by") or "default"
    if sort_by not in SORT_ORDERS:
        return jsonify({"error": f"sort_by must be one of {', '.join(SORT_ORDERS)}"}), 400
    job = create_loudness_job(
        library_name=job_title("Plex loudness", library_name, libraries, resolved_paths),
        priority=priority,
        source="manual",
        libraries=libraries,
        file_paths=resolved_paths,
        scan_filters=scan_filters,
        sort_by=None if sort_by == "default" else sort_by,
        **({"redo_older": True} if _param_to_bool(data.get("redo_older"), False) else {}),
    )
    return jsonify(job.to_dict()), 201
