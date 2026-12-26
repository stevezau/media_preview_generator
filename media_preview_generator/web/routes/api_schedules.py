"""Schedule management API routes."""

from collections.abc import Callable
from functools import wraps
from typing import Any

from flask import current_app, jsonify, request
from loguru import logger
from werkzeug.exceptions import HTTPException

from ...job_kinds import PRIORITY_NORMAL
from ...library_health.runner import CATCH_UP_MAX_FILES, get_runner
from ...quiet_hours import DAYS
from ...scan_filters import FILTER_CONFIG_KEYS, normalize_scan_filter_config
from ...time_of_day import pad_hhmm, parse_hhmm
from ..auth import api_token_required
from ..builtin_jobs import (
    CHECK_SERVERS_ID,
    LIBRARY_HEALTH_ID,
    load_builtin_jobs,
    save_builtin_job,
    validate_builtin_update,
)
from ..config_health import probe_config_health
from ..scheduler import (
    ScheduleSaveError,
    get_schedule_manager,
    is_now_in_any_quiet_window,
    normalise_quiet_hours,
    normalize_schedule_config,
    resume_orphaned_check_servers_jobs,
)
from ..settings_manager import get_settings_manager
from . import api
from ._helpers import config_unwritable_response, param_to_bool, read_json_object, read_priority
from ._shared_requests import requested_server

# What a schedule's config may hold, beside the scan filters.
_CONFIG_KEYS = FILTER_CONFIG_KEYS | frozenset(
    {
        "job_type",
        "job_kinds",
        "libraries",
        "lookback_hours",
        "sort_by",
        "server_id",
        "force_generate",
        "redo_older",
        "selected_libraries",
        "selected_library_ids",
    }
)


def _normalised_config(raw_config):
    """A request's schedule config in the current shape, with scan filters kept only for whole-library schedules.

    Raises:
        ValueError: The config isn't an object, or its job kinds or filters are invalid.
    """
    if not isinstance(raw_config, dict):
        raise ValueError("config must be an object")
    config = normalize_schedule_config(raw_config)
    # A schedule's config is copied into the jobs it starts, so a key no schedule reads (``file_paths_ref``) is dropped.
    config = {key: value for key, value in config.items() if key in _CONFIG_KEYS}
    return normalize_scan_filter_config(config, full_scan=config["job_type"] == "full_library")


def _unwritable_answer(health: dict, fallback: str = "") -> tuple[Any, int]:
    """The 503 for a schedule change the config folder can't take, with what to do about it."""
    # A probe after a failed write may find the folder writable again (or the race the other way): never answer blank.
    detail = health["detail"] or fallback or "The config folder isn't writable, so the schedule can't be saved."
    hint = health["hint"] or (
        "Make the config folder writable by the container (check PUID/PGID and that the "
        "mount isn't read-only), then try again."
    )
    logger.error("Could not save the schedule change: the config folder isn't writable. {} {}", detail, hint)
    return jsonify({"error": detail, "hint": hint, "config_health": health}), 503


def _writes_schedules(view: Callable) -> Callable:
    """Answer every route that changes or starts a schedule the same way when it can't.

    503 before anything runs while the config folder can't be written (the scheduler only logs some failed writes, so
    a delete would otherwise report success), 503 when the schedule database or ``schedules.json`` refuses a write,
    400 for a value the scheduler rejects and 500 with the reason for anything else.
    """

    @wraps(view)
    def wrapper(*args: Any, **kwargs: Any) -> Any:
        try:
            return config_unwritable_response() or view(*args, **kwargs)
        except HTTPException:
            raise
        except ScheduleSaveError as exc:
            # Its message already says which file and what to do.
            logger.error("{}", exc)
            return jsonify({"error": str(exc)}), 503
        except ValueError as exc:
            logger.warning("Schedule change rejected: invalid value ({}: {}).", type(exc).__name__, exc)
            return jsonify({"error": f"Invalid schedule parameters: {exc}"}), 400
        except Exception as exc:
            # scheduler.db can refuse a write while the folder probe passes (the file itself is read-only).
            if "readonly database" in str(exc).lower() or "unable to open database" in str(exc).lower():
                return _unwritable_answer(probe_config_health(current_app.config.get("CONFIG_DIR", "/config")))
            logger.exception("Could not save the schedule change ({}: {}).", type(exc).__name__, exc)
            return jsonify({"error": f"Couldn't save the schedule: {exc}"}), 500

    return wrapper


@api.route("/schedules")
@api_token_required
def get_schedules():
    """Get all schedules.

    Includes a ``load_status`` block so the UI can show a recovery
    banner when ``schedules.json`` failed to load (the typical cause
    is wrong file ownership in the user's container).
    """
    schedule_manager = get_schedule_manager()
    return jsonify(
        {
            "schedules": schedule_manager.get_all_schedules(),
            "load_status": schedule_manager.load_status,
        }
    )


@api.route("/schedules/recover_from_backup", methods=["POST"])
@api_token_required
@_writes_schedules
def recover_schedules_from_backup():
    """Restore ``schedules.json`` from the newest backup file.

    Used by the Schedules page's recovery banner when the original
    file failed to load (PermissionError / corrupt JSON). Returns the
    outcome ({status: "ok"|"no_backup"|"write_failed"}) plus details. A failure answers 409, with what went wrong and
    how to fix it together in ``error``, the one field the page shows.
    """
    schedule_manager = get_schedule_manager()
    result = schedule_manager.recover_schedules_from_backup()
    if result.get("status") == "ok":
        return jsonify(result)
    reason = str(result.get("message") or result.get("error") or "")
    hint = result.get("recovery_hint")
    if hint:
        reason = f"{reason.rstrip('.')}. {hint}"
    return jsonify({**result, "error": reason}), 409


@api.route("/schedules/<schedule_id>")
@api_token_required
def get_schedule(schedule_id):
    """Get a specific schedule."""
    schedule_manager = get_schedule_manager()
    schedule = schedule_manager.get_schedule(schedule_id)
    if schedule:
        return jsonify(schedule)
    return jsonify({"error": "Schedule not found"}), 404


@api.route("/schedules", methods=["POST"])
@api_token_required
@_writes_schedules
def create_schedule():
    """Create a new schedule."""
    data = read_json_object()
    if "config" in data and data["config"] is not None:
        try:
            data["config"] = _normalised_config(data["config"])
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400

    if not data.get("name"):
        return jsonify({"error": "Name is required"}), 400

    if not data.get("cron_expression") and not data.get("interval_minutes"):
        return jsonify({"error": "Either cron_expression or interval_minutes is required"}), 400

    requested_server(data.get("server_id"))
    priority = None if data.get("priority") is None else read_priority(data, PRIORITY_NORMAL)

    # Both schedule types work for every vendor: full-library scans go
    # through _run_full_scan_multi_server and recently-added through
    # _run_recently_added_multi_server, both of which dispatch via the
    # per-vendor VendorProcessor.
    schedule = get_schedule_manager().create_schedule(
        name=data["name"],
        cron_expression=data.get("cron_expression"),
        interval_minutes=data.get("interval_minutes"),
        library_id=data.get("library_id"),
        library_ids=data.get("library_ids"),
        library_name=data.get("library_name", ""),
        config=data.get("config", {}),
        enabled=data.get("enabled", True),
        priority=priority,
        server_id=data.get("server_id") or None,
        stop_time=str(data.get("stop_time") or "").strip(),
    )
    return jsonify(schedule), 201


@api.route("/schedules/<schedule_id>", methods=["PUT"])
@api_token_required
@_writes_schedules
def update_schedule(schedule_id):
    """Update a schedule."""
    data = read_json_object()
    if "config" in data and data["config"] is not None:
        try:
            data["config"] = _normalised_config(data["config"])
        except ValueError as exc:
            return jsonify({"error": str(exc)}), 400

    requested_server(data.get("server_id"))

    # stop_time: pass through only when the client included the
    # field (None = leave alone; "" = clear; "HH:MM" = set).
    update_kwargs = dict(
        schedule_id=schedule_id,
        name=data.get("name"),
        cron_expression=data.get("cron_expression"),
        interval_minutes=data.get("interval_minutes"),
        library_id=data.get("library_id"),
        library_ids=data.get("library_ids"),
        library_name=data.get("library_name"),
        config=data.get("config"),
        enabled=data.get("enabled"),
        server_id=data.get("server_id"),
    )
    # priority: absent = leave alone; null = clear the pin (fall back to
    # the global default); 1|2|3 = pin. Forwarding ``data.get("priority")``
    # unconditionally would make "absent" and "null" indistinguishable,
    # so an unpinned schedule could never be saved.
    if "priority" in data:
        update_kwargs["priority"] = None if data["priority"] is None else read_priority(data, PRIORITY_NORMAL)
    if "stop_time" in data:
        update_kwargs["stop_time"] = str(data.get("stop_time") or "").strip()
    schedule = get_schedule_manager().update_schedule(**update_kwargs)

    if schedule:
        return jsonify(schedule)
    return jsonify({"error": "Schedule not found"}), 404


@api.route("/schedules/<schedule_id>", methods=["DELETE"])
@api_token_required
@_writes_schedules
def delete_schedule(schedule_id):
    """Delete a schedule."""
    schedule_manager = get_schedule_manager()
    if schedule_manager.delete_schedule(schedule_id):
        return jsonify({"success": True})
    return jsonify({"error": "Schedule not found"}), 404


@api.route("/schedules/<schedule_id>/enable", methods=["POST"])
@api_token_required
@_writes_schedules
def enable_schedule(schedule_id):
    """Enable a schedule."""
    schedule_manager = get_schedule_manager()
    schedule = schedule_manager.enable_schedule(schedule_id)
    if schedule:
        return jsonify(schedule)
    return jsonify({"error": "Schedule not found"}), 404


@api.route("/schedules/<schedule_id>/disable", methods=["POST"])
@api_token_required
@_writes_schedules
def disable_schedule(schedule_id):
    """Disable a schedule."""
    schedule_manager = get_schedule_manager()
    schedule = schedule_manager.disable_schedule(schedule_id)
    if schedule:
        return jsonify(schedule)
    return jsonify({"error": "Schedule not found"}), 404


@api.route("/schedules/<schedule_id>/run", methods=["POST"])
@api_token_required
@_writes_schedules
def run_schedule_now(schedule_id):
    """Run a schedule immediately.

    Like Start job, the job is created even while processing is paused; the pause holds it until processing
    resumes, so the response says ``paused: true`` in that case.
    """
    schedule_manager = get_schedule_manager()
    if schedule_manager.run_now(schedule_id):
        return jsonify({"success": True, "paused": bool(get_settings_manager().processing_paused)})
    return jsonify({"error": "Schedule not found"}), 404


def _builtin_job_dict(job_id: str) -> dict:
    """One built-in job as the Schedules page shows it, with its next run from the live scheduler."""
    from ...markers.triggers import markers_enabled_anywhere
    from ..scheduler import LIBRARY_HEALTH_NIGHTLY, MARKERS_CHECK_SERVERS_DAILY, job_next_run

    settings = load_builtin_jobs()[job_id]
    if job_id == LIBRARY_HEALTH_ID:
        next_run = job_next_run(LIBRARY_HEALTH_NIGHTLY)
        return {
            "id": job_id,
            "name": "Library Health check",
            **settings,
            "catch_up_max_files": CATCH_UP_MAX_FILES,
            "next_run": next_run.isoformat() if next_run else None,
        }
    next_run = job_next_run(MARKERS_CHECK_SERVERS_DAILY)
    return {
        "id": job_id,
        "name": "Check servers",
        **settings,
        "intro_credits_on": markers_enabled_anywhere(),
        "next_run": next_run.isoformat() if next_run else None,
    }


@api.route("/schedules/builtin")
@api_token_required
def get_builtin_jobs():
    """The app's built-in daily jobs (Library Health check, Check servers) with their saved settings."""
    return jsonify({"jobs": [_builtin_job_dict(LIBRARY_HEALTH_ID), _builtin_job_dict(CHECK_SERVERS_ID)]})


@api.route("/schedules/builtin/<job_id>", methods=["PUT"])
@api_token_required
@_writes_schedules
def update_builtin_job(job_id):
    """Change a built-in job's time or switches; the body holds only the fields to change."""
    try:
        changes = validate_builtin_update(job_id, request.get_json(silent=True))
    except KeyError:
        return jsonify({"error": "Built-in job not found"}), 404
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400
    # One lock across save and apply, so two quick saves can't register the older settings last.
    with get_settings_manager().locked():
        save_builtin_job(job_id, changes)
        get_schedule_manager().apply_builtin_jobs()
    return jsonify(_builtin_job_dict(job_id))


@api.route("/schedules/builtin/<job_id>/run", methods=["POST"])
@api_token_required
@_writes_schedules
def run_builtin_job_now(job_id):
    """Run a built-in job now, the same way its daily run does."""
    if job_id == LIBRARY_HEALTH_ID:
        started, _progress = get_runner().start_check("nightly")
        if not started:
            return jsonify({"error": "A Library Health check is already running"}), 409
    elif job_id == CHECK_SERVERS_ID:
        from ...markers.reconcile import run_markers_reconcile

        resume_orphaned_check_servers_jobs()
        queued = run_markers_reconcile()
        if queued.job_id is None:
            return jsonify({"error": "Intro & Credits is off on every server, so there is nothing to check"}), 409
        return jsonify({"ok": True, "job_id": queued.job_id, "reused": not queued.created})
    else:
        return jsonify({"error": "Built-in job not found"}), 404
    return jsonify({"ok": True})


# ---------------------------------------------------------------------------
# Quiet Hours — global queue pause/resume schedule
#
# Several windows, each with the days it starts on. Persisted shape:
#   {"enabled": bool,
#    "day_basis": "start",
#    "windows": [{"start": "HH:MM", "end": "HH:MM",
#                 "days": ["mon","tue",...]}]}
# Settings saved by the first, single-window version are migrated on read
# (quiet_hours.migrate_quiet_hours).
# ---------------------------------------------------------------------------


def _quiet_hours_payload(qh: dict | None) -> dict:
    """Return the normalised multi-window shape + the currently-active flag."""
    normalised = normalise_quiet_hours(qh)
    return {
        "enabled": normalised["enabled"],
        "windows": normalised["windows"],
        "day_basis": "start",
        "currently_in_quiet_window": is_now_in_any_quiet_window(normalised),
    }


def _validate_window(raw: object, idx: int) -> dict:
    """Validate a single window dict, raising ValueError with a 1-indexed label."""
    label = f"Window #{idx + 1}"
    if not isinstance(raw, dict):
        raise ValueError(f"{label}: must be an object")
    times: dict[str, str] = {}
    parsed: dict[str, tuple[int, int]] = {}
    for field in ("start", "end"):
        times[field] = str(raw.get(field) or "").strip()
        if not times[field]:
            raise ValueError(f"{label}: start and end are required")
        padded = pad_hhmm(times[field])
        if padded is None:
            raise ValueError(f"{label}: {field} must be a time from 00:00 to 23:59, got {times[field]!r}")
        times[field] = padded
        parsed[field] = parse_hhmm(padded)
    # An empty window would be dropped on the next read, so it must not be accepted.
    if parsed["start"] == parsed["end"]:
        raise ValueError(f"{label}: start and end can't be the same time")
    raw_days = raw.get("days")
    if raw_days is None:
        days = list(DAYS)
    else:
        if not isinstance(raw_days, list):
            raise ValueError(f"{label}: days must be a list")
        days = [str(d).strip().lower() for d in raw_days]
        bad = [d for d in days if d not in DAYS]
        if bad:
            raise ValueError(f"{label}: invalid day(s) {bad}")
        if not days:
            days = list(DAYS)
    return {**times, "days": days}


@api.route("/quiet-hours")
@api_token_required
def get_quiet_hours():
    """Return the current quiet-hours config."""
    sm = get_settings_manager()
    return jsonify(_quiet_hours_payload(sm.get("quiet_hours")))


@api.route("/quiet-hours", methods=["POST"])
@api_token_required
@_writes_schedules
def update_quiet_hours():
    """Replace the quiet-hours config and apply it at once.

    Body:
        ``{"enabled": bool,
           "windows": [{"start": "HH:MM", "end": "HH:MM",
                        "days": ["mon","tue",...]}]}``
    """
    from ...jobs.start import start_pending_jobs

    data = read_json_object()
    raw_windows = data.get("windows")
    if not isinstance(raw_windows, list):
        return jsonify({"error": "windows must be a list"}), 400

    try:
        windows = [_validate_window(w, i) for i, w in enumerate(raw_windows)]
    except ValueError as exc:
        return jsonify({"error": str(exc)}), 400

    qh = normalise_quiet_hours(
        {"enabled": param_to_bool(data.get("enabled"), False), "windows": windows, "day_basis": "start"}
    )
    sm = get_settings_manager()
    schedule_manager = get_schedule_manager()
    # One lock across save and apply, so two quick saves can't apply the older one last. Waiting jobs are started
    # after it is released: starting them takes the job manager's lock, whose holder may be waiting for this one.
    with sm.locked():
        paused_before = sm.processing_paused
        sm.set("quiet_hours", qh)
        schedule_manager.apply_quiet_hours(qh, drain=False)
    if paused_before and not sm.processing_paused:
        start_pending_jobs()

    return jsonify(_quiet_hours_payload(qh))
