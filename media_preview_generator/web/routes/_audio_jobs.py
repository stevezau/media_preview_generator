"""The body shared by the routes that start a Plex audio job (loudness, voice activity)."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from flask import jsonify

from ._helpers import _param_to_bool
from .api_markers import job_title, parse_job_request, parse_scan_filters

SORT_ORDERS = ("default", "newest", "oldest", "random")


def create_audio_job_response(create_job: Callable[..., Any], title_prefix: str):
    """Read the job request, start the job, and answer as the audio job routes do.

    Args:
        create_job: The kind's job creator (``create_loudness_job``, ``create_voice_job``).
        title_prefix: The kind's job title ("Plex loudness"), which ``job_title`` completes.

    Returns:
        201 with the job, or the 400 for an invalid body.
    """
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
    job = create_job(
        library_name=job_title(title_prefix, library_name, libraries, resolved_paths),
        priority=priority,
        source="manual",
        libraries=libraries,
        file_paths=resolved_paths,
        scan_filters=scan_filters,
        sort_by=None if sort_by == "default" else sort_by,
        **({"redo_older": True} if _param_to_bool(data.get("redo_older"), False) else {}),
    )
    return jsonify(job.to_dict()), 201
