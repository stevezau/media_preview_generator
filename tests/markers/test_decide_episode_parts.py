"""A file holding several episodes places credits at each episode's end."""

from __future__ import annotations

import pytest

from media_preview_generator.marker_types import Candidate, MarkerType, Source
from media_preview_generator.markers.decide import decide
from media_preview_generator.markers.decide_model import DecisionContext, episode_parts, part_edges_ms, sanity_problem


@pytest.mark.parametrize(
    ("name", "parts"),
    [
        ("SpongeBob SquarePants (1999) - S01E04-E05 - Bubblestand and Ripped Pants.mkv", 2),
        ("Show - S01E04E05 - Two.mkv", 2),
        ("Show - S01E04-E06 - Three.mkv", 3),
        ("Show - S01E04 - One.mkv", 1),
        ("Movie (2020).mkv", 1),
        ("Show - S01E04 - E05 - Two.mkv", 2),
        ("Show - S01E04 - Everything.mkv", 1),
        ("Show - S01E01-E40.mkv", 1),
        ("Show - S01E03-E10.mkv", 1),
        ("Show - S01E01E05.mkv", 1),
        ("Show - S01E01E02E03.mkv", 3),
        ("Show - S01E01-02.mkv", 2),
        ("Show - S01E01-02-03.mkv", 3),
        ("Show - S01E01-03.mkv", 3),
        ("Show - S01E01.S01E02.mkv", 2),
        ("Show - S01E01-S01E02.mkv", 2),
        ("Show - S01E01 & E02.mkv", 2),
        ("Show - S01E01+E02.mkv", 2),
        ("Show - S01E01xE02.mkv", 2),
        ("Show - S01E05-02.mkv", 1),
        ("Show - S01E04 - S01E04 [WEBDL-1080p].mkv", 1),
        ("Show - S01E01-5.1.mkv", 1),
        ("Show.S01E04.One.S01E05.mkv", 2),
        ("Show - S01E04 - One - S01E05 - Two - S01E06 - Three.mkv", 3),
        ("Show - S01E04-E05 - Two - S01E06 - Three.mkv", 3),
        ("Show - S01E04 - One - S01E05-E06 - Two.mkv", 3),
        ("Show - S01E04 - One - S01E05E06.mkv", 3),
        ("Show - S01E04 - One - S01E05-E07 - Three.mkv", 4),
        ("Show - S01E04 - One - S02E05-E06 - Two.mkv", 1),
        ("Show - S01E04 - One - S01E07 - Four.mkv", 1),
        ("Show - S01E04 - One - S02E05.mkv", 1),
        ("Show - S01E04 - One - s01e04.mkv", 1),
    ],
)
def test_episodes_a_file_holds_by_its_name(name: str, parts: int) -> None:
    assert episode_parts(f"/tv/Show/Season 01/{name}") == parts


def test_each_episode_but_the_last_has_an_edge() -> None:
    assert part_edges_ms(1_400_000, 2) == [(665_000, 735_000)]
    assert part_edges_ms(1_400_000, 1) == []
    assert part_edges_ms(2_100_000, 3) == [(665_000, 735_000), (1_365_000, 1_435_000)]


def _credits(start_ms: int) -> Candidate:
    return Candidate(MarkerType.CREDITS, start_ms, start_ms + 9_000, Source.CREDITS_TEXT)


def _ctx(parts: int) -> DecisionContext:
    return DecisionContext(1_413_000, False, frozenset({MarkerType.CREDITS}), (), episode_parts=parts)


def test_credits_at_an_episodes_end_in_a_double_episode_are_placed() -> None:
    assert sanity_problem(_credits(707_000), _ctx(2)) is None


@pytest.mark.parametrize(
    "source",
    [
        Source.SERVER_MARKERS,
        Source.SERVER_MARKERS_IMPORTED,
        Source.CHAPTERS,
        Source.INTRODB,
        Source.THEINTRODB,
        Source.SKIPDB,
    ],
)
def test_only_credit_text_places_credits_at_an_episodes_end(source: Source) -> None:
    # 707 s is inside the first episode's edge, where the credit text answer above is accepted.
    other = Candidate(MarkerType.CREDITS, 707_000, None, source)
    assert sanity_problem(other, _ctx(2)) == "credits starts before the last 25% of the file"


@pytest.mark.parametrize(("parts", "starts"), [(2, [707_000, 1_380_000]), (1, [1_380_000])], ids=["double", "single"])
def test_a_double_episode_is_decided_with_credits_at_each_episodes_end(parts: int, starts: list[int]) -> None:
    sections = [
        Candidate(MarkerType.CREDITS, 707_000, 716_000, Source.CREDITS_TEXT, origin="Directed by"),
        Candidate(MarkerType.CREDITS, 1_380_000, None, Source.CREDITS_TEXT, origin="Cast", credit_roll=True),
    ]
    decision = decide(sections, _ctx(parts), {})[MarkerType.CREDITS]
    assert [m.start_ms for m in decision.markers] == starts


def test_credits_mid_file_in_a_single_episode_are_refused() -> None:
    assert sanity_problem(_credits(707_000), _ctx(1)) is not None


def test_credits_away_from_an_episodes_end_in_a_double_episode_are_refused() -> None:
    assert sanity_problem(_credits(400_000), _ctx(2)) is not None


@pytest.mark.parametrize("start_ms", [671_175, 741_825], ids=["earliest", "latest"])
def test_the_ends_of_an_episodes_edge_are_part_of_it(start_ms: int) -> None:
    assert sanity_problem(_credits(start_ms), _ctx(2)) is None
