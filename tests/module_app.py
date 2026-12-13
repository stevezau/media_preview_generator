"""One Flask app per test module, with settings put back between tests.

``create_app`` costs about 0.6 s, so a module whose tests only read and write settings builds it once. Import the
fixtures into the module (``from tests.module_app import module_flask_app, shared_flask_app  # noqa: F401``). conftest's
``client`` is built on ``flask_app``, so a module that wants the shared app under that name adds::

    @pytest.fixture
    def flask_app(shared_flask_app):
        return shared_flask_app

A module that needs more than the defaults sets these module-level names (all optional):

- ``MODULE_APP_ENV``: environment variables set while the app is built and used.
- ``MODULE_APP_SETTINGS``: what ``settings.json`` holds before ``create_app`` runs.
- ``MODULE_APP_AUTH_TOKEN``: written to ``auth.json`` before ``create_app`` runs.
- ``MODULE_APP_CONFIG``: extra ``app.config`` entries.
"""

from __future__ import annotations

import copy
import json

import pytest


@pytest.fixture(scope="module")
def module_flask_app(request, tmp_path_factory):
    """The app, built once, and the settings it started with.

    Builds what conftest's ``_neutralize_create_app`` leaves out for a function-scoped app, and ends it at the module's
    end: no prewarm threads, no logging handlers and no node registry health loop; the schedule manager is stopped.
    """
    import media_preview_generator.logging_config as lc_mod
    import media_preview_generator.web.app as app_mod
    import media_preview_generator.web.scheduler as sched_mod
    from media_preview_generator.nodes import registry as registry_mod
    from media_preview_generator.web.routes import clear_gpu_cache
    from media_preview_generator.web.settings_manager import get_settings_manager, reset_settings_manager

    module = request.module
    env = getattr(module, "MODULE_APP_ENV", {})
    seed_settings = getattr(module, "MODULE_APP_SETTINGS", None)
    auth_token = getattr(module, "MODULE_APP_AUTH_TOKEN", None)
    app_config = getattr(module, "MODULE_APP_CONFIG", {})

    config_dir = tmp_path_factory.mktemp("module_app")
    if auth_token is not None:
        (config_dir / "auth.json").write_text(json.dumps({"token": auth_token}))
    if seed_settings is not None:
        (config_dir / "settings.json").write_text(json.dumps(seed_settings))

    noop = lambda *a, **kw: None  # noqa: E731
    with pytest.MonkeyPatch.context() as mp:
        for name, value in env.items():
            mp.setenv(name, value.format(config_dir=config_dir) if isinstance(value, str) else value)
        mp.setattr("media_preview_generator.web.auth.AUTH_FILE", str(config_dir / "auth.json"))
        mp.setattr("media_preview_generator.web.auth.get_config_dir", lambda: str(config_dir))
        mp.setattr(app_mod, "_prewarm_caches", noop)
        mp.setattr(app_mod, "_start_node_registry", noop)
        mp.setattr(lc_mod, "setup_logging", noop)
        mp.setattr(app_mod, "setup_logging", noop, raising=False)
        registry_mod.set_registry(None)
        reset_settings_manager()
        clear_gpu_cache()
        app = app_mod.create_app(config_dir=str(config_dir))
        app.config["TESTING"] = True
        app.config.update(app_config)
        baseline = copy.deepcopy(get_settings_manager()._settings)
        try:
            yield app, baseline
        finally:
            with sched_mod._schedule_lock:
                if sched_mod._schedule_manager is not None:
                    sched_mod._schedule_manager.stop()
                    sched_mod._schedule_manager = None
            registry_mod.set_registry(None)
            reset_settings_manager()


@pytest.fixture
def shared_flask_app(module_flask_app):
    """The module's app with the settings it started with."""
    from media_preview_generator.web.settings_manager import get_settings_manager

    app, baseline = module_flask_app
    sm = get_settings_manager()
    with sm._lock:
        sm._settings = copy.deepcopy(baseline)
        sm._save()
    return app
