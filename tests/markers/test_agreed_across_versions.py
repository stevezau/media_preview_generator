"""``base.agreed_across_versions``: which version's markers one Plex item shows for all its versions.

The writes it feeds are covered end to end in ``test_plex_db_publisher.py``.
"""

from __future__ import annotations

import pytest

from media_preview_generator.markers.models import Marker, MarkerType
from media_preview_generator.markers.publishers.base import agreed_across_versions

T = MarkerType
TYPES = (T.INTRO, T.CREDITS)
# Plex's order: lowest (media_items.id, media_parts.id) first.
FIRST, SECOND, THIRD = (1, 1), (2, 2), (3, 3)


def _intro(start_ms: int, end_ms: int, *, locked: bool = False) -> Marker:
    return Marker(T.INTRO, start_ms, end_ms, ("chapters",), locked=locked)


def _credits(start_ms: int, end_ms: int) -> Marker:
    return Marker(T.CREDITS, start_ms, end_ms, ("chapters",))


MINE = _intro(11_000, 37_000)
LATER = _intro(14_000, 40_000)


def _shown(markers, key=SECOND, others=(), prior=()):
    return agreed_across_versions(markers, key, list(others), prior, TYPES)


def _held(*markers):
    """A version's decided markers as the store gives them: every span, by type."""
    return {mtype: tuple(m for m in markers if m.type is mtype) for mtype in {m.type for m in markers}}


class TestTheFirstVersionHoldingATypeDecides:
    @pytest.mark.parametrize("key, sibling_key, want", [(SECOND, FIRST, LATER), (FIRST, SECOND, MINE)])
    def test_plexs_order_picks_the_winner(self, key, sibling_key, want):
        assert _shown([MINE], key, [(sibling_key, _held(LATER))]) == [want]

    def test_the_first_of_three_wins_wherever_the_caller_is(self):
        others = [(THIRD, _held(LATER)), (FIRST, _held(_intro(20_000, 46_000)))]
        assert _shown([MINE], SECOND, others) == [_intro(20_000, 46_000)]

    @pytest.mark.parametrize("decided", [None, {}], ids=["never-decided", "decided-without-any"])
    def test_a_version_without_the_type_takes_no_part(self, decided):
        assert _shown([MINE], SECOND, [(FIRST, decided)]) == [MINE]

    def test_a_type_only_another_version_holds_is_shown_from_it(self):
        assert _shown([], others=[(FIRST, _held(MINE))]) == [MINE]

    def test_a_type_no_version_holds_is_off_the_item(self):
        assert _shown([], others=[(FIRST, {})], prior=[MINE]) == []

    def test_each_type_is_judged_on_its_own(self):
        credits, late_credits = _credits(1_299_000, 1_320_000), _credits(1_302_000, 1_320_000)
        shown = _shown([MINE, credits], others=[(FIRST, _held(late_credits))])
        assert shown == [MINE, late_credits]

    def test_a_type_the_server_doesnt_show_is_left_out(self):
        recap = Marker(T.RECAP, 0, 9_000, ("chapters",))
        assert _shown([MINE], others=[(FIRST, _held(MINE, recap))]) == [MINE]

    def test_a_locked_version_outranks_an_earlier_unlocked_one(self):
        locked = _intro(14_000, 40_000, locked=True)
        shown = _shown([MINE], FIRST, [(SECOND, _held(locked))])
        assert shown == [LATER]  # its times, with the caller's own (unlocked) flag

    def test_two_locked_versions_settle_on_the_first(self):
        mine = _intro(12_500, 38_500, locked=True)
        theirs = _intro(11_000, 37_000, locked=True)
        assert _shown([mine], SECOND, [(FIRST, _held(theirs))]) == [_intro(11_000, 37_000, locked=True)]

    def test_every_span_of_a_type_comes_from_the_winner(self):
        spans = (_credits(100_000, 160_000), _credits(200_000, 300_000))
        nudged = [_credits(m.start_ms + 3_000, m.end_ms + 3_000) for m in spans]
        assert _shown(nudged, others=[(FIRST, {T.CREDITS: spans})]) == list(spans)


class TestWhatTheItemShowsStays:
    """Versions that agree within 2 s don't rewrite each other's markers."""

    @pytest.mark.parametrize(
        ("d_start", "d_end", "kept"),
        [
            (2_000, 0, True),
            (-2_000, 0, True),
            (0, 2_000, True),
            (0, -2_000, True),
            (2_001, 0, False),
            (-2_001, 0, False),
            (0, 2_001, False),
            (0, -2_001, False),
        ],
    )
    def test_within_2s_of_the_winner_on_both_edges(self, d_start, d_end, kept):
        prior = _intro(MINE.start_ms + d_start, MINE.end_ms + d_end)
        shown = _shown([MINE], FIRST, [(SECOND, _held(prior))], prior=[prior])
        assert shown == [prior if kept else MINE]

    def test_only_the_distance_to_the_winner_counts(self):
        # What the item shows is 2.5 s from the caller's times and 1 s from the winner's.
        prior = _intro(12_000, 38_000)
        mine = _intro(9_500, 35_500)
        assert _shown([mine], SECOND, [(FIRST, _held(MINE))], prior=[prior]) == [prior]

    def test_a_lone_holder_shows_exactly_what_it_decided(self):
        prior = _intro(11_500, 37_000)
        assert _shown([MINE], FIRST, [(SECOND, {})], prior=[prior]) == [MINE]

    def test_several_spans_are_kept_together(self):
        spans = (_credits(100_000, 160_000), _credits(200_000, 300_000))
        nudged = [_credits(m.start_ms + 400, m.end_ms + 400) for m in spans]
        assert _shown(nudged, SECOND, [(FIRST, {T.CREDITS: spans})], prior=nudged) == nudged

    @pytest.mark.parametrize(
        "prior", [(), (_credits(11_000, 37_000),)], ids=["nothing-left", "another-type-left-there"]
    )
    def test_with_nothing_of_the_type_on_the_item_the_winner_is_shown(self, prior):
        assert _shown([MINE], SECOND, [(FIRST, _held(LATER))], prior=list(prior)) == [LATER]

    def test_a_new_lock_replaces_times_that_are_merely_close(self):
        locked_mine = _intro(11_800, 37_000, locked=True)
        locked_theirs = _intro(12_000, 37_000, locked=True)
        shown = _shown([locked_mine], FIRST, [(SECOND, _held(locked_theirs))], prior=[MINE])
        assert shown == [locked_mine]

    def test_the_locked_winners_own_times_stay_once_shown(self):
        locked_first = _intro(11_000, 37_000, locked=True)
        locked_second = _intro(12_500, 37_000, locked=True)
        shown = _shown([locked_second], SECOND, [(FIRST, _held(locked_first))], prior=[MINE])
        assert shown == [locked_first]


@pytest.mark.parametrize("locked", [True, False])
def test_the_lock_flag_is_the_calling_files_own(locked):
    mine = _intro(11_000, 37_000, locked=locked)
    theirs = _intro(14_000, 40_000, locked=not locked)
    shown = _shown([mine], FIRST, [(SECOND, _held(theirs))])
    assert [m.locked for m in shown] == [locked]
