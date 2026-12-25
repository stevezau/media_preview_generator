"""Worker availability changes preserve independent manual and quiet-hour holds."""

from __future__ import annotations

from unittest.mock import patch

import pytest

from media_preview_generator.jobs.dispatcher import reset_dispatcher
from media_preview_generator.web.app import create_app
from media_preview_generator.web.settings_manager import get_settings_manager, reset_settings_manager

TOKEN = "test-token-12345678"
DRAIN = "media_preview_generator.web.routes.job_runner.resume_running_and_drain_pending"
NO_GPU = [{"device": "cuda:0", "name": "GPU", "enabled": False, "workers": 0, "ffmpeg_threads": 2}]


SHARED_FLASK_APP = True
MODULE_APP_ENV = {"CONFIG_DIR": "{config_dir}", "WEB_AUTH_TOKEN": TOKEN}


@pytest.fixture(autouse=True)
def _reset_singletons():
    reset_dispatcher()
    yield
    reset_dispatcher()


@pytest.fixture()
def app(shared_flask_app):
    """The module's app, with one disabled GPU and two CPU workers. Modules that import this fixture share an app
    too."""
    with shared_flask_app.app_context():
        sm = get_settings_manager()
        sm.update({"gpu_config": NO_GPU, "cpu_threads": 2})
        sm.processing_paused = False
    return shared_flask_app


def _post(app, url: str, body: dict | None = None):
    response = app.test_client().post(url, json=body or {}, headers={"X-Auth-Token": TOKEN})
    assert response.status_code == 200, response.get_data(as_text=True)
    return response


def _paused(app) -> bool:
    with app.app_context():
        return get_settings_manager().processing_paused


class TestSettingsSaveKeepsPause:
    def test_manual_pause_kept_when_unrelated_setting_saved(self, app):
        _post(app, "/api/processing/pause")

        with patch(DRAIN) as drain:
            _post(app, "/api/settings", {"thumbnail_quality": 3, "cpu_threads": 2})

        assert _paused(app) is True
        drain.assert_not_called()

    def test_quiet_hours_pause_kept_when_unrelated_setting_saved(self, app):
        with app.app_context():
            get_settings_manager().set_processing_pause_reason("quiet_hours", True)

        with patch(DRAIN) as drain:
            _post(app, "/api/settings", {"thumbnail_quality": 3, "cpu_threads": 2})

        assert _paused(app) is True
        drain.assert_not_called()

    def test_zero_workers_wait_without_global_pause_and_restoring_keeps_it_clear(self, app):
        _post(app, "/api/settings", {"cpu_threads": 0})
        assert _paused(app) is False

        with patch(DRAIN) as drain:
            _post(app, "/api/settings", {"cpu_threads": 2})

        assert _paused(app) is False
        drain.assert_not_called()

    def test_zero_workers_stay_a_resource_wait_after_unrelated_save(self, app):
        _post(app, "/api/settings", {"cpu_threads": 0})

        with patch(DRAIN) as drain:
            _post(app, "/api/settings", {"thumbnail_quality": 3, "cpu_threads": 0})

        assert _paused(app) is False
        drain.assert_not_called()

    def test_manual_pause_kept_when_workers_go_to_zero_and_back(self, app):
        _post(app, "/api/processing/pause")
        _post(app, "/api/settings", {"cpu_threads": 0})

        with patch(DRAIN) as drain:
            _post(app, "/api/settings", {"cpu_threads": 2})

        assert _paused(app) is True
        drain.assert_not_called()

    def test_manual_pause_after_auto_pause_kept_when_workers_restored(self, app):
        _post(app, "/api/settings", {"cpu_threads": 0})
        _post(app, "/api/processing/pause")

        with patch(DRAIN) as drain:
            _post(app, "/api/settings", {"cpu_threads": 2})

        assert _paused(app) is True
        drain.assert_not_called()

    def test_quiet_hours_hold_stays_when_workers_restored(self, app):
        _post(app, "/api/settings", {"cpu_threads": 0})
        with app.app_context():
            get_settings_manager().set_processing_pause_reason("quiet_hours", True)

        with (
            patch("media_preview_generator.web.scheduler.is_now_in_any_quiet_window", return_value=True),
            patch(DRAIN) as drain,
        ):
            _post(app, "/api/settings", {"cpu_threads": 2})

        assert _paused(app) is True
        drain.assert_not_called()

    def test_zero_workers_remain_a_resource_wait_after_restart(self, app):
        _post(app, "/api/settings", {"cpu_threads": 0})
        reset_settings_manager()
        restarted = create_app(config_dir=app.config["CONFIG_DIR"])
        with restarted.app_context():
            assert get_settings_manager().cpu_threads == 0, "the restart must load the saved zero-worker settings"

        with patch(DRAIN) as drain:
            _post(restarted, "/api/settings", {"cpu_threads": 2})

        assert _paused(restarted) is False
        drain.assert_not_called()
