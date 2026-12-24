"""A file holding several episodes places credits at each episode's end."""

from __future__ import annotations

import pytest

from media_preview_generator.markers.decide import (
    DecisionContext,
    episode_parts,
    part_edges_ms,
    sanity_problem,
)
from media_preview_generator.markers.models import Candidate, MarkerType, Source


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
    return DecisionContext(1_413_000, False, "medium", frozenset({MarkerType.CREDITS}), (), episode_parts=parts)


def test_credits_at_an_episodes_end_in_a_double_episode_are_placed() -> None:
    assert sanity_problem(_credits(707_000), _ctx(2)) is None


def test_a_server_marker_at_an_episodes_end_is_placed_like_any_other() -> None:
    plex = Candidate(MarkerType.CREDITS, 664_000, None, Source.SERVER_MARKERS)
    assert sanity_problem(plex, _ctx(2)) is not None


def test_credits_mid_file_in_a_single_episode_are_refused() -> None:
    assert sanity_problem(_credits(707_000), _ctx(1)) is not None


def test_credits_away_from_an_episodes_end_in_a_double_episode_are_refused() -> None:
    assert sanity_problem(_credits(400_000), _ctx(2)) is not None
