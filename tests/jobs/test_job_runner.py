"""The preview runner's start function: a job that is missing or finished never gets a thread."""

from unittest.mock import MagicMock, call, patch

import pytest

from media_preview_generator.job_kinds import JOB_KIND_PREVIEWS
from media_preview_generator.jobs import admission, preview_job
from media_preview_generator.jobs import start as preview_runner
from media_preview_generator.web.job_models import Job, JobStatus


def test_start_job_async_does_not_start_a_job_that_is_gone(monkeypatch):
    jm = MagicMock()
    jm.get_job.return_value = None
    monkeypatch.setattr(preview_runner, "get_job_manager", lambda: jm)
    monkeypatch.setattr(preview_job, "get_job_manager", lambda: jm)
    job_id = "job-gone"
    with (
        patch("media_preview_generator.markers.job_runner.start_intro_credits_job_async") as start,
        patch.object(admission, "threading") as threading_mod,
    ):
        preview_runner.start_job_async(job_id, None)
    start.assert_not_called()
    threading_mod.Thread.assert_not_called()
    assert job_id not in admission._inflight_jobs


@pytest.mark.parametrize("current_status", [None, "cancelled", "completed", "failed", "pending"])
def test_start_job_async_rechecks_terminal_or_deleted_job_before_spawning(current_status, monkeypatch):
    queued = Job(id=f"job-reread-{current_status}", kind=JOB_KIND_PREVIEWS, status=JobStatus.PENDING)
    current = Job(id=queued.id, status=JobStatus(current_status)) if current_status else None
    jm = MagicMock()
    jm.get_job.side_effect = [queued, queued, current]
    monkeypatch.setattr(preview_runner, "get_job_manager", lambda: jm)
    monkeypatch.setattr(preview_job, "get_job_manager", lambda: jm)
    job_id = f"job-reread-{current_status}"
    with (
        patch("media_preview_generator.web.webhook_batching.ensure_pending_webhook", return_value=False) as debounce,
        patch.object(admission, "threading") as threading_mod,
    ):
        try:
            preview_runner.start_job_async(job_id)
            debounce.assert_called_once_with(job_id)
            assert jm.get_job.call_args_list == [call(job_id), call(job_id), call(job_id)]
            if current_status == "pending":
                threading_mod.Thread.return_value.start.assert_called_once()
            else:
                threading_mod.Thread.assert_not_called()
                assert job_id not in admission._inflight_jobs
        finally:
            admission._inflight_jobs.discard(job_id)
