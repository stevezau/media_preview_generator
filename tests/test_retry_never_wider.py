"""A retry never runs wider than the job it retries, whatever is missing from it: it fails and says so."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock

import pytest

from media_preview_generator import job_kinds
from media_preview_generator.audio_jobs import runner as audio_runner
from media_preview_generator.jobs import lifecycle, preview_job, preview_outcome
from media_preview_generator.jobs.preview_run import PreviewRun
from media_preview_generator.jobs.run_result import RunResult
from media_preview_generator.loudness.job import run_loudness_job
from media_preview_generator.markers import job_runner
from media_preview_generator.voice.job import run_voice_job
from media_preview_generator.web import job_models, jobs


def _run_preview_retry(job_id: str) -> None:
    job = jobs.get_job_manager().get_job(job_id)
    preview_job._run_once(job_id, dict(job.config))


RUNNERS = {
    job_kinds.JOB_KIND_PREVIEWS: _run_preview_retry,
    job_kinds.JOB_KIND_INTRO_CREDITS: job_runner.run_intro_credits_job,
    job_kinds.JOB_KIND_LOUDNESS: run_loudness_job,
    job_kinds.JOB_KIND_VOICE: run_voice_job,
}


@pytest.fixture
def manager(tmp_path, monkeypatch):
    jm = jobs.JobManager(str(tmp_path))
    values = {"webhook_retry_count": 3, "webhook_retry_delay": 30}
    settings = SimpleNamespace(get=lambda key, default=None: values.get(key, default), processing_paused=False)
    for module in (jobs, lifecycle, preview_job, audio_runner, job_runner):
        monkeypatch.setattr(module, "get_job_manager", lambda: jm)
    for module in (lifecycle, audio_runner, job_runner):
        monkeypatch.setattr(module, "get_settings_manager", lambda: settings)
    monkeypatch.setattr("media_preview_generator.web.settings_manager.get_settings_manager", lambda: settings)
    yield jm
    jm.close()


@pytest.fixture
def loads(monkeypatch):
    """Every runner loads the config before it can list a file."""
    load = MagicMock(side_effect=AssertionError("the retry ran"))
    monkeypatch.setattr("media_preview_generator.config.load_config", load)
    monkeypatch.setattr(audio_runner, "load_config", load)
    monkeypatch.setattr(job_runner, "load_config", load)
    return load


def _chain(manager: jobs.JobManager, kind: str) -> tuple[job_models.Job, job_models.Job]:
    """A head waiting for its retry, and a retry saved with nothing that says which files it is for."""
    head = manager.create_job(library_name="Pilot", config={}, kind=kind)
    manager.start_job(head.id)
    manager.upsert_retry_chain_job(
        attempt=1,
        max_attempts=3,
        next_run_at="2000-01-01T00:00:00+00:00",
        wait_seconds=0,
        outcome="scheduled",
        originating_job_id=head.id,
    )
    config = {"is_retry": True, "parent_job_id": head.id, "retry_attempt": 1, "max_retries": 3}
    return head, manager.create_job(library_name="Retry: Pilot", config=config, kind=kind)


@pytest.mark.parametrize("kind", list(RUNNERS))
def test_a_retry_saved_without_its_files_fails_instead_of_running(manager, loads, kind):
    head, retry = _chain(manager, kind)

    RUNNERS[kind](retry.id)

    loads.assert_not_called()
    retry = manager.get_job(retry.id)
    assert retry.status is job_models.JobStatus.FAILED
    assert lifecycle.RETRY_WITHOUT_FILES in retry.error
    head = manager.get_job(head.id)
    assert head.status is job_models.JobStatus.FAILED
    assert lifecycle.RETRY_WITHOUT_FILES in head.error


@pytest.mark.parametrize("pin", ["plex-1", None])
def test_a_preview_job_cancelled_and_deleted_while_it_runs_queues_no_retry(manager, pin):
    job = manager.create_job(library_name="Pilot", config={"webhook_paths": ["/m/a.mkv"], "server_id": pin})
    manager.start_job(job.id)
    manager.cancel_job(job.id)
    assert manager.delete_job(job.id)
    start = MagicMock()
    result = RunResult(webhook_resolution={"unresolved_paths": ["/m/a.mkv"], "total_paths": 1})

    preview_outcome.finish_preview_run(manager, job.id, PreviewRun(result, [], job.id), start_retry=start)

    start.assert_not_called()
    assert manager.get_all_jobs() == []
