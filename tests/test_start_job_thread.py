"""Starting a job's runner thread, the same for previews, Intro & Credits and audio jobs."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

import pytest

from media_preview_generator.audio_jobs.runner import start_kind_job_async
from media_preview_generator.jobs import admission
from media_preview_generator.loudness.job import LOUDNESS_KIND
from media_preview_generator.markers.job_runner import start_intro_credits_job_async
from media_preview_generator.web.jobs import JobStatus, get_job_manager
from media_preview_generator.web.routes.job_runner import _start_job_async
from media_preview_generator.web.settings_manager import reset_settings_manager

STARTS = {
    "previews": ("previews", _start_job_async),
    "intro_credits": ("intro_credits", start_intro_credits_job_async),
    "loudness": ("loudness", lambda job_id: start_kind_job_async(job_id, LOUDNESS_KIND)),
}
THREAD = "media_preview_generator.jobs.admission.threading.Thread"


@pytest.fixture(autouse=True)
def _jobs(tmp_path, monkeypatch):
    import media_preview_generator.web.jobs as jobs_module

    monkeypatch.setenv("CONFIG_DIR", str(tmp_path))
    reset_settings_manager()
    monkeypatch.setattr(jobs_module, "_job_manager", None)
    monkeypatch.setattr(admission, "_inflight_jobs", set())
    yield
    reset_settings_manager()


def _job(kind: str):
    return get_job_manager().create_job(library_name="x", kind=kind)


@pytest.mark.parametrize("runner", STARTS)
def test_a_waiting_job_gets_one_thread(runner):
    kind, start = STARTS[runner]
    job = _job(kind)

    with patch(THREAD) as thread:
        start(job.id)
        start(job.id)

    thread.assert_called_once()
    thread.return_value.start.assert_called_once()
    assert admission._inflight_jobs == {job.id}


@pytest.mark.parametrize("status", [JobStatus.COMPLETED, JobStatus.FAILED, JobStatus.CANCELLED])
@pytest.mark.parametrize("runner", STARTS)
def test_a_finished_job_gets_no_thread(runner, status):
    kind, start = STARTS[runner]
    job = _job(kind)
    job.status = status

    with patch(THREAD) as thread:
        start(job.id)

    thread.assert_not_called()
    assert admission._inflight_jobs == set()


@pytest.mark.parametrize("runner", STARTS)
def test_a_thread_that_cant_start_leaves_nothing_claimed(runner):
    kind, start = STARTS[runner]
    job = _job(kind)

    with (
        patch(THREAD, return_value=MagicMock(start=MagicMock(side_effect=RuntimeError("can't start new thread")))),
        patch.object(admission, "finish_admission", wraps=admission.finish_admission) as finish,
        pytest.raises(RuntimeError, match="can't start new thread"),
    ):
        start(job.id)

    assert admission._inflight_jobs == set()
    finish.assert_called_once()


def test_what_the_runner_returns_is_called_once_the_job_is_no_longer_claimed():
    job = _job("previews")
    seen: list[bool] = []

    with patch(THREAD) as thread:
        admission.start_job_thread(
            get_job_manager(),
            job.id,
            lambda: lambda: seen.append(job.id in admission._inflight_jobs),
            name="t",
            last_seen=job,
        )
        thread.call_args.kwargs["target"]()

    assert seen == [False]
