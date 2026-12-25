"""StepProgress: one FFmpeg step's percent, speed and ETA for the worker row."""

from __future__ import annotations

import io
from unittest.mock import MagicMock, call

from media_preview_generator.markers.progress import StepProgress, read_progress
from tests.markers.fakes import SettableClock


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
