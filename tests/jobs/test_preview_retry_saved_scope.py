"""A preview retry's saved job holds everything that limits it: a restart or Resume runs it from that row alone."""

from __future__ import annotations

from types import SimpleNamespace
from unittest.mock import MagicMock, patch

import pytest

from media_preview_generator.jobs import lifecycle, preview_outcome
from media_preview_generator.jobs.preview_run import PreviewRun, load_job_config
from media_preview_generator.jobs.run_result import RunResult
from media_preview_generator.web import job_models, jobs

PATH = "/m/Show/S01E01.mkv"


@pytest.fixture
def settings():
    values = {
        "webhook_retry_count": 3,
        "webhook_retry_delay": 30,
        "media_servers": [{"id": f"{kind}-1", "type": kind, "enabled": True} for kind in ("plex", "emby", "jellyfin")],
    }
    return SimpleNamespace(get=lambda key, default=None: values.get(key, default), processing_paused=False)


@pytest.fixture
def manager(tmp_path, monkeypatch, settings):
    jm = jobs.JobManager(str(tmp_path))
    monkeypatch.setattr(lifecycle, "get_job_manager", lambda: jm)
    monkeypatch.setattr("media_preview_generator.web.settings_manager.get_settings_manager", lambda: settings)
    yield jm
    jm.close()


def _finish(manager: jobs.JobManager, job_id: str, start, failures: list | None = None) -> None:
    result = RunResult(webhook_resolution={"unresolved_paths": [PATH], "total_paths": 1})
    run = PreviewRun(result, failures or [], job_id)
    preview_outcome.finish_preview_run(manager, job_id, run, start_retry=start)


def _job(manager: jobs.JobManager, **config) -> job_models.Job:
    job = manager.create_job(library_name="Pilot", config={"webhook_paths": [PATH], "source": "sonarr", **config})
    manager.start_job(job.id)
    return job


def _retries(manager: jobs.JobManager, head_id: str) -> list[job_models.Job]:
    return [
        job
        for job in manager.get_all_jobs()
        if (job.config or {}).get("is_retry") and job.config.get("parent_job_id") == head_id
    ]


@pytest.mark.parametrize("pin", ["plex-1", "emby-1", "jellyfin-1", None])
def test_the_saved_retry_runs_the_same_paths_on_the_same_server(manager, pin):
    saved_at_start = {}

    def start(job_id, overrides):
        saved_at_start.update(manager.get_job(job_id).config)

    head = _job(manager, **({"server_id": pin} if pin else {}))

    _finish(manager, head.id, start)

    assert saved_at_start["webhook_paths"] == [PATH]
    assert saved_at_start["source"] == "sonarr"
    assert saved_at_start.get("server_id") == pin
    (retry,) = _retries(manager, head.id)
    # A restart and Resume start the leftover row with its saved config and nothing else.
    config = SimpleNamespace(plex_library_ids=None, server_id_filter=None, webhook_paths=None, webhook_source=None)
    with patch("media_preview_generator.config.load_config", return_value=config) as load:
        load_job_config(manager, retry.id, retry, dict(retry.config))
    load.assert_called_once_with(server_id=pin)
    assert config.webhook_paths == [PATH]
    assert config.server_id_filter == pin
    assert config.webhook_source == "sonarr"


@pytest.mark.parametrize("retry_of_a_retry", [False, True])
def test_a_retry_whose_thread_cant_start_is_failed_and_the_chain_ends(manager, retry_of_a_retry):
    start = MagicMock(side_effect=RuntimeError("no threads"))
    head = _job(manager, server_id="plex-1")
    current = head
    if retry_of_a_retry:
        manager.upsert_retry_chain_job(
            attempt=1,
            max_attempts=3,
            next_run_at="2099-01-01T00:00:00+00:00",
            wait_seconds=30,
            outcome="scheduled",
            originating_job_id=head.id,
        )
        manager.complete_job(head.id)  # its own run is over
        current = _job(manager, is_retry=True, parent_job_id=head.id, retry_attempt=1, max_retries=3)

    broken = {"file": "/m/broken.mkv", "exit_code": 1, "reason": "bad header"}

    _finish(manager, current.id, start, [broken])

    failed = next(job for job in _retries(manager, head.id) if job.id != current.id)
    assert failed.status is job_models.JobStatus.FAILED
    assert "no threads" in failed.error
    assert manager.get_job(head.id).status not in (job_models.JobStatus.PENDING, job_models.JobStatus.RUNNING)
    assert manager.get_job(head.id).error.count("A retry of this job failed") == 1
    assert any("/m/broken.mkv" in line for line in manager.get_logs(current.id))
    # Nothing of the chain still counts as running, so the job can be deleted without a restart.
    assert manager.delete_job(head.id)


@pytest.mark.parametrize("retry_of_a_retry", [False, True])
def test_a_job_cancelled_while_its_retry_is_made_starts_no_retry(manager, monkeypatch, retry_of_a_retry):
    start = MagicMock()
    head = _job(manager, server_id="plex-1")
    current = head
    if retry_of_a_retry:
        current = _job(manager, is_retry=True, parent_job_id=head.id, retry_attempt=1, max_retries=3)
    create = manager.create_job

    def cancelled_meanwhile(**kwargs):
        retry = create(**kwargs)
        manager.cancel_job(head.id)
        return retry

    monkeypatch.setattr(manager, "create_job", cancelled_meanwhile)

    _finish(manager, current.id, start)

    start.assert_not_called()
    (retry,) = [job for job in _retries(manager, head.id) if job.id != current.id]
    assert retry.status is job_models.JobStatus.CANCELLED
    assert manager.get_job(head.id).status is job_models.JobStatus.CANCELLED
