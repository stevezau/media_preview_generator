"""Fixtures the journey files share: a clean set of web singletons, and an app built from a settings dict."""

from __future__ import annotations

import json
from collections.abc import Iterator
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from media_preview_generator.web import jobs, scheduler
from media_preview_generator.web import webhooks as wh
from media_preview_generator.web.app import create_app
from media_preview_generator.web.routes import job_runner
from media_preview_generator.web.settings_manager import get_settings_manager, reset_settings_manager

JOURNEY_TOKEN = "test-token-12345678"


def _reset_web_state() -> None:
    wh.reset_webhook_debounce()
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
def reset_web_singletons():
    """Start and end every journey without the web app's settings, job and schedule managers or webhook state."""
    _reset_web_state()
    yield
    _reset_web_state()


def make_plex_config_folder(tmp_path: Path) -> str:
    """A Plex config folder that passes validation: a job for a Plex server needs ``Media/localhost`` in it."""
    folder = tmp_path / "plex_cfg"
    (folder / "Media" / "localhost").mkdir(parents=True)
    return str(folder)


def build_journey_app(tmp_path: Path, monkeypatch, settings: dict, *, token: str = JOURNEY_TOKEN):
    """Build the web app over a fresh config folder holding ``settings``, signed in by ``token``."""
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


@pytest.fixture
def plex_config_folder(tmp_path: Path) -> str:
    return make_plex_config_folder(tmp_path)


@pytest.fixture
def make_journey_app(tmp_path, monkeypatch):
    """:func:`build_journey_app` bound to this test's folder."""

    def make(settings: dict, *, token: str = JOURNEY_TOKEN):
        return build_journey_app(tmp_path, monkeypatch, settings, token=token)

    return make


@pytest.fixture
def plex_emby_app(make_journey_app, plex_config_folder, monkeypatch):
    """An app with one Plex and one Emby server, whose jobs run inline without worker admission."""
    # The synchronous thread shim nests retries before their parent releases its slot.
    # These tests cover retry results; real worker admission has separate threaded coverage.
    monkeypatch.setattr("media_preview_generator.jobs.group_runtime.admission_capacity", lambda kind: None)
    return make_journey_app(
        {
            "setup_complete": True,
            "webhook_enabled": True,
            "webhook_delay": 0,
            "webhook_retry_count": 3,
            "webhook_retry_delay": 30,
            "media_servers": [
                {
                    "id": "plex-1",
                    "type": "plex",
                    "name": "Plex Main",
                    "enabled": True,
                    "url": "http://plex:32400",
                    "auth": {"token": "tok"},
                    "libraries": [{"id": "1", "name": "Movies", "enabled": True}],
                    "output": {"adapter": "plex_bundle", "plex_config_folder": plex_config_folder},
                },
                {
                    "id": "emby-1",
                    "type": "emby",
                    "name": "Emby Spare",
                    "enabled": True,
                    "url": "http://emby:8096",
                    "auth": {"method": "api_key", "api_key": "k"},
                    "libraries": [{"id": "2", "name": "Movies", "enabled": True}],
                    "output": {"adapter": "emby_sidecar"},
                },
            ],
        }
    )


@pytest.fixture
def delay_flow(plex_emby_app) -> Iterator[SimpleNamespace]:
    """Exercise the real webhook routes and job runner with a controlled clock, fake timers and stubbed work."""
    timers: list[SimpleNamespace] = []
    clock = SimpleNamespace(now=datetime.now(UTC))

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None) -> datetime:
            return clock.now if tz else clock.now.replace(tzinfo=None)

    def make_timer(interval: float, target, args=None, kwargs=None) -> SimpleNamespace:
        timer = SimpleNamespace(interval=interval, target=target, args=args or [], kwargs=kwargs or {}, cancelled=False)

        def cancel() -> None:
            timer.cancelled = True

        timer.cancel = cancel
        timer.start = MagicMock()
        timer.fire = lambda: target(*timer.args, **timer.kwargs)
        timers.append(timer)
        return timer

    settings = get_settings_manager()
    settings.set("webhook_delay", 300)
    with (
        plex_emby_app.app_context(),
        patch.object(wh, "datetime", Clock),
        patch.object(job_runner, "datetime", Clock),
        patch.object(wh, "threading", SimpleNamespace(Timer=make_timer)),
        patch.object(wh, "_kick_early_scan") as scans,
        patch("media_preview_generator.web.routes._start_job_async", side_effect=job_runner._start_job_async) as start,
        patch(
            "media_preview_generator.jobs.orchestrator.run_processing", return_value={"outcome": {"generated": 1}}
        ) as run,
    ):
        yield SimpleNamespace(
            client=plex_emby_app.test_client(),
            timers=timers,
            clock=clock,
            scans=scans,
            run=run,
            start=start,
            settings=settings,
        )
        wh.reset_webhook_debounce()


@pytest.fixture
def previews_on_for_every_path(monkeypatch):
    """For tests of webhook batching and delays: every path gets a preview job. Which files get one is covered in
    tests/journeys/test_journey_webhook_jobs_per_feature.py."""
    monkeypatch.setattr("media_preview_generator.web.webhooks._previews_wanted", lambda path, pin: True)
