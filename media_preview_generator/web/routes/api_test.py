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
from collections.abc import Callable
from typing import Any

from flask import jsonify, request
from loguru import logger

from ...utils import get_config_dir
from . import api, reset_routes_enabled
from ._helpers import read_json_object


@api.route("/__test/version-cache", methods=["POST"])
def __test_version_cache():
    """Replace the cached update check with the posted result. Test-only.

    The navbar's update dot comes from this cache, and the real check asks GitHub, so e2e tests
    pin the answer here instead.
    """
    if not reset_routes_enabled():
        return jsonify({"error": "test reset is disabled"}), 403

    from .. import system_info

    result = request.get_json(force=True)
    with system_info.version_cache_lock:
        system_info.version_cache["result"] = result
        system_info.version_cache["fetched_at"] = time.monotonic()
    return jsonify(result), 200


def _step(label: str, action: Callable[[], None], cleared: list[str], errors: list[str], *, done: str = "") -> None:
    """Run one part of the reset: record ``done`` (or ``label``) as cleared, or why it failed, and go on."""
    try:
        action()
        cleared.append(done or label)
    except Exception as exc:
        errors.append(f"{label}: {type(exc).__name__}: {exc}")


def _stop_scheduler(errors: list[str]) -> None:
    from .. import scheduler as sched_mod

    with sched_mod.schedule_lock:
        if sched_mod.schedule_manager is not None:
            try:
                # ScheduleManager.stop() doesn't wait, which leaks APScheduler threads and SQLAlchemy connections
                # across rapid resets: after ~40 per worker the Flask subprocess ran out of threads and Playwright
                # crashed the worker mid-test. Wait for the old thread before dropping the only reference.
                sched_mod.schedule_manager.scheduler.shutdown(wait=True)
            except Exception as exc:
                errors.append(f"scheduler.shutdown: {type(exc).__name__}: {exc}")
        sched_mod.schedule_manager = None


def _close_job_manager(errors: list[str]) -> None:
    """Close the job manager (its retention timer and jobs.db) and drop the singleton."""
    from .. import jobs as jobs_mod

    with jobs_mod.job_lock:
        jm = jobs_mod.job_manager
        if jm is not None:
            try:
                jm.close()
            except Exception as exc:
                errors.append(f"jobmanager.close: {type(exc).__name__}: {exc}")
        jobs_mod.job_manager = None


def _reset_settings() -> None:
    from ..settings_manager import reset_settings_manager

    reset_settings_manager()


def _reset_gate() -> None:
    from ..job_gate import reset_job_gate

    reset_job_gate()


def _close_stores() -> None:
    """Close the stores that hold a database open, so their files can be deleted and are reopened empty."""
    from ...library_health.store import reset_health_store
    from ...markers.store import reset_marker_store

    reset_marker_store()
    reset_health_store()


def _delete_state_files(config_dir: str, errors: list[str]) -> list[str]:
    """Delete everything in ``config_dir`` that persists between requests; the names that were there."""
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
        # Not auth.json: the test client's session cookie is signed with the Flask secret, which doesn't change, so it
        # stays valid across resets. Deleting it made every test sign in again and trip the sign-in rate limit.
        "webhook_history.json",
    )
    # The schedule manager reloads schedules.json, and restores from a backup of it when it is missing.
    schedule_files = tuple(glob.glob("schedules.json*", root_dir=config_dir))
    deleted: list[str] = []
    for name in files_to_delete + schedule_files:
        path = os.path.join(config_dir, name)
        if os.path.exists(path):
            try:
                os.remove(path)
                deleted.append(name)
            except OSError as exc:
                errors.append(f"unlink {name}: {exc}")
    return deleted


def _start_scheduler(config_dir: str) -> None:
    """Build and start a scheduler as app start does: one built lazily by the next request is never started."""
    from .. import scheduler as sched_mod
    from ..app import run_scheduled_job

    sched = sched_mod.get_schedule_manager(config_dir=config_dir)
    # create_app wires this before start(); without it a "run now" on the new scheduler starts no job.
    sched.set_run_job_callback(run_scheduled_job)
    sched.start()


def _drop_webhook_state() -> None:
    """Drop webhook debounce timers, batches and history, so one test's pending webhook can't fire in the next."""
    from ..webhook_batching import reset_webhook_debounce
    from ..webhook_history import history_lock, webhook_history

    reset_webhook_debounce()
    with history_lock:
        webhook_history.clear()


def _reset_notification_session() -> None:
    """Notifications dismissed "for this session" live in process memory, so they outlive the settings file."""
    from ..notifications import reset_session

    reset_session()


def _seed_settings(config_dir: str, seed: dict) -> None:
    from ...results_versions.state import sync_versions
    from ...upgrade import run_migrations
    from ..settings_manager import get_settings_manager, reset_settings_manager

    with open(os.path.join(config_dir, "settings.json"), "w", encoding="utf-8") as fh:
        json.dump(seed, fh)
    reset_settings_manager()
    # The same start-up steps as create_app: pending migrations, then the results-versions offers that depend on the
    # stored settings.
    run_migrations(get_settings_manager(config_dir))
    sync_versions()


def _rebuild_job_manager(config_dir: str) -> None:
    """With the app's SocketIO, as create_app builds it: one built lazily emits no job events to connected clients."""
    from ..app import socketio
    from ..jobs import get_job_manager

    get_job_manager(config_dir=config_dir, socketio=socketio)


@api.route("/__test/reset", methods=["POST"])
def __test_reset() -> Any:
    """Nuke all in-memory + on-disk state, then seed the posted ``settings`` if any. Test-only."""
    # Checked again here, so an app that somehow loaded this module still can't run the reset.
    if not reset_routes_enabled():
        return jsonify({"error": "test reset is disabled"}), 403

    seed_settings = read_json_object(may_be_empty=True).get("settings")
    if seed_settings is not None and not isinstance(seed_settings, dict):
        return jsonify({"error": "settings must be an object"}), 400

    cleared: list[str] = []
    errors: list[str] = []
    _step("ScheduleManager", lambda: _stop_scheduler(errors), cleared, errors)
    _step("JobManager", lambda: _close_job_manager(errors), cleared, errors)
    _step("JobGate", _reset_gate, cleared, errors)
    _step("Stores", _close_stores, cleared, errors)

    config_dir = get_config_dir()
    files_deleted = _delete_state_files(config_dir, errors)
    # After its file is gone: a background thread that reads settings before that loads the old ones again.
    _step("SettingsManager", _reset_settings, cleared, errors)

    # After the file clean-up, so the new scheduler reads a clean jobstore.
    _step(
        "ScheduleManager.start",
        lambda: _start_scheduler(config_dir),
        cleared,
        errors,
        done="ScheduleManager:restarted",
    )
    _step("WebhookState", _drop_webhook_state, cleared, errors)
    _step("NotificationSession", _reset_notification_session, cleared, errors)
    # Seeded after those: anything above that touched the settings manager made it write defaults.
    if seed_settings is not None:
        _step(
            "seed settings",
            lambda: _seed_settings(config_dir, seed_settings),
            cleared,
            errors,
            done="SettingsManager:seeded",
        )
    _step(
        "JobManager rebuild",
        lambda: _rebuild_job_manager(config_dir),
        cleared,
        errors,
        done="JobManager:rebuilt",
    )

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
