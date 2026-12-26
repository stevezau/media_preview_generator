"""Global processing pause and resume API routes."""

from flask import jsonify

from ..auth import api_token_required
from ..jobs import get_job_manager
from . import api
from ._helpers import require_writable_config
from ._shared_requests import clear_manual_pause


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
    return jsonify({"paused": True})


@api.route("/processing/resume", methods=["POST"])
@api_token_required
@require_writable_config
def resume_processing():
    """Clear only the manual global hold and wake pending jobs when no global hold remains."""
    reasons = clear_manual_pause()
    return jsonify({"paused": bool(reasons), "reasons": reasons})
