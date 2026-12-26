"""Where a season's opening begins and ends: the pieces files share, the titles among them, and the show's name on
screen.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from typing import NamedTuple

import numpy as np

from ..decide_model import MAX_INTRO_MS
from ..decide_sources import MIN_SEASON_OPENINGS
from . import POINT_S, matcher, season_files, title_text
from .matcher import GAP_PTS, MAX_BIT_DIFF, IntroSegment, Run, popcount32
from .season_files import season_and_episode
from .season_matching import FILE_START_S, MIN_SHORT_OPENING_S, mostly_silence, opens_like_a_logo

# Some of those are only the first part of the titles: clips of the episode play over the middle, or over the end, so
# half the season doesn't share the rest (Top Gear: 0-17 s, clips, 27-32 s; four episodes play them straight through).
# The show's other seasons tell where the titles end: a season's episodes can share a presenter's introduction after a
# logo, but another season doesn't play that. Two must agree.
RETURN_MIN_RUN_S = 3.0
RETURN_MAX_GAP_S = 20.0
# How much longer than the season's episodes another season must play them where nothing interrupts them. The sound of
# logos just under 20 s often fades out a second or two later (Gangs of London, Wrong Side of the Tracks).
MIN_LONGER_S = 5.0
# An opening that starts later than the file's first 2 s counts on its own, but can be the first part of titles too (Top
# Gear S22E01, after 3.6 s of a channel's ident): the other seasons end one that starts within this, in their own files
# too. In a whole library 10 s instead of 2 s changed four files, all of that show.
MAX_COMPLETED_START_S = 10.0
# An opening the season's own checks turned down (no dense core, no quorum, another end picture) can still be the first
# part of titles, but only clips tell: with less than this before the rest, it is the next logo.
MIN_CLIPS_S = 5.0
SAME_OPENING_SHARE = 0.6
OPENING_HEAD_S = 75.0
# Where all that finds no intro, the show's name on screen tells titles that sound alike only in part
# (:func:`opening_pieces`): how long such a part must be, how far its place may move against the first one's, how near
# two episodes' ends must be, and how late the first may start. These four have no measured range.
PIECE_MIN_RUN_S = 2.0
PIECE_MAX_SHIFT_CHANGE_S = 0.3
PIECE_END_TOLERANCE_S = 1.0
# How near the starts of the other episodes' first moments must be to be one place (:func:`season_titles`): as tight as
# two ends of a piece.
PIECE_START_TOLERANCE_S = 1.0
MAX_NAMED_START_S = 30.0
# How long before a piece's sound starts its title card may already be up.
PIECE_NAME_BEFORE_S = 1.0
# A presenter can leave so little of the titles' start that no episode shares both that and their end the same distance
# apart. Then some episodes tell the start, by a stretch this long, and others the end, this near the same time. Only 10
# of 3,655 episodes of a 5,789-episode corpus got pieces this way: any start length from 1.0 to 2.0 s gave the same
# ones, 2 s of end shift lost 2 of them, and 4 or 6 s found 2 or 4 more (the name on screen still has to tell).
PIECE_START_MIN_RUN_S = 1.25
PIECE_MAX_END_SHIFT_S = 3.0
# A presenter can talk over all but the first moments of them, card included. Then the card must be up this near where
# the season's other episodes end theirs (:func:`titles_ending_as_the_seasons`). Moments so short are played by chance
# too, so more episodes must open on them where a scene comes first.
SEASON_END_TOLERANCE_S = 3.0
MIN_OPENINGS_AFTER_A_SCENE = 3
# How much of the other episodes' openings is compared to find those moments, past the ``FILE_START_S`` they start
# within.
FIRST_MOMENTS_S = 10.0
MAX_SIBLINGS_ASKED = 12
# Titles that follow a scene in this episode can be ones too few of its season play there: they open the other files, or
# only other seasons have them (Top Gear S19E07, Amphibia S03E12). The show's name tells them from a logo or a music bed
# (:func:`titles_after_a_scene`): how long such a stretch must be, how far into the file it is looked for, and how many
# are read. The last two are cost limits.
LATER_TITLES_MIN_RUN_S = 6.0
LATER_TITLES_WITHIN_S = 600.0
MAX_LATER_TITLES_READ = 2
# A stretch of pictures only one other episode has tells the titles with the show's or the episode's name on a card
# (:func:`titles_to_their_card`): how soon after the stretch the card must come, how long it can stay up, and how long
# its name may go unread in between. Conventions, with no recorded measurement.
CARD_FOLLOWS_S = 3.0
CARD_STAYS_S = 8.0
CARD_UNREAD_S = 1.5


class OpeningPiece(NamedTuple):
    """A stretch of an opening's sound that other episodes share: where the opening starts, the stretch itself, how many
    of them end one there, and whether one episode shares both it and the opening's start."""

    start_s: float
    piece_start_s: float
    end_s: float
    support: int = 1
    start_shared_too: bool = True


def _head(points: np.ndarray) -> np.ndarray:
    return points[: round(OPENING_HEAD_S / POINT_S)]


def _runs_from_heads(own: np.ndarray, own_head: np.ndarray, other: np.ndarray, least_s: float) -> list[Run]:
    """The runs of ``own_head`` and another episode's head, to where their sound stops being alike when a head cuts them
    off (The Pacific's titles last 155 s). One longer than any intro is another copy of the episode, and left out."""
    runs, longest = [], round(MAX_INTRO_MS / 1000 / POINT_S)
    for run in matcher.pair_runs(own_head, _head(other), least_s):
        if max(run.a_end_s - len(own_head) * POINT_S, run.b_end_s - OPENING_HEAD_S) > -PIECE_END_TOLERANCE_S:
            a, b = (own[round(run.a_start_s / POINT_S) :], other[round(run.b_start_s / POINT_S) :])
            n = min(len(a), len(b), longest)
            alike = np.flatnonzero(popcount32(a[:n] ^ b[:n]) <= MAX_BIT_DIFF)
            breaks = np.flatnonzero(np.diff(alike) > GAP_PTS)
            last = int(alike[breaks[0]] if len(breaks) else alike[-1])
            if last >= longest - GAP_PTS:
                continue
            run = run._replace(a_end_s=run.a_start_s + last * POINT_S, b_end_s=run.b_start_s + last * POINT_S)
        runs.append(run)
    return runs


def _shares_opening(run: Run, opening: IntroSegment) -> bool:
    shared_s = min(run.a_end_s, opening.end_s) - max(run.a_start_s, opening.start_s)
    return shared_s >= SAME_OPENING_SHARE * (opening.end_s - opening.start_s)


def _parts_shared(own: np.ndarray, opening: IntroSegment, other: np.ndarray) -> tuple[Run | None, Run | None]:
    """The first part of an episode's titles and the rest of them, as another file shares them (both files' heads): the
    rest follows within ``RETURN_MAX_GAP_S`` in both. None for a part the other file doesn't have."""
    runs = matcher.pair_runs(own, other, RETURN_MIN_RUN_S)
    first = next((run for run in runs if _shares_opening(run, opening)), None)
    if first is None:
        return None, None
    rest = (
        run
        for run in runs
        if 0 <= run.a_start_s - first.a_end_s <= RETURN_MAX_GAP_S
        and 0 <= run.b_start_s - first.b_end_s <= RETURN_MAX_GAP_S
        and not mostly_silence(own, IntroSegment(run.a_start_s, run.a_end_s, 0))
    )
    return first, next(rest, None)


def titles_end_s(
    points: np.ndarray, opening: IntroSegment, other: np.ndarray, *, after_clips: bool = False
) -> float | None:
    """Where an episode's titles end, by a file of another season that opens on them too and plays more of them than
    ``opening``: straight on, or after a gap.

    The two are compared as they play, so a season released at another speed doesn't tell.

    Args:
        points: The episode's fingerprint, as it plays.
        opening: The first part of its titles, in its own seconds.
        other: The other file's fingerprint, as it plays.
        after_clips: Whether only a rest that follows at least ``MIN_CLIPS_S`` after the first part counts.

    Returns:
        The end in the episode's own seconds; None when the other file doesn't have most of the first part near its
        start, or nothing after it.
    """
    first, rest = _parts_shared(_head(points), opening, _head(other))
    if first is None or first.b_start_s > MAX_COMPLETED_START_S:
        return None
    if after_clips:
        return rest.a_end_s if rest is not None and rest.a_start_s - opening.end_s >= MIN_CLIPS_S else None
    if rest is not None:
        return rest.a_end_s
    return first.a_end_s if first.a_end_s - opening.end_s >= MIN_LONGER_S else None


def turned_down_opening(target: str, files: Sequence[str], points: Mapping[str, np.ndarray]) -> IntroSegment | None:
    """The opening of an episode season audio found no intro in, when at least two other episodes open on it too.

    Args:
        target: The episode (one of ``files``).
        files: The group.
        points: Fingerprint per file.

    Returns:
        The stretch at the file's start of ``MIN_SHORT_OPENING_S`` to ``MIN_FILE_START_LENGTH_S`` they share, with how
        many do; None when fewer than two do, or it is mostly silence.
    """
    own = _head(points[target])
    shared: dict[tuple[int, int] | None, Run] = {}
    for path in files:
        for run in matcher.pair_runs(own, _head(points[path]), MIN_SHORT_OPENING_S) if path != target else ():
            if opens_like_a_logo(run.a_start_s, run.a_end_s):
                shared[season_and_episode(path)] = run
    shared.pop(season_and_episode(target), None)
    if len(shared) < MIN_SEASON_OPENINGS:
        return None
    start_s, end_s = (float(np.median([run[side] for run in shared.values()])) for side in (0, 1))
    opening = IntroSegment(start_s, end_s, len(shared))
    return None if mostly_silence(points[target], opening) else opening


def opening_pieces(own: np.ndarray, others: Iterable[np.ndarray]) -> list[OpeningPiece]:
    """The pieces of an episode's opening that end where other episodes' do, the last one first.

    Too weak an answer by themselves: the show's name must be on screen during one (:func:`titles_by_name`). A
    presenter can talk over the middle of the titles, so only their first and last seconds sound alike (Top Gear's early
    seasons), or a few episodes play another cut of the titles than the rest of the season (Futurama).

    Args:
        own: The episode's fingerprint, as it plays.
        others: Those of other episodes of the show.

    Returns:
        The pieces ending at least ``MIN_SHORT_OPENING_S`` after the opening starts, within ``PIECE_END_TOLERANCE_S`` of
        where ``MIN_SEASON_OPENINGS`` of the others end one.
    """
    others = list(others)
    return _ending_alike(own, [_pieces_shared(own, other) for other in others]) or _ending_alike(
        own, _pieces_after_a_shared_start(own, others)
    )


def _ending_alike(own: np.ndarray, shared: Sequence[Sequence[OpeningPiece]]) -> list[OpeningPiece]:
    """The pieces that ``MIN_SEASON_OPENINGS`` episodes end alike, of those each other episode shares; the last
    first."""

    def support(end_s: float) -> int:
        return sum(any(abs(end_s - p.end_s) <= PIECE_END_TOLERANCE_S for p in pieces) for pieces in shared)

    found = {
        piece._replace(support=others)
        for pieces in shared
        for piece in pieces
        if piece.end_s - piece.start_s >= MIN_SHORT_OPENING_S
        and (others := support(piece.end_s)) >= MIN_SEASON_OPENINGS
        and not mostly_silence(own, IntroSegment(piece.start_s, piece.end_s, 0))
    }
    return sorted(found, key=lambda piece: (-piece.end_s, piece))


def _pieces_after_a_shared_start(own: np.ndarray, others: Sequence[np.ndarray]) -> list[list[OpeningPiece]]:
    """The later pieces of an opening whose first moments ``MIN_SEASON_OPENINGS`` episodes share, whichever episodes
    share the pieces: each other episode's, at about the same time in both files (from their heads)."""
    runs = [_runs_from_heads(own, _head(own), other, PIECE_START_MIN_RUN_S) for other in others]
    starts = [
        next((run for run in of_one if max(run.a_start_s, run.b_start_s) < FILE_START_S), None) for of_one in runs
    ]
    known = [run for run in starts if run is not None]
    if len(known) < MIN_SEASON_OPENINGS:
        return []
    start_s = min(run.a_start_s for run in known)
    start_ends_s = sorted((run.a_end_s for run in known), reverse=True)[MIN_SEASON_OPENINGS - 1]
    return [
        [
            OpeningPiece(start_s, run.a_start_s, run.a_end_s, start_shared_too=False)
            for run in of_one
            if 0 < run.a_start_s - start_ends_s <= RETURN_MAX_GAP_S
            and run.a_end_s - run.a_start_s >= PIECE_MIN_RUN_S
            and abs(run.a_start_s - run.b_start_s) <= PIECE_MAX_END_SHIFT_S
        ]
        for of_one in runs
    ]


def _pieces_shared(own: np.ndarray, other: np.ndarray) -> list[OpeningPiece]:
    """The stretches of one opening two episodes share (from their heads): the first, and those that follow it the same
    distance on in both, each within ``RETURN_MAX_GAP_S`` of the one before."""
    runs = sorted(_runs_from_heads(own, _head(own), other, PIECE_MIN_RUN_S), key=lambda run: run.a_start_s)
    first = next((run for run in runs if max(run.a_start_s, run.b_start_s) < MAX_NAMED_START_S), None)
    if first is None:
        return []
    pieces = [OpeningPiece(first.a_start_s, first.a_start_s, first.a_end_s)]
    for run in runs:
        moved = abs((run.a_start_s - run.b_start_s) - (first.a_start_s - first.b_start_s))
        if 0 < run.a_start_s - pieces[-1].end_s <= RETURN_MAX_GAP_S and moved <= PIECE_MAX_SHIFT_CHANGE_S:
            pieces.append(OpeningPiece(first.a_start_s, run.a_start_s, run.a_end_s))
    return pieces


class SeasonTitles(NamedTuple):
    """Where an episode plays the first moments of its season's titles, and where the others that open on them end
    theirs, on this episode's clock."""

    start_s: float
    ends_s: list[list[float]]


def season_titles(
    own: np.ndarray, siblings: Sequence[np.ndarray], others: Sequence[np.ndarray] = ()
) -> SeasonTitles | None:
    """Where the titles of an episode start and could end, by the season's other episodes that open on them.

    Args:
        own: The episode's fingerprint, as it plays.
        siblings: Those of the season's other episodes.
        others: Those of other seasons' episodes, the nearest first. They can end theirs as the siblings do too, but
            each sibling is compared with ``MAX_GROUP_EPISODES`` at most.

    Returns:
        The place most of them agree on, with the ends of each that has some (:func:`opening_pieces`); None when fewer
        than ``MIN_SEASON_OPENINGS`` do (``MIN_OPENINGS_AFTER_A_SCENE`` where it isn't the file's start) or have one.
    """
    own, heads = own[: round(LATER_TITLES_WITHIN_S / POINT_S)], [_head(sibling) for sibling in siblings]
    moments = round((FILE_START_S + FIRST_MOMENTS_S) / POINT_S)
    starts = [
        (run.a_start_s - run.b_start_s, n)
        for n, head in enumerate(heads)
        for run in matcher.pair_runs(own, head[:moments], PIECE_START_MIN_RUN_S)
        if run.b_start_s < FILE_START_S
    ]
    agree = [{n for other_s, n in starts if abs(other_s - at_s) <= PIECE_START_TOLERANCE_S} for at_s, _n in starts]
    places = [
        (len(alike), -max(0.0, at_s), alike)
        for (at_s, _n), alike in zip(starts, agree, strict=True)
        if len(alike) >= (MIN_SEASON_OPENINGS if at_s < FILE_START_S else MIN_OPENINGS_AFTER_A_SCENE)
    ]
    if not places:
        return None
    _count, minus_start_s, alike = max(places, key=lambda place: place[:2])
    pieces = [
        opening_pieces(siblings[n], [*siblings[:n], *siblings[n + 1 :], *others][: season_files.MAX_GROUP_EPISODES])
        for n in sorted(alike)[:MAX_SIBLINGS_ASKED]
    ]
    ends_s = [[piece.end_s - minus_start_s for piece in found if piece.start_s < FILE_START_S] for found in pieces]
    ends_s = [of_one for of_one in ends_s if of_one]
    return SeasonTitles(-minus_start_s, ends_s) if len(ends_s) >= MIN_SEASON_OPENINGS else None


def titles_ending_as_the_seasons(titles: SeasonTitles, shown: title_text.NameShown) -> IntroSegment | None:
    """The titles of an episode that shares little more than their first moments with its season: up to the last moment
    the show's name is on screen near where ``MIN_SEASON_OPENINGS`` of the others end theirs.

    Args:
        titles: :func:`season_titles`'.
        shown: When the name is on screen.

    Returns:
        The titles; None when the name isn't on screen there.
    """
    for at_s in sorted((*shown.alone, *shown.beside_others), reverse=True):
        support = sum(any(abs(end_s - at_s) <= SEASON_END_TOLERANCE_S for end_s in ends) for ends in titles.ends_s)
        if support >= MIN_SEASON_OPENINGS:
            return IntroSegment(titles.start_s, at_s + 1 / title_text.FPS, support)
    return None


def titles_after_a_scene(own: np.ndarray, others: Iterable[np.ndarray]) -> list[OpeningPiece]:
    """The stretches later in an episode that other episodes play near their start, those most of them play first.

    Too weak an answer by themselves, as :func:`opening_pieces`: a logo or a music bed is played like that too.

    Args:
        own: The episode's fingerprint, as it plays.
        others: Those of other episodes of the show.

    Returns:
        Up to ``MAX_LATER_TITLES_READ`` stretches that at least ``MIN_SEASON_OPENINGS`` of the others end alike, from
        where that many of them start it.
    """
    first = own[: round(LATER_TITLES_WITHIN_S / POINT_S)]
    played = [
        [r for r in _runs_from_heads(own, first, other, LATER_TITLES_MIN_RUN_S) if r.a_start_s >= FILE_START_S]
        for other in others
    ]
    found: list[OpeningPiece] = []
    for end_s in {run.a_end_s for runs in played for run in runs}:
        starts = sorted(
            min(alike)
            for runs in played
            if (alike := [run.a_start_s for run in runs if abs(run.a_end_s - end_s) <= PIECE_END_TOLERANCE_S])
        )
        if len(starts) >= MIN_SEASON_OPENINGS:
            start_s = starts[MIN_SEASON_OPENINGS - 1]
            if end_s > start_s and not mostly_silence(own, IntroSegment(start_s, end_s, 0)):
                found.append(OpeningPiece(start_s, start_s, end_s, len(starts), start_shared_too=False))
    best: list[OpeningPiece] = []
    for piece in sorted(found, key=lambda piece: (-piece.support, piece)):
        if all(piece.start_s >= other.end_s or piece.end_s <= other.start_s for other in best):
            best.append(piece)
    return best[:MAX_LATER_TITLES_READ]


def titles_by_name(pieces: Sequence[OpeningPiece], shown: title_text.NameShown) -> IntroSegment | None:
    """The titles, by the last of an opening's pieces with the show's name on screen. Other words may stand beside it
    (a channel's logo) after a stretch the episodes don't share, which no promo or recap card has within it; but not
    where no episode shares both ends (a "previously on" card after a rating card).

    Args:
        pieces: :func:`opening_pieces`', or one of :func:`titles_after_a_scene`'s.
        shown: When the name is on screen (:func:`title_text.look_for_name`).

    Returns:
        From the opening's start to that piece's end; None when the name is on screen during none.
    """
    for piece in pieces:
        first_s, last_s = piece.piece_start_s - PIECE_NAME_BEFORE_S, piece.end_s + title_text.PAST_END_S
        after_a_gap = piece.start_shared_too and piece.piece_start_s > piece.start_s
        if any(first_s <= at_s <= last_s for at_s in (*shown.alone, *(shown.beside_others if after_a_gap else ()))):
            return IntroSegment(piece.start_s, piece.end_s, piece.support)
    return None


def titles_to_their_card(stretch: IntroSegment, shown: title_text.NameShown) -> IntroSegment | None:
    """The titles by a stretch of pictures one other episode has too: with the show's name, or the episode's, on a card
    during it or just after, up to that card's end (Mayday: only the card differs).

    Args:
        stretch: The stretch.
        shown: When the names are on screen.

    Returns:
        The titles; None when no card follows. Where the stretch opens the file, the show's name beside other words is a
        channel's promo.
    """
    near = shown.between(stretch.start_s - PIECE_NAME_BEFORE_S, stretch.end_s + CARD_STAYS_S)
    beside = () if stretch.start_s < FILE_START_S else near.beside_others
    last_s: float | None = None
    for at_s in sorted((*near.alone, *beside, *near.episode)):
        if at_s <= stretch.end_s + CARD_FOLLOWS_S or (last_s is not None and at_s <= last_s + CARD_UNREAD_S):
            last_s = at_s
    return None if last_s is None else stretch._replace(end_s=max(stretch.end_s, last_s + 1 / title_text.FPS))
