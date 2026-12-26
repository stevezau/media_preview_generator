"""Queuing the same retry twice makes one retry job, on each retry path, with a real job manager."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from media_preview_generator.audio_jobs import runner as audio_runner
from media_preview_generator.jobs import lifecycle
from media_preview_generator.loudness import job as loudness_job
from media_preview_generator.markers import job_runner as markers_runner
from media_preview_generator.markers import triggers
from media_preview_generator.web import job_models, jobs


@pytest.fixture
def manager(tmp_path):
    jm = jobs.JobManager(str(tmp_path))
    yield jm
    jm.close()


@pytest.fixture
def settings():
    values = {"webhook_retry_count": 3, "webhook_retry_delay": 30}
    return SimpleNamespace(get=lambda key, default=None: values.get(key, default), processing_paused=False)


def _start_that_checks_the_manager_lock(jm: jobs.JobManager) -> MagicMock:
    """A start that fails when the job manager's lock is held: the job gate's lock is taken while starting."""

    def start(job_id):
        assert not jm._lock._is_owned(), "the retry was started inside the job manager's retry slot"

    return MagicMock(side_effect=start)


def _retries(jm: jobs.JobManager, head_id: str) -> list[job_models.Job]:
    return [
        job
        for job in jm.get_all_jobs()
        if (job.config or {}).get("is_retry") and (job.config or {}).get("parent_job_id") == head_id
    ]


def test_markers_queue_retry_twice_makes_one_retry_job(manager, settings, monkeypatch):
    start = _start_that_checks_the_manager_lock(manager)
    monkeypatch.setattr(markers_runner, "get_job_manager", lambda: manager)
    monkeypatch.setattr(lifecycle, "get_job_manager", lambda: manager)
    monkeypatch.setattr(triggers, "get_job_manager", lambda: manager)
    monkeypatch.setattr(markers_runner, "get_settings_manager", lambda: settings)
    monkeypatch.setattr(lifecycle, "get_settings_manager", lambda: settings)
    monkeypatch.setattr(markers_runner, "start_intro_credits_job_async", start)
    monkeypatch.setattr(triggers, "start_intro_credits_job_async", start)
    head = manager.create_job(library_name="Pilot", config={"source": "sonarr", "file_paths": ["/m/a.mkv"]})

    cfg = dict(head.config)  # the first call turns the head into a chain row, so the second starts from the same config
    args = (head, cfg, {markers_runner.NOT_ON_DISK: {"/m/a.mkv"}}, {})
    first = markers_runner._queue_retry(*args)
    second = markers_runner._queue_retry(*args)

    (retry,) = _retries(manager, head.id)
    assert first == second == ["/m/a.mkv"]
    start.assert_called_once_with(retry.id)


def test_audio_retry_that_cant_be_started_is_failed_and_reported(manager, settings, monkeypatch):
    monkeypatch.setattr(audio_runner, "get_job_manager", lambda: manager)
    monkeypatch.setattr(audio_runner, "get_settings_manager", lambda: settings)
    monkeypatch.setattr(loudness_job, "start_loudness_job_async", MagicMock(side_effect=RuntimeError("no threads")))
    head = manager.create_job(library_name="Loudness", config={"source": "sonarr", "file_paths": ["/m/a.mkv"]})

    with pytest.raises(audio_runner._RetryNotQueuedError, match="its job couldn't be started"):
        audio_runner._queue_retry(head, dict(head.config), ["/m/a.mkv"], {}, spec=loudness_job.LOUDNESS_KIND)

    (retry,) = _retries(manager, head.id)
    assert retry.status is job_models.JobStatus.FAILED
    assert "no threads" in retry.error
    assert not manager.get_job(head.id).config.get("is_retry_chain"), "the head was told a retry is coming"


def test_audio_queue_retry_twice_makes_one_retry_job(manager, settings, monkeypatch):
    start = _start_that_checks_the_manager_lock(manager)
    monkeypatch.setattr(audio_runner, "get_job_manager", lambda: manager)
    monkeypatch.setattr(audio_runner, "get_settings_manager", lambda: settings)
    monkeypatch.setattr(loudness_job, "start_loudness_job_async", start)
    head = manager.create_job(library_name="Loudness", config={"source": "sonarr", "file_paths": ["/m/a.mkv"]})

    cfg = dict(head.config)  # the first call turns the head into a chain row, so the second starts from the same config
    kwargs = {"spec": loudness_job.LOUDNESS_KIND, "waits": {"/m/a.mkv": ["Plex"]}}
    first = audio_runner._queue_retry(head, cfg, ["/m/a.mkv"], {}, **kwargs)
    second = audio_runner._queue_retry(head, cfg, ["/m/a.mkv"], {}, **kwargs)

    (retry,) = _retries(manager, head.id)
    assert first == second == ["/m/a.mkv"]
    start.assert_called_once_with(retry.id)
