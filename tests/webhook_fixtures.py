"""Fixtures the webhook test files share.

A file loads them with ``pytest_plugins = ["tests.webhook_fixtures"]`` and opts in with ``pytest.mark.usefixtures``.
"""

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from media_preview_generator.web import webhooks as wh
from media_preview_generator.web.settings_manager import reset_settings_manager


def _clear_webhook_state() -> None:
    reset_settings_manager()
    wh.reset_webhook_debounce()
    with wh._history_lock:
        wh._webhook_history.clear()


@pytest.fixture
def clean_webhook_state():
    """No settings manager, debounce timer, dedup memory or history carried from one test to the next."""
    _clear_webhook_state()
    yield
    _clear_webhook_state()


@pytest.fixture
def no_early_scan():
    """Keep scheduling a webhook from starting the early-refresh thread, which can outlive the test."""
    # Not monkeypatch: its undo runs after other fixtures' patches of the same name and would put their mock back.
    with patch.object(wh, "_kick_early_scan"):
        yield


@pytest.fixture
def previews_on_for_every_path(monkeypatch):
    """For tests of batching and delays: every path gets a preview job. Which files get one is covered in
    tests/journeys/test_journey_webhook_jobs_per_feature.py."""
    monkeypatch.setattr(wh, "_previews_wanted", lambda path, pin: True)


@pytest.fixture
def webhook_mocks():
    """Stand-ins for what batching a webhook touches: the debounce Timer, the early refresh, the job manager, the
    settings and the job starter.

    Put a setting the test needs in ``values``. ``jobs`` is the job manager, which creates and finds ``job`` and keeps
    its config as the real one does.
    """
    values: dict = {}
    job = MagicMock()
    job.id = "batch-job"
    with (
        patch.object(wh.threading, "Timer", return_value=MagicMock(daemon=True)) as timer,
        patch.object(wh, "_kick_early_scan") as kick,
        patch.object(wh, "get_job_manager") as get_jobs,
        patch.object(wh, "get_settings_manager") as get_settings,
        patch("media_preview_generator.web.routes._start_job_async") as start,
    ):
        jobs = get_jobs.return_value
        jobs.get_job.return_value = job

        def create_job(**kwargs):
            job.config = dict(kwargs.get("config") or {})
            return job

        def merge_job_config(job_id, updates, *, remove=()):
            merged = {**job.config, **updates}
            job.config = {key: value for key, value in merged.items() if key not in remove}
            return True

        jobs.create_job.side_effect = create_job
        jobs.merge_job_config.side_effect = merge_job_config
        get_settings.return_value = MagicMock(processing_paused=False)
        get_settings.return_value.get.side_effect = lambda key, default=None: values.get(key, default)
        yield SimpleNamespace(timer=timer, kick=kick, jobs=jobs, job=job, start=start, values=values)
