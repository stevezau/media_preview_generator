"""A file's row for the job's Files panel that can't be written is said once per job, not lost in the Debug log."""

from __future__ import annotations

import pytest
from loguru import logger

from media_preview_generator.jobs.file_results import notify_file_result, set_file_result_callback
from media_preview_generator.processing.generator import ProcessingResult, failure_scope


@pytest.fixture
def lines():
    captured: list[str] = []
    sink = logger.add(captured.append, level="DEBUG", format="{level}|{message}")
    yield captured
    logger.remove(sink)


def _failing_callback(*_args) -> None:
    raise OSError(28, "No space left on device")


@pytest.fixture
def job():
    """Registers a callback that fails, for as many jobs as a test asks for."""
    registered: list[str] = []

    def register(job_id: str) -> None:
        registered.append(job_id)
        set_file_result_callback(_failing_callback, job_id=job_id)

    yield register
    for job_id in registered:
        set_file_result_callback(None, job_id=job_id)


def _notify(job_id: str, file_path: str) -> None:
    with failure_scope(job_id):
        notify_file_result(file_path, ProcessingResult.GENERATED)


def _warnings(lines: list[str]) -> list[str]:
    return [line for line in lines if line.startswith("WARNING|")]


def test_a_lost_row_is_warned_about_once_per_job(job, lines):
    job("job-a")

    _notify("job-a", "/media/one.mkv")
    _notify("job-a", "/media/two.mkv")

    (warning,) = _warnings(lines)
    assert "/media/one.mkv" in warning and "No space left on device" in warning
    # The later one is still found with Debug logging on.
    assert any(line.startswith("DEBUG|") and "/media/two.mkv" in line for line in lines), lines


def test_a_result_outside_any_job_is_warned_about_and_dropped(lines):
    notify_file_result("/media/one.mkv", ProcessingResult.GENERATED)

    (warning,) = _warnings(lines)
    assert "/media/one.mkv" in warning


def test_each_job_gets_its_own_warning(job, lines):
    job("job-a")
    job("job-b")

    _notify("job-a", "/media/one.mkv")
    _notify("job-b", "/media/two.mkv")

    assert ["one.mkv" in line for line in _warnings(lines)] == [True, False]


def test_a_job_that_registers_again_is_warned_again(job, lines):
    """A revived job keeps its id: its second run says so too."""
    job("job-a")
    _notify("job-a", "/media/one.mkv")
    set_file_result_callback(None, job_id="job-a")
    job("job-a")

    _notify("job-a", "/media/one.mkv")

    assert len(_warnings(lines)) == 2
