"""Plex loudness API."""

from __future__ import annotations

from ...job_kinds import JOB_KIND_LABELS, JOB_KIND_LOUDNESS
from ..auth import api_token_required
from . import api
from ._audio_jobs import create_audio_job_response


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

    return create_audio_job_response(create_loudness_job, JOB_KIND_LABELS[JOB_KIND_LOUDNESS])
