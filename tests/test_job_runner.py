"""The preview runner's start function: a job that is missing, unreadable or finished never gets a thread."""

from unittest.mock import MagicMock, call, patch

import pytest

from media_preview_generator.job_kinds import JOB_KIND_PREVIEWS
from media_preview_generator.jobs import admission
from media_preview_generator.web.jobs import Job, JobStatus
from media_preview_generator.web.routes import job_runner as preview_runner


@pytest.mark.parametrize("lookup", [None, RuntimeError("jobs.db locked")])
def test_start_job_async_does_not_start_when_the_job_cant_be_read(lookup, monkeypatch):
    jm = MagicMock()
    if isinstance(lookup, Exception):
        jm.get_job.side_effect = lookup
    else:
        jm.get_job.return_value = lookup
    monkeypatch.setattr(preview_runner, "get_job_manager", lambda: jm)
    job_id = f"job-delegation-fallback-{type(lookup).__name__}"
    with (
        patch("media_preview_generator.markers.job_runner.start_intro_credits_job_async") as start,
        patch.object(admission, "threading") as threading_mod,
        patch.object(preview_runner, "logger") as log,
    ):
        preview_runner._start_job_async(job_id, None)
    start.assert_not_called()
    threading_mod.Thread.assert_not_called()
    assert job_id not in admission._inflight_jobs
    if isinstance(lookup, Exception):
        log.error.assert_called_once()


@pytest.mark.parametrize("current_status", [None, "cancelled", "completed", "failed", "pending"])
def test_start_job_async_rechecks_terminal_or_deleted_job_before_spawning(current_status, monkeypatch):
    queued = Job(id=f"job-reread-{current_status}", kind=JOB_KIND_PREVIEWS, status=JobStatus.PENDING)
    current = Job(id=queued.id, status=JobStatus(current_status)) if current_status else None
    jm = MagicMock()
    jm.get_job.side_effect = [queued, current]
    monkeypatch.setattr(preview_runner, "get_job_manager", lambda: jm)
    job_id = f"job-reread-{current_status}"
    with (
        patch("media_preview_generator.web.webhooks.ensure_pending_webhook", return_value=False) as debounce,
        patch.object(admission, "threading") as threading_mod,
    ):
        try:
            preview_runner._start_job_async(job_id)
            debounce.assert_called_once_with(job_id)
            assert jm.get_job.call_args_list == [call(job_id), call(job_id)]
            if current_status == "pending":
                threading_mod.Thread.return_value.start.assert_called_once()
            else:
                threading_mod.Thread.assert_not_called()
                assert job_id not in admission._inflight_jobs
        finally:
            admission._inflight_jobs.discard(job_id)


@pytest.mark.parametrize("known_status", ["pending", "cancelled", "completed", "failed"])
def test_start_job_async_uses_last_known_status_when_locked_reread_fails(known_status, monkeypatch):
    queued = Job(id=f"job-reread-failure-{known_status}", kind=JOB_KIND_PREVIEWS, status=JobStatus(known_status))
    jm = MagicMock()
    jm.get_job.side_effect = [queued, RuntimeError("jobs.db locked")]
    monkeypatch.setattr(preview_runner, "get_job_manager", lambda: jm)
    job_id = f"job-reread-failure-{known_status}"
    with (
        patch("media_preview_generator.web.webhooks.ensure_pending_webhook", return_value=False),
        patch.object(admission, "threading") as threading_mod,
    ):
        try:
            preview_runner._start_job_async(job_id)
            assert jm.get_job.call_args_list == [call(job_id), call(job_id)]
            if known_status == "pending":
                threading_mod.Thread.return_value.start.assert_called_once()
            else:
                threading_mod.Thread.assert_not_called()
                assert job_id not in admission._inflight_jobs
        finally:
            admission._inflight_jobs.discard(job_id)
