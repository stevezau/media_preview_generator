"""Fixtures the journey files share: a clean set of web singletons, and an app built from a settings dict."""

from __future__ import annotations

import json
from pathlib import Path

import pytest

from media_preview_generator.web import jobs, scheduler
from media_preview_generator.web.app import create_app
from media_preview_generator.web.settings_manager import reset_settings_manager
from media_preview_generator.web.webhooks import reset_webhook_debounce

JOURNEY_TOKEN = "test-token-12345678"


def _reset_web_state() -> None:
    reset_webhook_debounce()
    with scheduler._schedule_lock:
        if scheduler._schedule_manager is not None:
            scheduler._schedule_manager.stop()
            scheduler._schedule_manager = None
    with jobs._job_lock:
        if jobs._job_manager is not None:
            jobs._job_manager.close()
            jobs._job_manager = None
    reset_settings_manager()


@pytest.fixture(autouse=True)
def _reset_web_singletons():
    """Start and end every journey without the web app's settings, job and schedule managers or webhook state."""
    _reset_web_state()
    yield
    _reset_web_state()


@pytest.fixture
def plex_config_folder(tmp_path: Path) -> str:
    """A Plex config folder that passes validation: a job for a Plex server needs ``Media/localhost`` in it."""
    folder = tmp_path / "plex_cfg"
    (folder / "Media" / "localhost").mkdir(parents=True)
    return str(folder)


@pytest.fixture
def make_journey_app(tmp_path, monkeypatch):
    """Build the web app over a fresh config folder holding ``settings``, signed in by ``token``."""

    def make(settings: dict, *, token: str = JOURNEY_TOKEN):
        config_dir = tmp_path / "config"
        config_dir.mkdir()
        (config_dir / "settings.json").write_text(json.dumps(settings))
        (config_dir / "auth.json").write_text(json.dumps({"token": token}))
        monkeypatch.setenv("WEB_AUTH_TOKEN", token)
        # CONFIG_DIR is pointed at this folder only once its settings.json exists: a thread still finishing the
        # previous test can create the settings singleton at any moment, and one created for an empty folder
        # would be kept by create_app (same config dir) with none of these settings.
        monkeypatch.setenv("CONFIG_DIR", str(config_dir))
        reset_settings_manager()
        return create_app(config_dir=str(config_dir))

    return make
