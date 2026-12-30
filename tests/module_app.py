"""One Flask app per test module, with settings put back between tests.

``create_app`` costs about 0.6 s, so a module whose tests only read and write settings builds it once.

Most modules opt in with one line, ``SHARED_FLASK_APP = True`` (or the name of a profile in ``PROFILES``): conftest's
``flask_app`` and ``tests/markers/conftest.py``'s ``app`` then serve the shared app.

A module that needs more than the defaults sets these module-level names (all optional; each overrides the profile):

- ``MODULE_APP_ENV``: environment variables set while the app is built and used (``{config_dir}`` is filled in).
- ``MODULE_APP_SETTINGS``: what ``settings.json`` holds before ``create_app`` runs.
- ``MODULE_APP_AUTH_TOKEN``: written to ``auth.json`` before ``create_app`` runs.
- ``MODULE_APP_CONFIG``: extra ``app.config`` entries.

Between tests the app gets back its starting settings, ``auth.json``, setup progress and ``app.config``, an empty job
list, no schedules, a fresh rate limiter, no Intro & Credits database, no webhook debounce or history, and no
dismissed notifications. Files a test adds to the app's folder are deleted. A test that changes another singleton
belongs on a per-test app.
"""

from __future__ import annotations

import copy
import json
import os
import shutil

import pytest

# Named starting points a module picks with ``SHARED_FLASK_APP = "<name>"``.
PROFILES: dict[str, dict] = {
    # A fixed access token from the environment and CSRF off, setup not complete.
    "api_token": {
        "env": {"CONFIG_DIR": "{config_dir}", "WEB_AUTH_TOKEN": "test-token-12345678", "WEB_PORT": "8099"},
        "config": {"WTF_CSRF_ENABLED": False},
    },
    # Setup complete, a fixed access token, CSRF off: what tests/markers/conftest.py's ``app`` builds.
    "signed_in": {
        "env": {"CONFIG_DIR": "{config_dir}", "WEB_AUTH_TOKEN": "test-token-12345678"},
        "settings": {"setup_complete": True},
        "config": {"WTF_CSRF_ENABLED": False},
    },
}


# True while ``module_flask_app`` builds the app, so conftest's ``_close_job_managers`` leaves the app's job manager to
# the module instead of closing it when the first test ends.
building_shared_app = False


def _option(module, name: str, key: str, default):
    """A module-level ``MODULE_APP_<NAME>`` if set, else the module's profile entry, else ``default``."""
    if hasattr(module, f"MODULE_APP_{name}"):
        return getattr(module, f"MODULE_APP_{name}")
    profile = PROFILES.get(getattr(module, "SHARED_FLASK_APP", None), {})
    return profile.get(key, default)


@pytest.fixture(scope="module")
def module_flask_app(request, tmp_path_factory):
    """The app, built once, its starting settings and its folder.

    Builds what conftest's ``_neutralize_create_app`` leaves out for a function-scoped app, and ends it at the module's
    end: no prewarm threads, logging handlers, node health loop or memory trim; the job manager is closed and the
    schedule manager is stopped. That holds for the ones it built even when a test dropped or replaced them.
    """
    import media_preview_generator.logging_config as lc_mod
    import media_preview_generator.web.app as app_mod
    import media_preview_generator.web.jobs as jobs_mod
    import media_preview_generator.web.scheduler as sched_mod
    from media_preview_generator.gpu.cache import clear_gpu_cache
    from media_preview_generator.nodes import registry as registry_mod
    from media_preview_generator.web.settings_manager import get_settings_manager, reset_settings_manager

    module = request.module
    env = _option(module, "ENV", "env", {})
    seed_settings = _option(module, "SETTINGS", "settings", None)
    auth_token = _option(module, "AUTH_TOKEN", "auth_token", None)
    app_config = _option(module, "CONFIG", "config", {})

    config_dir = tmp_path_factory.mktemp("module_app")
    if auth_token is not None:
        (config_dir / "auth.json").write_text(json.dumps({"token": auth_token}))
    if seed_settings is not None:
        (config_dir / "settings.json").write_text(json.dumps(seed_settings))

    noop = lambda *a, **kw: None  # noqa: E731
    with pytest.MonkeyPatch.context() as mp:
        mp.setenv("CONFIG_DIR", str(config_dir))
        for name, value in env.items():
            mp.setenv(name, value.format(config_dir=config_dir) if isinstance(value, str) else value)
        mp.setattr("media_preview_generator.web.auth.AUTH_FILE", str(config_dir / "auth.json"))
        registry_mod.set_registry(None)
        reset_settings_manager()
        clear_gpu_cache()
        # create_app reuses an existing schedule manager, which an earlier module on this worker may have bound to
        # its own folder; the app's schedules must live in this module's folder.
        with sched_mod.schedule_lock:
            if sched_mod.schedule_manager is not None:
                sched_mod.schedule_manager.stop()
                sched_mod.schedule_manager = None
        global building_shared_app
        building_shared_app = True
        try:
            # Only while it is built: that can be in the middle of a test, with conftest's own stand-ins for these in
            # place, and putting those back at the module's end would leave them for every later test.
            with pytest.MonkeyPatch.context() as building:
                # The app's first start migrates settings by asking the host for its GPUs; the module may be built
                # before the per-test stand-in for that call is in place.
                building.setattr("media_preview_generator.gpu.detect.detect_all_gpus", lambda *a, **kw: [])
                building.setattr(app_mod, "_prewarm_caches", noop)
                building.setattr(app_mod, "_start_node_registry", noop)
                building.setattr(app_mod, "start_memory_trim", noop)
                building.setattr(app_mod, "_start_plex_webhook_secret_move", noop)
                building.setattr(lc_mod, "setup_logging", noop)
                building.setattr(app_mod, "setup_logging", noop, raising=False)
                app = app_mod.create_app(config_dir=str(config_dir))
        finally:
            building_shared_app = False
        built_job_manager, built_schedule_manager = jobs_mod.job_manager, sched_mod.schedule_manager
        app.config["TESTING"] = True
        app.config.update(app_config)
        baseline = copy.deepcopy(get_settings_manager()._settings)
        files_baseline = {path.name for path in config_dir.iterdir()}
        auth_path = config_dir / "auth.json"
        auth_baseline = auth_path.read_bytes() if auth_path.exists() else None
        config_baseline = dict(app.config)
        try:
            yield app, baseline, config_baseline, config_dir, files_baseline, auth_baseline
        finally:
            _close_job_manager()
            with sched_mod.schedule_lock:
                if sched_mod.schedule_manager is not None:
                    sched_mod.schedule_manager.stop()
                    sched_mod.schedule_manager = None
            # A test may have dropped or replaced either singleton; closing and stopping twice is harmless.
            built_job_manager.close()
            built_schedule_manager.stop()
            registry_mod.set_registry(None)
            reset_settings_manager()


def _close_job_manager() -> None:
    """Close the job manager the app opened (its jobs.db and retention timers) and forget it."""
    from media_preview_generator.web import jobs as jobs_mod

    with jobs_mod.job_lock:
        if jobs_mod.job_manager is not None:
            jobs_mod.job_manager.close()
            jobs_mod.job_manager = None


def _reset_job_manager(config_dir) -> None:
    """Drop every job the last test made, running or not, and the flags and worker state that went with them.

    A test that closed the manager (a restore does) leaves its jobs in ``jobs.db``, which the next manager would load.
    """
    from media_preview_generator.web import jobs as jobs_mod

    jm = jobs_mod.job_manager
    if jm is None:
        for suffix in ("", "-wal", "-shm"):
            (config_dir / f"jobs.db{suffix}").unlink(missing_ok=True)
        return
    with jm._lock:
        jm._running_job_ids.clear()
        ids = list(jm._jobs)
    for job_id in ids:
        jm.delete_job(job_id)
    with jm._lock:
        jm._worker_statuses.clear()
        jm._cancellation_flags.clear()
        jm._pause_flags.clear()
        jm._active_worker_pools.clear()
        # A deleted job's previews stay in the app's total, which the next test's Dashboard would show.
        jm._removed_jobs_previews = 0
        if jm._storage is not None:
            jm._storage._conn.execute("DELETE FROM totals")


def _reset_schedules() -> None:
    """Delete every schedule the last test made."""
    from media_preview_generator.web import scheduler as sched_mod

    manager = sched_mod.schedule_manager
    if manager is None:
        return
    for schedule in manager.get_all_schedules():
        manager.delete_schedule(schedule["id"])


def _reset_marker_db(config_dir) -> None:
    """Forget the Intro & Credits store the last test opened, and the database file it left in the app's folder."""
    from media_preview_generator.markers.store import reset_marker_store

    reset_marker_store()
    for suffix in ("", "-wal", "-shm"):
        try:
            os.unlink(os.path.join(config_dir, "markers.db" + suffix))
        except FileNotFoundError:
            pass


def _restore_config_dir(config_dir, files_baseline: set[str], auth_baseline: bytes | None) -> None:
    """Delete files a test added to the app's folder and put ``auth.json`` back as it was built."""
    for path in config_dir.iterdir():
        if path.name in files_baseline:
            continue
        if path.is_dir():
            shutil.rmtree(path, ignore_errors=True)
        else:
            path.unlink(missing_ok=True)
    auth_path = config_dir / "auth.json"
    if auth_baseline is None:
        auth_path.unlink(missing_ok=True)
    elif not auth_path.exists() or auth_path.read_bytes() != auth_baseline:
        auth_path.write_bytes(auth_baseline)


def _reset_webhook_and_notification_state() -> None:
    """Drop webhook debounce timers, dedup history and session-dismissed notifications, as ``/api/__test/reset``
    does."""
    from media_preview_generator.web.notifications import reset_session
    from media_preview_generator.web.webhook_batching import reset_webhook_debounce
    from media_preview_generator.web.webhook_history import history_lock, webhook_history

    reset_webhook_debounce()
    with history_lock:
        webhook_history.clear()
    reset_session()


@pytest.fixture
def shared_flask_app(module_flask_app):
    """The module's app with the settings it started with and no jobs."""
    from media_preview_generator.gpu.cache import clear_gpu_cache
    from media_preview_generator.web.routes._helpers import limiter
    from media_preview_generator.web.settings_manager import get_settings_manager

    app, baseline, config_baseline, config_dir, files_baseline, auth_baseline = module_flask_app
    # A test that reset the singleton must not send the restore to another folder.
    sm = get_settings_manager(str(config_dir))
    with sm._lock:
        sm._settings = copy.deepcopy(baseline)
        sm._setup_state = {}
        sm._load_failed = False
        sm._refused_write_logged = False
        sm._save()
    for leftover in (*config_dir.glob("setup_state.json*"), *config_dir.glob("*.bak")):
        leftover.unlink(missing_ok=True)
    _restore_config_dir(config_dir, files_baseline, auth_baseline)
    app.config.clear()
    app.config.update(config_baseline)
    _reset_job_manager(config_dir)
    _reset_schedules()
    _reset_marker_db(config_dir)
    _reset_webhook_and_notification_state()
    clear_gpu_cache()
    limiter.reset()
    return app
