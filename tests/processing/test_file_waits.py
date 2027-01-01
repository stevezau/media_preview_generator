"""Who is working on a file, and the wait of a job that finds another on it."""

from __future__ import annotations

import pytest

from media_preview_generator.processing.file_waits import (
    LEAVE_AFTER_S,
    OTHER_JOB_LIMIT_S,
    another_job_wait,
    holder_paused,
    holding,
    left_to_paused_job,
)
from tests.helpers.fake_clock import FakeClock

KEY = ("loudness", "/data/x.mkv")


def test_the_wait_is_ready_when_the_file_is_free() -> None:
    wait = another_job_wait(KEY, lambda: False, None)
    assert (wait.waits_for, wait.limit_s, wait.resume) == ("another job", OTHER_JOB_LIMIT_S, None)
    assert wait.ready() is True


def test_the_wait_is_not_ready_while_the_holder_runs() -> None:
    clock = FakeClock()
    with holding(KEY, lambda: False):
        assert holder_paused(KEY) is False
        wait = another_job_wait(KEY, lambda: True, None, clock)
        assert wait.ready() is False
        clock.advance(LEAVE_AFTER_S)
        assert wait.ready() is False


def test_the_wait_is_ready_once_the_holder_pauses() -> None:
    paused, clock = [False], FakeClock()
    wait = another_job_wait(KEY, lambda: True, None, clock)
    with holding(KEY, lambda: paused[0]):
        assert wait.ready() is False
        paused[0] = True
        assert holder_paused(KEY) is True
        assert wait.ready() is False
        clock.advance(LEAVE_AFTER_S - 0.1)
        assert wait.ready() is False
        clock.advance(0.1)
        assert wait.ready() is True


def test_jobs_that_pause_and_resume_a_moment_apart_keep_the_file() -> None:
    holder, own, held = [False], [False], [True]
    clock = FakeClock()
    wait = another_job_wait(KEY, lambda: held[0], lambda: own[0], clock)
    with holding(KEY, lambda: holder[0]):
        holder[0] = True
        assert wait.ready() is False
        clock.advance(1)
        own[0] = True
        # Both stay paused far longer than the delay.
        for _ in range(3):
            assert wait.ready() is False
            clock.advance(LEAVE_AFTER_S * 100)
        own[0] = False
        assert wait.ready() is False
        clock.advance(1)
        holder[0] = False
        assert wait.ready() is False
        clock.advance(LEAVE_AFTER_S * 2)
        assert wait.ready() is False
        held[0] = False
        assert wait.ready() is True


@pytest.mark.parametrize("interruption", ["holder-resumes", "this-job-pauses"])
def test_a_look_that_would_not_leave_the_file_starts_the_delay_again(interruption) -> None:
    holder, own = [True], [False]
    clock = FakeClock()
    wait = another_job_wait(KEY, lambda: True, lambda: own[0], clock)
    with holding(KEY, lambda: holder[0]):
        assert wait.ready() is False
        clock.advance(LEAVE_AFTER_S - 1)
        holder[0], own[0] = (False, False) if interruption == "holder-resumes" else (True, True)
        assert wait.ready() is False
        holder[0], own[0] = True, False
        clock.advance(1)
        assert wait.ready() is False
        clock.advance(LEAVE_AFTER_S - 0.1)
        assert wait.ready() is False
        clock.advance(0.1)
        assert wait.ready() is True


def test_a_file_freed_during_the_delay_goes_on_at_once() -> None:
    held, clock = [True], FakeClock()
    wait = another_job_wait(KEY, lambda: held[0], None, clock)
    with holding(KEY, lambda: True):
        assert wait.ready() is False
        held[0] = False
        assert wait.ready() is True


def test_another_keys_holder_says_nothing_about_this_one() -> None:
    with holding(("voice", "/data/x.mkv"), lambda: True):
        assert holder_paused(KEY) is False


def test_the_entry_is_gone_after_the_block() -> None:
    with holding(KEY, lambda: True):
        pass
    assert holder_paused(KEY) is False


def test_the_entry_is_gone_after_an_exception_in_the_block() -> None:
    with pytest.raises(ValueError), holding(KEY, lambda: True):
        raise ValueError("broken")
    assert holder_paused(KEY) is False


def test_a_check_that_raises_counts_as_not_paused_and_is_logged_once(loguru_caplog) -> None:
    def broken() -> bool:
        raise RuntimeError("no job")

    clock = FakeClock()
    with holding(KEY, broken):
        assert holder_paused(KEY) is False
        wait = another_job_wait(KEY, lambda: True, None, clock)
        assert wait.ready() is False
        clock.advance(LEAVE_AFTER_S)
        assert wait.ready() is False

    lines = [r.getMessage() for r in loguru_caplog.records if "is paused" in r.getMessage()]
    assert len(lines) == 1, lines


def test_a_holder_without_a_check_records_nothing() -> None:
    with holding(KEY, lambda: True), holding(KEY, None):
        # None leaves what is recorded alone, and removes nothing on the way out.
        assert holder_paused(KEY) is True
    with holding(KEY, None):
        assert holder_paused(KEY) is False


@pytest.mark.parametrize(
    ("holder", "own", "given_up"),
    [(True, None, True), (True, False, True), (True, True, False), (False, False, False), (False, True, False)],
    ids=["no-check", "holder-paused", "both-paused", "both-running", "only-this-job-paused"],
)
def test_a_file_is_left_to_a_paused_job_only_by_a_job_that_runs(holder, own, given_up) -> None:
    own_paused = None if own is None else lambda: own
    with holding(KEY, lambda: holder):
        assert left_to_paused_job(KEY, own_paused) is given_up
        clock = FakeClock()
        wait = another_job_wait(KEY, lambda: True, own_paused, clock)
        assert wait.ready() is False
        clock.advance(LEAVE_AFTER_S)
        assert wait.ready() is given_up
        # A file nobody holds goes on, paused or not.
        assert another_job_wait(KEY, lambda: False, own_paused).ready() is True


def test_an_own_check_that_raises_counts_as_not_paused_and_is_logged_once(loguru_caplog) -> None:
    def broken() -> bool:
        raise RuntimeError("no job")

    with holding(KEY, lambda: True):
        clock = FakeClock()
        wait = another_job_wait(KEY, lambda: True, broken, clock)
        assert wait.ready() is False
        clock.advance(LEAVE_AFTER_S)
        assert (wait.ready(), wait.ready()) == (True, True)

    lines = [r.getMessage() for r in loguru_caplog.records if "is paused" in r.getMessage()]
    assert len(lines) == 1, lines
