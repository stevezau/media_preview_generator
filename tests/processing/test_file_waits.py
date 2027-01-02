"""The wait every job type gives a file another job of its kind is working on."""

from __future__ import annotations

from media_preview_generator.processing.file_waits import OTHER_JOB_LIMIT_S, another_job_wait, waiting_line


def test_another_job_wait() -> None:
    held = [True]
    wait = another_job_wait(lambda: held[0])
    assert (wait.waits_for, wait.limit_s, wait.resume, wait.result) == ("another job", OTHER_JOB_LIMIT_S, None, None)
    assert wait.ready() is False
    held[0] = False
    assert wait.ready() is True


def test_waiting_line() -> None:
    assert waiting_line("analysing this file") == (
        "another job is analysing this file. This job checks it again when that one is done; "
        "the worker takes other files meanwhile"
    )
