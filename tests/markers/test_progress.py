"""A file's one bar over all its steps (FileProgress), and a step's own percent, speed and ETA (StepProgress)."""

from __future__ import annotations

import io
from unittest.mock import MagicMock, call

import pytest

from media_preview_generator.markers.progress import FileProgress, StepProgress, one_of, read_progress
from tests.markers.fakes import SettableClock


def _bar(report) -> list[float]:
    """The file's percent after each value ``report`` sends."""
    callback = MagicMock()
    report(FileProgress(callback))
    return [call.args[0] for call in callback.call_args_list]


def _step(progress, *percents: float) -> None:
    for percent in percents:
        progress(percent, 1.0, 2.0, "3.0x", 4.0)


def test_each_step_goes_on_from_where_the_last_one_ended():
    def report(progress):
        _step(progress, 0, 50, 100)
        _step(progress, 0, 100)
        _step(progress, 10, 100)

    assert _bar(report) == [0, 25, 50, 50, 75, 76.25, 87.5]


def test_a_step_run_again_on_the_cpu_never_moves_the_bar_back():
    def report(progress):
        _step(progress, 0, 60)
        _step(progress, 0, 100)

    assert _bar(report) == [0, 30, 30, 65]


def test_a_source_leaves_room_for_the_ones_still_to_come():
    def report(progress):
        progress.next_source(later=1)
        _step(progress, 0, 100)
        progress.next_source(later=0)
        _step(progress, 0, 100)

    assert _bar(report) == [0, 25, 25, 62.5]


def test_a_source_starts_a_new_step_even_when_its_first_report_is_past_the_last_ones():
    def report(progress):
        progress.next_source(later=1)
        _step(progress, 20)
        progress.next_source(later=0)
        _step(progress, 40)

    assert _bar(report) == [5, 24]


def test_a_reader_that_counts_all_its_work_fills_its_share_and_holds_while_a_part_is_read_once_more():
    callback = MagicMock()
    progress = FileProgress(callback, step_fills=1.0)
    progress.next_source(later=1)
    _step(progress, 0, 80, 0, 50, 100)
    progress.next_source(later=0)
    _step(progress, 50, 100)
    progress.finish()  # already full: nothing more to say
    assert [call.args[0] for call in callback.call_args_list] == [0, 40, 40, 45, 50, 75, 100]


def test_the_bar_is_full_once_nothing_is_left_to_read():
    def report(progress):
        _step(progress, 0, 100)
        progress.finish()

    assert _bar(report) == [0, 50, 100]


def test_a_file_that_needed_no_step_shows_no_bar():
    assert _bar(lambda progress: progress.finish()) == []


def test_the_steps_own_speed_and_eta_are_passed_on():
    callback = MagicMock()
    FileProgress(callback)(50.0, 30.0, 60.0, "2.0x", 15.0)
    assert callback.call_args == call(25.0, 30.0, 60.0, "2.0x", 15.0)


def test_a_percent_out_of_range_stays_on_the_bar():
    assert _bar(lambda progress: _step(progress, -5, 250)) == [0, 50]


def test_runs_that_make_one_step_share_its_percent():
    callback = MagicMock()
    for n in (1, 2, 4):
        one_of(callback, n, 4)(50.0, 30.0, 60.0, None, None)
    assert callback.call_args_list == [call(p, 30.0, 60.0, None, None) for p in (12.5, 37.5, 87.5)]
    assert one_of(None, 1, 4) is None


def test_percent_is_clamped_to_the_steps_length():
    callback = MagicMock()
    step = StepProgress(callback, total_s=60.0, clock=SettableClock(100.0))
    step.update(30.0)
    step.update(90.0)
    step.update(-5.0)
    assert [call.args[0] for call in callback.call_args_list] == [50.0, 100.0, 0.0]
    assert callback.call_args_list[1].args[1:3] == (60.0, 60.0)


def test_speed_and_remaining_are_computed_from_the_clock():
    clock, callback = SettableClock(100.0), MagicMock()
    step = StepProgress(callback, total_s=100.0, clock=clock)
    step.update(10.0)
    assert callback.call_args.args[3:] == (None, None)  # too early for a speed
    clock.now += 5.0
    step.update(20.0)
    percent, done, total, speed, remaining = callback.call_args.args
    assert (percent, done, total, speed) == (20.0, 20.0, 100.0, "4.0x")
    assert remaining == 20.0  # 80 s left at 4 media seconds per second


@pytest.mark.parametrize(("total_s", "speed", "remaining"), [(1.0, None, None), (4.9, None, None), (5.0, "0.5x", 5.0)])
def test_a_step_of_a_few_seconds_has_no_speed(total_s, speed, remaining):
    # FFmpeg takes about as long to start as a clip that short takes to read: the speed would be the start's.
    clock, callback = SettableClock(100.0), MagicMock()
    step = StepProgress(callback, total_s=total_s, clock=clock)
    clock.now += total_s  # twice as long as the half it read
    step.update(total_s / 2)
    assert callback.call_args.args == (50.0, total_s / 2, total_s, speed, remaining)


def test_speed_comes_from_the_pause_aware_clock_not_ffmpegs():
    clock, callback = SettableClock(100.0), MagicMock()
    step = StepProgress(callback, total_s=100.0, clock=clock)
    clock.now += 10.0  # the clock leaves paused time out, so only 10 s of running time passed
    step.update(20.0)
    assert callback.call_args.args[3:] == ("2.0x", 40.0)


def test_a_failing_callback_is_swallowed_and_logged_once(monkeypatch):
    from media_preview_generator.markers import progress

    warnings = MagicMock()
    monkeypatch.setattr(progress.logger, "warning", warnings)
    step = StepProgress(MagicMock(side_effect=RuntimeError("boom")), total_s=10.0, clock=SettableClock(100.0))
    step.update(1.0)
    step.update(2.0)
    assert warnings.call_count == 1


def test_maybe_gives_nothing_without_a_callback_or_a_length():
    assert StepProgress.maybe(None, 10.0) is None
    assert StepProgress.maybe(MagicMock(), 0.0) is None
    assert StepProgress.maybe(MagicMock(), None) is None
    assert StepProgress.maybe(MagicMock(), 10.0) is not None


def test_read_progress_reports_each_block_and_survives_a_failing_callback():
    callback = MagicMock(side_effect=RuntimeError("boom"))
    stream = io.BytesIO(
        b"out_time_us=2000000\nspeed=1.4x\nprogress=continue\nout_time_us=4000000\nspeed=N/A\nprogress=end\n"
    )

    read_progress(stream, callback)

    assert callback.call_args_list == [call(2.0, 1.4), call(4.0, None)]
    assert stream.read() == b""  # drained to the end, or ffmpeg would block on a full pipe


def test_progress_blocks_report_seconds_and_speed_and_na_speed_is_none():
    seen = []
    stream = io.BytesIO(
        b"out_time_us=2000000\nspeed=1.4x\nprogress=continue\n"
        b"out_time_ms=5500000\nspeed=N/A\nprogress=continue\n"
        b"out_time_us=N/A\nspeed=2.0x\nprogress=continue\n"
        b"out_time_us=9000000\nspeed= 3.0x\nprogress=end\n"
    )
    read_progress(stream, lambda seconds, speed: seen.append((seconds, speed)))
    assert seen == [(2.0, 1.4), (5.5, None), (9.0, 3.0)]  # the N/A time block reports nothing
