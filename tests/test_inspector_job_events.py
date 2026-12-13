"""What a job tells the Inspector page about itself: its kind and the files it works on.

The page matches a job to the open file from the job's ``config`` (``file_paths`` / ``webhook_paths``) or its
workers' ``current_file``, and tells an Intro & Credits job from a preview job by ``kind``. The events that carry
the job are covered in ``test_jobs.py`` and ``test_socketio.py``; the page's own reading is covered by the browser
tests in ``tests/e2e/test_inspector_behaviours.py``.
"""

from __future__ import annotations

from media_preview_generator.job_kinds import JOB_KIND_INTRO_CREDITS
from media_preview_generator.web.jobs import Job, JobProgress, WorkerStatus


def test_an_intro_credits_job_reports_the_kind_the_page_checks() -> None:
    assert JOB_KIND_INTRO_CREDITS == "intro_credits"
    assert Job(id="job-1", kind=JOB_KIND_INTRO_CREDITS).to_dict()["kind"] == "intro_credits"


def test_a_job_says_which_files_it_works_on_where_the_page_looks() -> None:
    job = Job(
        id="job-2",
        config={"file_paths": ["/m/a.mkv"], "webhook_paths": ["/m/b.mkv"]},
        progress=JobProgress(current_file="/m/c.mkv", workers=[WorkerStatus(current_file="/m/d.mkv")]),
    ).to_dict()
    assert job["config"]["file_paths"] == ["/m/a.mkv"]
    assert job["config"]["webhook_paths"] == ["/m/b.mkv"]
    assert job["progress"]["current_file"] == "/m/c.mkv"
    assert job["progress"]["workers"][0]["current_file"] == "/m/d.mkv"
