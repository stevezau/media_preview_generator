"""Segmentation of per-window speech probabilities into Plex's per-second speech map."""

from __future__ import annotations

import pytest

from media_preview_generator.voice.detector import speech_seconds, speech_segments

W = 512


def test_starts_at_half():
    assert speech_segments([0.49, 0.49]) == []
    assert speech_segments([0.1, 0.5, 0.1, 0.1]) == [(W, 3 * W)]


def test_hysteresis_band_keeps_speech():
    # 0.36 is neither a start nor an end: the segment runs on to the quiet window after it.
    assert speech_segments([0.9, 0.36, 0.36, 0.1, 0.1]) == [(0, 4 * W)]


@pytest.mark.parametrize(("prob", "windows"), [(0.34, 2), (0.35, 3)], ids=["below ends it", "at it goes on"])
def test_speech_ends_only_below_the_end_threshold(prob, windows):
    assert speech_segments([0.9, prob, prob]) == [(0, windows * W)]


def test_band_does_not_start_speech():
    assert speech_segments([0.36, 0.4, 0.49]) == []


def test_ends_after_one_quiet_window_exactly():
    # One quiet window sets the end mark; the next quiet window (512 samples later) closes at that first window's end.
    assert speech_segments([0.9, 0.1, 0.1, 0.1]) == [(0, 2 * W)]
    # One quiet window followed by the end of audio is still open and runs to the last full window.
    assert speech_segments([0.9, 0.1]) == [(0, 2 * W)]


def test_quiet_then_loud_resets_end():
    assert speech_segments([0.9, 0.1, 0.9, 0.1, 0.1]) == [(0, 4 * W)]


def test_band_between_quiet_windows_does_not_reset_end():
    assert speech_segments([0.9, 0.1, 0.4, 0.1]) == [(0, 2 * W)]


def test_open_segment_runs_to_last_full_window():
    assert speech_segments([0.1, 0.9, 0.9, 0.9]) == [(W, 4 * W)]


def test_no_min_length_single_window_counts():
    assert speech_segments([0.9, 0.1, 0.1]) == [(0, 2 * W)]
    assert speech_segments([0.9]) == [(0, W)]


def test_two_segments():
    assert speech_segments([0.9, 0.1, 0.1, 0.1, 0.9, 0.1, 0.1]) == [(0, 2 * W), (4 * W, 6 * W)]


def test_empty_probs():
    assert speech_segments([]) == []
    assert speech_seconds([], 3) == [False, False, False]


def test_floor_seconds_start_and_end():
    # start 7999 floors to second 0, end 16001 floors to 2: seconds 0 and 1 are speech.
    assert speech_seconds([(7999, 16001)], 4) == [True, True, False, False]
    # start 8000 and end 8001: second 1 starts and ends inside it, so nothing between them.
    assert speech_seconds([(8000, 8001)], 3) == [False, False, False]
    assert speech_seconds([(8000, 16000)], 3) == [False, True, False]


def test_segment_past_duration_truncated():
    assert speech_seconds([(0, 80000)], 3) == [True, True, True]


def test_audio_shorter_than_duration_pads_false():
    assert speech_seconds([(0, 16000)], 5) == [True, True, False, False, False]
