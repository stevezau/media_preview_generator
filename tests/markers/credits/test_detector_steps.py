"""Reading further back than the tail, one step at a time."""

# ruff: noqa: F811 - imported fixtures

from __future__ import annotations

from unittest.mock import MagicMock

import pytest

from media_preview_generator.markers.credits import (
    detector,
    detector_ends,
    detector_start,
    frames,
)
from media_preview_generator.subprocesses.freeze import Freeze
from tests.markers.credits.detector_helpers import (
    EPISODE,
    LONG_EPISODE_S,
    FileDecodes,
    find,
    probes,  # noqa: F401 - fixtures
)


class HandClock(Freeze):
    """A Freeze whose clock moves only when told."""

    def __init__(self) -> None:
        super().__init__()
        self.now = 0.0

    def clock(self) -> float:
        return self.now - self.held_s

    def pass_paused_time(self, seconds: float) -> None:
        self.now += seconds
        self.held_s += seconds


class TestStepsBeforeTheTail:
    """Once the run has crossed the tail's edge, the step before the rows read so far is read and put in front while
    the run still starts under 30 s after their first row -- more of the roll, or the story its start needs -- no
    further back than 30 s before the earliest start the decision keeps, and all within one decode's time limit."""

    def _find(self, monkeypatch, decodes, tail_s=None, *, is_episode=True, earliest_start_s=None, gpu=None):
        # An episode on Automatic keeps a credits start from the last 25 % on (decide_model.earliest_credits_start_ms).
        earliest_s = 0.75 * decodes.duration_s if earliest_start_s is None else earliest_start_s
        monkeypatch.setattr(detector.frames, "decode_rows", decodes)
        return find(
            EPISODE,
            duration_ms=decodes.duration_s * 1000,
            is_episode=is_episode,
            tail_s=tail_s,
            gpu=gpu,
            gpu_device_path="cuda:0" if gpu else None,
            earliest_start_s=earliest_s,
        )

    def test_the_workers_progress_callback_and_the_files_length_reach_every_decode(self, monkeypatch, probes):
        sentinel = MagicMock()
        decodes = FileDecodes(1990.0)
        monkeypatch.setattr(detector.frames, "decode_rows", decodes)
        find(
            EPISODE,
            duration_ms=LONG_EPISODE_S * 1000,
            earliest_start_s=0.75 * LONG_EPISODE_S,
            progress_callback=sentinel,
        )
        assert len(decodes.worker) >= 4  # the tail, two steps and a refine window
        assert all(run["progress_callback"] is sentinel for run in decodes.worker)
        assert all(run["duration_s"] == float(LONG_EPISODE_S) for run in decodes.worker)

    def test_a_roll_that_began_200_s_before_the_tail_is_found_on_the_second_step(self, monkeypatch, probes):
        # The tail and the first step are all roll; the second step holds 40 s of story before the roll's first card.
        decodes = FileDecodes(1990.0)
        result = self._find(monkeypatch, decodes)
        assert (result.start_s, result.end_s) == (1990.0, None)
        assert decodes.windows() == [(2190.0, None), (2070.0, 120.0), (1950.0, 120.0), (1970.0, 21.0)]
        assert decodes.windows(scale=2) == []  # answered at 320x180: nothing is read larger
        assert result.key_rows[0][0] == 1950.0
        # The first step keeps the decode's own limit, exactly as before; a later one gets what is left of the shared
        # one.
        assert "timeout_s" not in decodes.calls[0] and "timeout_s" not in decodes.calls[1]
        assert 0 < decodes.calls[2]["timeout_s"] <= detector_ends.LOOK_BACK_TIMEOUT_S
        step = {k: v for k, v in decodes.calls[2].items() if k not in ("start_s", "length_s", "timeout_s")}
        assert step == {k: v for k, v in decodes.calls[1].items() if k not in ("start_s", "length_s")}

    def test_a_roll_that_began_before_the_earliest_start_kept_is_read_no_further_back(self, monkeypatch, probes):
        # Every step is the roll. The second reaches 1950 s, 30 s before the last 25 % (1980 s): a start further back
        # would be refused, so nothing more is read, and the run still starts at the first row read.
        decodes = FileDecodes(1200.0)
        result = self._find(monkeypatch, decodes)
        assert (result.start_s, result.end_s, result.fine_rows) == (None, None, ())
        assert decodes.windows() == [(2190.0, None), (2070.0, 120.0), (1950.0, 120.0)]
        assert result.key_rows[0][0] == 1950.0
        # No answer, so the 640x360 read goes through the same steps, bounded the same way.
        assert decodes.windows(scale=2) == decodes.windows()

    @pytest.mark.parametrize(
        ("roll_from", "start_s", "windows"),
        [
            (2400.0, 2400.0, [(2190.0, None)]),  # inside the tail after story: no step
            (2220.0, 2220.0, [(2190.0, None)]),  # 30 s into the tail after story: no step
            (2160.0, 2160.0, [(2190.0, None), (2070.0, 120.0)]),  # 30 s before the tail
            (2100.0, 2100.0, [(2190.0, None), (2070.0, 120.0)]),  # 90 s before: 30 s of story, just enough
            # Kept as it was: on the tail's first keyframe the step before is story, which the run doesn't carry on
            # into, so the join at the tail's edge is refused (a caption run on a night scene at the tail's start has
            # this shape too).
            (2190.0, None, [(2190.0, None), (2070.0, 120.0)]),
        ],
    )  # fmt: skip
    def test_where_the_tail_or_one_step_answers_nothing_more_is_read_and_the_result_is_the_same(
        self, monkeypatch, probes, roll_from, start_s, windows
    ):
        # Byte for byte what the single step gave: the whole result is compared against the same code reading the
        # first step only, and the only keyframe windows read are the tail and at most that step.
        decodes = FileDecodes(roll_from)
        result = self._find(monkeypatch, decodes)
        assert decodes.windows(keyframes_only=True) == windows
        assert result.start_s == start_s
        one_step = FileDecodes(roll_from)
        monkeypatch.setattr(detector_start, "next_step_start", lambda read_from_s, earliest_start_s: None)
        assert self._find(monkeypatch, one_step) == result
        assert one_step.calls == decodes.calls

    @pytest.mark.parametrize(
        ("duration_s", "roll_from", "windows"),
        [
            # 20 s of story at the start of the first step: the story the start needs is the whole step before it.
            (LONG_EPISODE_S, 2090.0, [(2190.0, None), (2070.0, 120.0), (1950.0, 120.0)]),
            # 10 s into the second step of a 66 min episode (tail at 3510 s, last 25 % at 2970 s).
            (3960, 3280.0, [(3510.0, None), (3390.0, 120.0), (3270.0, 120.0), (3150.0, 120.0)]),
        ],
    )
    def test_a_roll_that_starts_in_a_steps_first_30_s_after_story_is_found(
        self, monkeypatch, probes, duration_s, roll_from, windows
    ):
        decodes = FileDecodes(roll_from, duration_s=duration_s)
        result = self._find(monkeypatch, decodes)
        assert result.start_s == roll_from
        assert decodes.windows(keyframes_only=True) == windows

    @pytest.mark.parametrize(
        ("credits_s", "start_s", "windows"),
        [
            # A 300 s window and 450 s of credits: the first step is all roll, the second holds 90 s of story first.
            (450, 2190.0, [(2340.0, None), (2220.0, 120.0), (2100.0, 120.0), (2170.0, 21.0)]),
            # The roll's first card is the first step's first keyframe: the second step is all story, and that story is
            # what the start needs before it.
            (420, 2220.0, [(2340.0, None), (2220.0, 120.0), (2100.0, 120.0), (2200.0, 21.0)]),
            # 20 s of story at the start of the first step: too little, so the second is read for more.
            (400, 2240.0, [(2340.0, None), (2220.0, 120.0), (2100.0, 120.0), (2220.0, 21.0)]),
        ],
    )  # fmt: skip
    def test_a_users_window_shorter_than_the_credits_steps_back_to_them(
        self, monkeypatch, probes, credits_s, start_s, windows
    ):
        decodes = FileDecodes(LONG_EPISODE_S - credits_s)
        result = self._find(monkeypatch, decodes, tail_s=300.0)
        assert result.start_s == start_s
        assert decodes.windows() == windows

    def test_a_movie_on_automatic_reads_no_step_after_the_first(self, monkeypatch, probes):
        # A 2 h movie: the 900 s tail starts where the 900 s cap does (6300 s), so the first step -- read as it always
        # was -- is already all before any start the decision keeps. A roll filling both gets no answer.
        decodes = FileDecodes(5000.0, duration_s=7200)
        result = self._find(monkeypatch, decodes, is_episode=False, earliest_start_s=6300.0)
        assert (result.start_s, result.fine_rows) == (None, ())
        assert decodes.windows() == [(6300.0, None), (6180.0, 120.0)]

    @pytest.mark.parametrize(
        ("roll_from", "start_s"),
        [
            (1500.0, None),  # began long before the line: read back to 30 s before it, no answer
            (2020.0, None),  # 5 s before the line: 24 s of story read before it, and none further back is read
            (2030.0, 2030.0),  # 5 s after it: the 30 s read before the line is its story
        ],
    )
    def test_a_chosen_tv_window_on_a_45_min_episode_steps_back_only_to_the_25_percent_line(
        self, monkeypatch, probes, roll_from, start_s
    ):
        # A 300 s window: the tail starts at 2400 s. A start before the last 25 % (2025 s) is refused -- it is outside
        # the window, so the window doesn't exempt it -- and the steps stop at 1995 s, the 30 s of story a start on
        # the line needs.
        decodes = FileDecodes(roll_from, duration_s=2700)
        result = self._find(monkeypatch, decodes, tail_s=300.0, earliest_start_s=2025.0)
        assert result.start_s == start_s
        assert decodes.windows(keyframes_only=True) == [
            (2400.0, None), (2280.0, 120.0), (2160.0, 120.0), (2040.0, 120.0), (1995.0, 45.0)
        ]  # fmt: skip

    def test_a_step_that_would_start_past_the_time_limit_is_a_timeout(self, monkeypatch, probes):
        # The first step used up the look-back's time (a stalled mount): the second is never started, and the file is
        # a timeout -- asked again the next day -- not a "nothing found" stored for good.
        monkeypatch.setattr(detector_start, "LOOK_BACK_TIMEOUT_S", 0.0)
        decodes = FileDecodes(1990.0)
        with pytest.raises(frames.DecodeTimeoutError, match="ran past"):
            self._find(monkeypatch, decodes)
        assert decodes.windows() == [(2190.0, None), (2070.0, 120.0)]

    def test_time_paused_during_a_step_doesnt_use_up_the_look_backs_time(self, monkeypatch, probes):
        # Everything is paused for longer than the whole look-back's limit while the first step decodes (its ffmpeg is
        # frozen, frames.run_decode): the second step still gets the time the pause didn't use.
        freeze = HandClock()
        decodes = FileDecodes(1990.0)

        def pause_during_the_first_step(start_s, pause_check):
            if start_s == 2070.0:
                pause_check.pass_paused_time(2 * detector_ends.LOOK_BACK_TIMEOUT_S)

        decodes.on_decode = pause_during_the_first_step
        monkeypatch.setattr(detector.frames, "decode_rows", decodes)
        result = find(
            EPISODE,
            duration_ms=decodes.duration_s * 1000,
            earliest_start_s=0.75 * decodes.duration_s,
            pause_check=freeze,
        )
        assert (result.start_s, result.end_s) == (1990.0, None)
        assert decodes.windows() == [(2190.0, None), (2070.0, 120.0), (1950.0, 120.0), (1970.0, 21.0)]
        assert decodes.calls[2]["timeout_s"] == detector_ends.LOOK_BACK_TIMEOUT_S

    def test_a_later_step_that_runs_out_of_time_is_a_timeout(self, monkeypatch, probes):
        decodes = FileDecodes(1990.0, timeouts=(1950.0,))
        with pytest.raises(frames.DecodeTimeoutError):
            self._find(monkeypatch, decodes)
        assert decodes.windows() == [(2190.0, None), (2070.0, 120.0), (1950.0, 120.0)]

    def test_a_step_under_30_s_is_never_read(self, monkeypatch, probes):
        # A 36 min 8 s episode with a keyframe every 5 s, the roll filling the tail and the first step. The last 25 %
        # is at 1626 s, so a later step could only read 1596-1598 s. That window holds no keyframe, so its decode would
        # give back the 1600 s keyframe the first step already read: a decode for nothing, and it isn't made.
        decodes = FileDecodes(1000.0, duration_s=2168, keyframe_s=5)
        result = self._find(monkeypatch, decodes, earliest_start_s=1626.0)
        assert (result.start_s, result.fine_rows) == (None, ())
        assert decodes.windows() == [(1718.0, None), (1598.0, 120.0)]
        assert result.key_rows[0] == decodes.row(1600.0)
        assert decodes(EPISODE.canonical_path, start_s=1596.0, length_s=2.0, keyframes_only=True) == [
            decodes.row(1600.0)
        ]

    def test_a_remainder_under_30_s_is_read_with_the_step_before_it(self, monkeypatch, probes):
        # A 45 min episode on Automatic: the tail starts at 2250 s and the last 25 % at 2025 s, so the steps may reach
        # 1995 s. A 120 s step from 2130 s would leave 15 s; the step takes it (135 s) instead of a sliver after it.
        decodes = FileDecodes(1500.0, duration_s=2700)
        result = self._find(monkeypatch, decodes)
        assert result.start_s is None
        assert decodes.windows() == [(2250.0, None), (2130.0, 120.0), (1995.0, 135.0)]

    def test_a_later_step_with_no_keyframe_in_it_adds_nothing(self, monkeypatch, probes):
        # No keyframe from 1940 s to 2076 s (a long GOP). The second step, 1950-2070 s, holds none, so ffmpeg gives the
        # 2076 s keyframe after it -- exit 0, on the GPU as on the CPU -- which is the first row the first step already
        # read, and the join drops it.
        decodes = FileDecodes(1990.0, no_keyframes=(1940.0, 2076.0))
        result = self._find(monkeypatch, decodes, gpu="NVIDIA")
        assert (result.start_s, result.fine_rows) == (None, ())
        assert decodes.windows() == [(2190.0, None), (2070.0, 120.0), (1950.0, 120.0)]
        times = [row[0] for row in result.key_rows]
        assert times[0] == 2076.0 and times.count(2076.0) == 1

    def test_a_gpu_failure_on_a_later_step_still_reaches_the_worker(self, monkeypatch, probes):
        decodes = FileDecodes(1990.0, gpu_fails=(1950.0,))
        with pytest.raises(frames.GpuDecodeError, match="exited 1"):
            self._find(monkeypatch, decodes, gpu="NVIDIA")

    def test_the_first_step_running_out_of_time_is_still_a_timeout(self, monkeypatch, probes):
        # As it always was: the file is left alone for a day.
        decodes = FileDecodes(1990.0, timeouts=(2070.0,))
        with pytest.raises(frames.DecodeTimeoutError):
            self._find(monkeypatch, decodes)
