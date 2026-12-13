"""The credits-sections rows on a fake reader and a fake Plex baseline."""

from __future__ import annotations

import pytest

from media_preview_generator.markers.probe import MediaProbe
from tools.markers_eval import sections_command as sc
from tools.markers_eval.plex import PlexMarker, credits_sections
from tools.markers_eval.sections import SectionsTruth

pytestmark = pytest.mark.tooling

DUR = 6_000_000
FILM = "/m/Film (2014)/Film.mkv"
SHOW = "/m/Show/S01E01.mkv"
THREE = ((5000.0, 5100.0), (5200.0, 5600.0), (5700.0, None))


class FakeCache:
    def __init__(self, results: dict[str, dict]) -> None:
        self._results = results
        self.server_sections: dict[str, tuple] = {}

    def result(
        self, path: str, *, is_episode: bool, server_sections: tuple = (), original_title: str | None = None
    ) -> dict:
        self.server_sections[path] = tuple(server_sections)
        return self._results[path]


def probe(path: str) -> MediaProbe:
    return MediaProbe(DUR, ())


def truth(half: str, kind: str = "movie") -> SectionsTruth:
    return SectionsTruth(THREE, half, kind, "")


def three_markers() -> list[PlexMarker]:
    return [
        PlexMarker("credits", 5_700_000, DUR, True),
        PlexMarker("credits", 5_000_000, 5_100_000, False),
        PlexMarker("credits", 5_200_000, 5_600_000, False),
    ]


def run(half: str, results: dict, baseline: dict) -> dict:
    return sc.run_credits_sections(
        {FILM: truth(half)}, half=half, cache=FakeCache(results), baseline=baseline, probe=probe
    )


def test_plex_row_reads_every_credits_marker():
    assert credits_sections(three_markers()) == THREE
    summary = run("dev", {FILM: {"start_s": 5700.0, "end_s": None}}, {FILM: three_markers()})
    assert summary["rows"]["plex"]["movie"]["found"] == 3
    assert summary["rows"]["text"]["movie"]["found"] == 1
    assert summary["rows"]["text"]["movie"]["missed_sections"] == 2


def test_the_reader_is_handed_plexs_credits_sections_to_check():
    cache = FakeCache({FILM: {"start_s": 5700.0, "end_s": None}})
    sc.run_credits_sections(
        {FILM: truth("dev")}, half="dev", cache=cache, baseline={FILM: three_markers()}, probe=probe
    )
    assert cache.server_sections[FILM] == THREE


def test_text_row_reads_sections_when_the_reader_has_them():
    result = {"start_s": 5700.0, "end_s": None, "sections": [[5000.0, 5100.0], [5700.0, None]]}
    summary = run("dev", {FILM: result}, {FILM: three_markers()})
    assert summary["rows"]["text"]["movie"]["found"] == 2
    assert summary["files"][0]["text"]["spans"] == ((5000.0, 5100.0), (5700.0, None))


def test_files_hold_every_rows_verdict_for_a_later_comparison():
    summary = run("dev", {FILM: {"start_s": 5700.0, "end_s": None}}, {FILM: three_markers()})
    (entry,) = summary["files"]
    assert {row: entry[row]["verdict"]["start"] for row in sc.ROWS}["plex"] == "useful"
    assert entry["file"] == FILM


def test_only_the_chosen_half_is_read():
    summary = sc.run_credits_sections(
        {FILM: truth("dev"), SHOW: truth("held", "episode")},
        half="held",
        cache=FakeCache({SHOW: {"start_s": None, "end_s": None}}),
        baseline={},
        probe=probe,
    )
    assert [f["file"] for f in summary["files"]] == [SHOW]
    assert summary["rows"]["plex"]["episode"]["files"] == 1
    assert summary["rows"]["plex"]["movie"]["files"] == 0


def worse_than_plex(half: str) -> dict:
    # Plex has all three sections; the reader finds none, so the sections-found check fails at both levels.
    return run(half, {FILM: {"start_s": None, "end_s": None}}, {FILM: three_markers()})


def test_held_half_gate_failure_exits_1():
    summary = worse_than_plex("held")
    assert not sc.gate_passed(summary)
    assert sc.exit_code(summary) == 1


def test_dev_half_never_gates():
    summary = worse_than_plex("dev")
    assert not sc.gate_passed(summary)
    assert sc.exit_code(summary) == 0


def test_reader_answer_reaches_decide_as_one_flagged_candidate_per_section():
    from tools.markers_eval.credits_text import reader_candidates

    answer = {"start_s": 5287.0, "end_s": None, "sections": [[5191.0, 5249.0, ["Directed by"]], [5287.0, None]]}
    found = reader_candidates(answer)
    assert [(c.start_ms, c.end_ms, c.origin, c.credit_roll) for c in found] == [
        (5_191_000, 5_249_000, "Directed by", False),
        (5_287_000, None, "", True),
    ]
    assert reader_candidates({"start_s": None, "end_s": None, "sections": []}) == []
