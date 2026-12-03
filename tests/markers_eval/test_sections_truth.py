"""Building the sections truth from sheet and strip labels."""

from __future__ import annotations

from tools.markers_eval.sections_truth import Labels, build_truth, parse_hms

DUR = 8_154_112


def labels(sections, gaps=(), app_after="credits", first="2:06:24") -> Labels:
    return Labels(tuple(sections), tuple(gaps), app_after, first, "")


def test_parse_hms():
    assert parse_hms("2:06:24") == 7584.0
    assert parse_hms("0:59") == 59.0


def test_winter_soldier_keeps_three_sections_split_by_scenes():
    plex = [(7_584_700, 7_694_700), (7_790_700, 8_098_700), (8_142_700, None)]
    found, why = build_truth(DUR, plex, 8_136_900, labels(["credits"] * 3, ["scene", "scene"], first="2:06:25"))
    assert why == ""
    assert found == [(7585.0, 7694.7), (7790.7, 8098.7), (8142.7, None)]


def test_gap_without_a_scene_joins_sections():
    plex = [(5_000_000, 5_100_000), (5_120_000, None)]
    found, _ = build_truth(6_000_000, plex, 5_200_000, labels(["credits", "credits"], ["black"], first="1:23:20"))
    assert found == [(5000.0, None)]


def test_story_sections_are_dropped_and_the_strip_moves_the_start():
    plex = [(4_700_000, 4_720_000), (5_000_000, None)]
    found, _ = build_truth(6_000_000, plex, 5_050_000, labels(["story", "credits"], ["scene"], first="1:23:25"))
    assert found == [(5005.0, None)]


def test_mixed_first_section_starts_at_the_strip():
    plex = [(5_000_000, None)]
    found, _ = build_truth(6_000_000, plex, 5_100_000, labels(["mixed"], first="1:24:00"))
    assert found == [(5040.0, None)]


def test_unsettled_cases_go_to_review():
    plex = [(5_000_000, 5_100_000), (5_200_000, None)]
    assert build_truth(6_000_000, plex, 5_300_000, labels(["credits", "mixed"], ["scene"]))[0] is None
    assert build_truth(6_000_000, plex, 5_300_000, labels(["credits", "credits"], ["scene"], first="before"))[0] is None
    assert build_truth(6_000_000, [(5_000_000, 5_100_000)], 5_500_000,
                       labels(["credits"], ["scene"], first="1:23:20"))[0] is None  # fmt: skip
