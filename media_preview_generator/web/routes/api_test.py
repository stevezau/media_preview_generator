"""Test-only endpoint to reset Flask in-memory + on-disk state.

ONLY registered when the ``MPG_TEST_RESET`` environment variable is
``1`` (the e2e test harness sets this in ``tests/e2e/conftest.py``).
Production builds never load this module's routes.

The endpoint exists to make the e2e test suite's wizard subprocess
fixture reusable across tests on the same xdist worker — without
this reset hook, the function-scoped subprocess fixture has to
respawn Flask per test (~2s × ~120 wizard tests = 4 minutes of pure
boot overhead) because Flask's in-memory caches (JobManager,
SettingsManager, ScheduleManager) don't clear when the config_dir
on disk is wiped.

With this endpoint:
  * Stop the APScheduler background thread cleanly
  * Cancel JobManager's retention timer
  * Reset all four global singletons to None (lazy re-init next call)
  * Close the marker and library health stores
  * Delete config_dir state files (jobs.db, scheduler.db, markers.db,
    library_health.db, schedules.json and its backups, settings.json,
    setup_state.json, webhook_history.json)
  * Optionally write a posted ``{"settings": {...}}`` body as the new settings.json
  * Return 200 — next request re-initialises everything from scratch
"""

from __future__ import annotations

import glob
import json
import os
import time
from typing import Any

from flask import jsonify, request
from loguru import logger

from ...utils import get_config_dir
from . import api, reset_routes_enabled
from ._request import json_object


@api.route("/__test/version-cache", methods=["POST"])
def __test_version_cache():
    """Replace the cached update check with the posted result. Test-only.

    The navbar's update dot comes from this cache, and the real check asks GitHub, so e2e tests
    pin the answer here instead.
    """
    if not reset_routes_enabled():
        return jsonify({"error": "test reset is disabled"}), 403

    from . import api_system

    result = request.get_json(force=True)
    with api_system._version_cache_lock:
        api_system._version_cache["result"] = result
        api_system._version_cache["fetched_at"] = time.monotonic()
    return jsonify(result), 200


@api.route("/__test/reset", methods=["POST"])
def __test_reset() -> Any:
    """Nuke all in-memory + on-disk state, then seed the posted ``settings`` if any. Test-only."""
    # Checked again here, so an app that somehow loaded this module still can't run the reset.
    if not reset_routes_enabled():
        return jsonify({"error": "test reset is disabled"}), 403

    seed_settings = json_object(may_be_empty=True).get("settings")
    if seed_settings is not None and not isinstance(seed_settings, dict):
        return jsonify({"error": "settings must be an object"}), 400

    cleared: list[str] = []
    errors: list[str] = []

    # 1. Stop scheduler — APScheduler runs a background thread with
    #    its own SQLite jobstore. Shut it down so we can re-create.
    #    Critical: ScheduleManager.start() is only called from
    #    create_app() at app boot. If we leave the singleton as None,
    #    the NEXT test's first API call triggers get_schedule_manager()
    #    which constructs a fresh instance but never starts it →
    #    schedule-dependent tests fail silently.
    #    Solution: stop the old one, construct a fresh instance,
    #    explicitly call start() so it's running for the next test.
    try:
        from .. import scheduler as sched_mod

        with sched_mod._schedule_lock:
            if sched_mod._schedule_manager is not None:
                try:
                    # ScheduleManager.stop() calls shutdown(wait=False) —
                    # fire-and-forget, fine for process teardown but
                    # leaks APScheduler background threads + SQLAlchemy
                    # connections across rapid reset cycles. Each reset
                    # was queueing a new thread before the previous one
                    # exited; after ~40 resets per worker the Flask
                    # subprocess ran out of thread/FD budget and
                    # Playwright crashed the worker mid-test.
                    # shutdown(wait=True) blocks until the old thread
                    # is gone before we let `_schedule_manager = None`
                    # release the only reference.
                    sched_mod._schedule_manager.scheduler.shutdown(wait=True)
                except Exception as exc:
                    errors.append(f"scheduler.shutdown: {type(exc).__name__}: {exc}")
            # Drop scheduler.db so the new instance reads a clean
            # jobstore — done as part of file cleanup below.
            sched_mod._schedule_manager = None
        cleared.append("ScheduleManager")
    except Exception as exc:
        errors.append(f"ScheduleManager: {type(exc).__name__}: {exc}")

    # 2. Close JobManager (retention timer + jobs.db) + clear singleton.
    try:
        from .. import jobs as jobs_mod

        with jobs_mod._job_lock:
            jm = jobs_mod._job_manager
            if jm is not None:
                try:
                    jm.close()
                except Exception as exc:
                    errors.append(f"jobmanager.close: {type(exc).__name__}: {exc}")
            jobs_mod._job_manager = None
        cleared.append("JobManager")
    except Exception as exc:
        errors.append(f"JobManager: {type(exc).__name__}: {exc}")

    # 3. Reset SettingsManager (already has a public helper).
    try:
        from ..settings_manager import reset_settings_manager

        reset_settings_manager()
        cleared.append("SettingsManager")
    except Exception as exc:
        errors.append(f"SettingsManager: {type(exc).__name__}: {exc}")

    # 4. Reset JobGate.
    try:
        from ..job_gate import reset_job_gate

        reset_job_gate()
        cleared.append("JobGate")
    except Exception as exc:
        errors.append(f"JobGate: {type(exc).__name__}: {exc}")

    # Close the stores that hold a database open, so their files can be deleted and are reopened empty.
    try:
        from ...library_health import store as health_mod
        from ...markers.store import reset_marker_store

        reset_marker_store()
        with health_mod._default_lock:
            if health_mod._default is not None:
                health_mod._default._conn.close()
                health_mod._default = None
        cleared.append("Stores")
    except Exception as exc:
        errors.append(f"Stores: {type(exc).__name__}: {exc}")

    # 5. Delete on-disk state files from CONFIG_DIR. Each wizard test
    #    expects a pristine first-run state; the reset endpoint
    #    nukes everything that persists between requests.
    config_dir = get_config_dir()
    files_to_delete = (
        "jobs.db",
        "jobs.db-shm",
        "jobs.db-wal",
        "scheduler.db",
        "scheduler.db-shm",
        "scheduler.db-wal",
        "markers.db",
        "markers.db-shm",
        "markers.db-wal",
        "library_health.db",
        "library_health.db-shm",
        "library_health.db-wal",
        "settings.json",
        "setup_state.json",
        # NOT auth.json — the Flask session cookie used by the test
        # client is signed with the Flask secret key (which doesn't
        # change), so the cookie stays valid across resets. Deleting
        # auth.json was forcing the session_cookie_wizard fixture to
        # re-POST /login per test, which tripped Flask-Limiter's rate
        # limit (HTTP 429) within seconds.
        "webhook_history.json",
    )
    # The schedule manager reloads schedules.json, and restores from a backup of it when it is missing.
    schedule_files = tuple(glob.glob("schedules.json*", root_dir=config_dir))
    files_deleted: list[str] = []
    for name in files_to_delete + schedule_files:
        path = os.path.join(config_dir, name)
        if os.path.exists(path):
            try:
                os.remove(path)
                files_deleted.append(name)
            except OSError as exc:
                errors.append(f"unlink {name}: {exc}")

    # 6. Re-start scheduler so the next test gets a working one.
    #    Equivalent to what create_app() does at boot: construct +
    #    start. Done AFTER file cleanup so the new instance reads
    #    a clean schedule jobstore.
    try:
        from .. import scheduler as sched_mod
        from ..app import run_scheduled_job

        sched = sched_mod.get_schedule_manager(config_dir=config_dir)
        # create_app wires this before start(); without it a "run now" on the new scheduler starts no job.
        sched.set_run_job_callback(run_scheduled_job)
        sched.start()
        cleared.append("ScheduleManager:restarted")
    except Exception as exc:
        errors.append(f"ScheduleManager.start: {type(exc).__name__}: {exc}")

    # 7. Drop webhook debounce timers, batches and dedup tables so one test's pending webhook can't fire in the next.
    try:
        from ..webhooks import _history_lock, _webhook_history, reset_webhook_debounce

        reset_webhook_debounce()
        with _history_lock:
            _webhook_history.clear()
        cleared.append("WebhookState")
    except Exception as exc:
        errors.append(f"WebhookState: {type(exc).__name__}: {exc}")

    # Notifications dismissed "for this session" live in process memory, so they outlive the settings file.
    try:
        from ..notifications import reset_session

        reset_session()
        cleared.append("NotificationSession")
    except Exception as exc:
        errors.append(f"NotificationSession: {type(exc).__name__}: {exc}")

    # 8. Seed settings last. Anything above that touched the settings manager made it write defaults, so the file
    #    goes in and the singleton is dropped to re-read it on the next call.
    if seed_settings is not None:
        try:
            from ..settings_manager import reset_settings_manager

            with open(os.path.join(config_dir, "settings.json"), "w", encoding="utf-8") as fh:
                json.dump(seed_settings, fh)
            reset_settings_manager()
            # Same start-up steps as create_app: pending migrations, then the results-versions offers that
            # depend on the stored settings.
            from ...results_versions.state import sync_versions
            from ...upgrade import run_migrations
            from ..settings_manager import get_settings_manager

            run_migrations(get_settings_manager(config_dir))
            sync_versions()
            cleared.append("SettingsManager:seeded")
        except Exception as exc:
            errors.append(f"seed settings: {type(exc).__name__}: {exc}")

    # 9. The JobManager is rebuilt with the app's SocketIO, as create_app does; one built lazily without it emits no
    #    job events to connected clients.
    try:
        from ..app import socketio
        from ..jobs import get_job_manager

        get_job_manager(config_dir=config_dir, socketio=socketio)
        cleared.append("JobManager:rebuilt")
    except Exception as exc:
        errors.append(f"JobManager rebuild: {type(exc).__name__}: {exc}")

    logger.debug(
        "__test_reset: cleared={} files_deleted={} errors={}",
        cleared,
        files_deleted,
        errors,
    )
    return jsonify(
        {
            "cleared_singletons": cleared,
            "deleted_files": files_deleted,
            "errors": errors,
        }
    ), 200
