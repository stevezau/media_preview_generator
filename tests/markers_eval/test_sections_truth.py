"""Building the sections truth from sheet labels and per-frame strip labels."""

from __future__ import annotations

import pytest

from tools.markers_eval.sections_sample import strip_times
from tools.markers_eval.sections_truth import Labels, build_truth, window_sections

pytestmark = pytest.mark.tooling

TIMES = [float(t) for t in range(1000, 1060, 2)]  # 30 frames, 2 s apart


def test_names_over_footage_coming_and_going_stay_one_section():
    tiles = "SSSSS" + "CSCSCCSC" + "C" * 17
    assert window_sections(TIMES, tiles) == [(1010.0, None)]


def test_a_scene_of_twenty_seconds_splits_the_credits():
    tiles = "SSS" + "CCCC" + "S" * 10 + "C" * 13
    assert window_sections(TIMES, tiles) == [(1006.0, 1014.0), (1034.0, None)]


def test_black_never_splits_and_trailing_black_keeps_it_open():
    tiles = "SS" + "CCC" + "B" * 12 + "CC" + "B" * 11
    assert window_sections(TIMES, tiles) == [(1004.0, None)]


def test_credits_ending_inside_the_window_end_on_the_next_frame():
    tiles = "SS" + "CCC" + "S" * 25
    assert window_sections(TIMES, tiles) == [(1004.0, 1010.0)]


def _labels(sections, gaps, tiles) -> Labels:
    return Labels(tuple(sections), tuple(gaps), tiles, "")


def test_open_window_section_runs_through_plex_and_later_sections_follow():
    duration = 6_000_000
    plex = [(5_000_000, 5_200_000), (5_300_000, None)]
    times = strip_times(5000.0, 5010.0, duration / 1000)
    tiles = "S" * 14 + "C" * (len(times) - 14)
    found, why = build_truth(duration, plex, 5_010_000, _labels(["credits", "credits"], ["scene"], tiles))
    assert why == ""
    assert found == [(times[14], 5200.0), (5300.0, None)]


def test_credits_on_the_first_frame_and_wrong_frame_counts_go_to_review():
    plex = [(5_000_000, None)]
    times = strip_times(5000.0, 5010.0, 6000.0)
    assert build_truth(6_000_000, plex, 5_010_000, _labels(["credits"], [], "C" * len(times)))[0] is None
    assert build_truth(6_000_000, plex, 5_010_000, _labels(["credits"], [], "SC"))[0] is None


def test_credits_open_at_the_strip_end_with_a_later_plex_section_go_to_review():
    duration = 6_000_000
    plex = [(5_000_000, 5_020_000), (5_300_000, None)]
    times = strip_times(5000.0, 5010.0, duration / 1000)
    tiles = "S" * 14 + "C" * (len(times) - 14)
    found, why = build_truth(duration, plex, 5_010_000, _labels(["story", "credits"], ["scene"], tiles))
    assert found is None and "gap before Plex's next section" in why
