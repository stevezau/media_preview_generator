"""Plex voice activity API."""

from __future__ import annotations

from ...job_kinds import JOB_KIND_LABELS, JOB_KIND_VOICE
from ..auth import api_token_required
from . import api
from ._audio_jobs import create_audio_job_response


@api.route("/voice/jobs", methods=["POST"])
@api_token_required
def create_voice_job_route():
    """Start a Plex voice activity job for chosen libraries, chosen files, or every library with it turned on.

    Body: ``libraries`` (``[{"server_id", "library_id"}]``) or ``file_paths`` (files or folders inside ``MEDIA_ROOT``)
    (neither means every library voice activity goes to); ``priority`` (1-3 or high/normal/low, default low);
    ``library_name`` (job title); ``scan_filters`` (added date, seasons, release year: which library files to list);
    ``sort_by`` (``default``, ``newest``, ``oldest`` or ``random``: the order library files are checked in);
    ``redo_older`` (redo only the files an earlier version of this app wrote).

    Returns:
        201 with the job, 400 for an invalid body, 503 when the config directory isn't writable.
    """
    from ...voice.job import create_voice_job

    return create_audio_job_response(create_voice_job, JOB_KIND_LABELS[JOB_KIND_VOICE])
