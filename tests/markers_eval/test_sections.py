"""Judging credits by section: found, missed and story sections, the truth file and the gate."""

from __future__ import annotations

import json

import pytest

from tools.markers_eval.sections import SectionsVerdict, judge_sections, load_sections_truth, sections_gate

pytestmark = pytest.mark.tooling

WINTER_SOLDIER = [(7584.7, 7694.7), (7790.7, 8098.7), (8142.7, None)]
DURATION = 8154.1


def test_winter_soldier_plex_finds_all_three():
    assert judge_sections(WINTER_SOLDIER, WINTER_SOLDIER, DURATION) == SectionsVerdict("useful", 3, 0, 0, 0.0)


def test_app_today_finds_only_the_last():
    verdict = judge_sections([(8136.9, None)], WINTER_SOLDIER, DURATION)
    assert (verdict.start, verdict.found, verdict.missed) == ("late", 1, 2)


def test_scoreboard_counts_as_story():
    verdict = judge_sections([(4700.0, 4720.0), (5000.0, None)], [(5000.0, None)], 5400.0)
    assert (verdict.story_sections, verdict.story_s) == (1, 20.0)


def test_edges_within_tolerance_are_not_story():
    assert judge_sections([(4996.0, None)], [(5000.0, None)], 5400.0).story_s == 0.0


def _write(tmp_path, entry):
    path = tmp_path / "truth.json"
    path.write_text(json.dumps({"/m/A.mkv": entry}))
    return str(path)


def test_truth_rejects_overlap(tmp_path):
    entry = {"sections": [[10, 50], [40, 60]], "half": "dev", "kind": "movie", "note": ""}
    with pytest.raises(ValueError, match="overlap"):
        load_sections_truth(_write(tmp_path, entry))


def test_truth_rejects_unknown_half(tmp_path):
    entry = {"sections": [[10, 50]], "half": "test", "kind": "movie", "note": ""}
    with pytest.raises(ValueError, match="half"):
        load_sections_truth(_write(tmp_path, entry))


def test_truth_loads_open_end(tmp_path):
    entry = {"sections": [[10, 50], [60, None]], "half": "held", "kind": "movie", "note": "post-credits"}
    truth = load_sections_truth(_write(tmp_path, entry))["/m/A.mkv"]
    assert truth.sections == ((10.0, 50.0), (60.0, None))


def test_gate_fails_when_app_skips_story_more_often():
    story = SectionsVerdict("useful", 1, 0, 1, 20.0)
    clean = SectionsVerdict("useful", 1, 0, 0, 0.0)
    gate = sections_gate([story, story], [story, clean])
    assert gate["story_files"] is False
    assert gate["useful_starts"] is True
