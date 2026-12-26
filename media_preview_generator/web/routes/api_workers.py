"""Worker status and worker scaling API routes."""

from flask import jsonify
from loguru import logger

from ...jobs import group_settings, shared_pool
from ...jobs.idle_workers import idle_worker_statuses
from ..auth import api_token_required
from ..job_models import JobStatus
from ..jobs import get_job_manager
from . import api
from ._helpers import read_json_object, refuse


def _parse_worker_request(data: dict) -> tuple[str, int]:
    """``(worker_type, count)`` from a worker-scaling request body; a JSON 400 for one that can't be used."""
    worker_type = str(data.get("worker_type", "CPU")).upper()
    raw_count = data.get("count", 1)
    try:
        count = int(raw_count)
    except (TypeError, ValueError, OverflowError):
        refuse(f"count must be an integer (got {raw_count!r})")
    if count <= 0:
        refuse("count must be greater than 0")
    if worker_type not in {"GPU", "CPU"}:
        refuse("Invalid worker_type")
    return worker_type, count


def _scale_group_member_for_request(data: dict, worker_type: str, delta: int):
    """Scale the one worker group member the request names by its resource (and ids, when several match)."""
    from ...jobs.group_settings import ScaleRefused, live_member_rows, scale_saved_group
    from ..settings_manager import get_settings_manager

    settings = get_settings_manager()

    def finishing(group_id: str, member_id: str) -> int:
        row = live_member_rows(shared_pool.get_shared_worker_pool()).get((group_id, member_id))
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
    warning = group_settings.reconcile_group_settings(settings)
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
    """Add workers to the worker group member with this resource (not scoped to any job)."""
    data = read_json_object(may_be_empty=True)
    worker_type, count = _parse_worker_request(data)
    return _scale_group_member_for_request(data, worker_type, count)


@api.route("/workers/remove", methods=["POST"])
@api_token_required
def remove_workers_global():
    """Remove workers from the worker group member with this resource (not scoped to any job)."""
    data = read_json_object(may_be_empty=True)
    worker_type, count = _parse_worker_request(data)
    return _scale_group_member_for_request(data, worker_type, -count)


def _require_running_job(job_id: str):
    """Return a 400 response unless the job is running, else ``None``."""
    job = get_job_manager().get_job(job_id)
    if not job or job.status != JobStatus.RUNNING:
        return jsonify({"error": "Job is not running"}), 400
    return None


@api.route("/jobs/<job_id>/workers/add", methods=["POST"])
@api_token_required
def add_job_workers(job_id):
    """Alias of ``/workers/add`` for a running job; workers are not scoped to the job."""
    return _require_running_job(job_id) or add_workers_global()


@api.route("/jobs/<job_id>/workers/remove", methods=["POST"])
@api_token_required
def remove_job_workers(job_id):
    """Alias of ``/workers/remove`` for a running job; workers are not scoped to the job."""
    return _require_running_job(job_id) or remove_workers_global()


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
    3. No job running — ask the dispatcher's pool (which itself falls
       through to ``idle_worker_statuses`` when no pool
       exists).
    """
    try:
        job_manager = get_job_manager()
        workers = job_manager.get_worker_statuses()

        if not workers:
            if job_manager.get_running_jobs():
                workers = idle_worker_statuses()
            else:
                workers = _get_dispatcher_worker_statuses()

        return jsonify({"workers": [w.to_dict() if hasattr(w, "to_dict") else w for w in workers]})
    except Exception:
        logger.exception(
            "Could not load the worker statuses for the dashboard. "
            "The 'Workers' panel will be empty until this is resolved: "
            "actual job processing is unaffected. "
            "The app log has the traceback."
        )
        return jsonify({"error": "Couldn't load worker statuses", "workers": []}), 500


def _get_dispatcher_worker_statuses():
    """Query the global dispatcher's pool for current worker statuses.

    When a dispatcher exists, delegates to its ``build_worker_statuses()``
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
            return dispatcher.build_worker_statuses()
    except Exception:
        logger.opt(exception=True).debug("Could not get dispatcher worker statuses")
        return []

    return idle_worker_statuses()
