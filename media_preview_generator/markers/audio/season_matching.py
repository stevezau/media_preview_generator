"""The matcher's clusters of a season walked for the intro, with the guards against silence, logos and too little
shared sound.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Mapping, Sequence

import numpy as np

from ..decide_model import MIN_ONLINE_INTRO_AT_START_MS, ONLINE_LOGO_BEFORE_MS
from ..decide_sources import MIN_SHORT_OPENING_MS
from . import POINT_S, end_picture, matcher
from .matcher import (
    GAP_PTS,
    MAX_BIT_DIFF,
    MAX_GAP_S,
    MAX_INTRO_S,
    MIN_RUN_S,
    TOP_SHIFTS,
    VALUE_SHIFTS,
    IntroCandidate,
    IntroSegment,
    Run,
    file_hits,
    floats,
    intro_candidates,
    meets_opening_quorum,
    meets_quorum,
    popcount32,
)
from .season_files import season_and_episode

# Guards on the repeated stretches season audio takes for the intro: a network ident at the
# very start of the file, or a music bed under the cold open, repeats in every episode as well as the theme does
# ("Accused: Guilty or Innocent": 13 of 15 intros were the A&E logo, the logo plus the cold-open music, or the music).
# A stretch starting in the first 2 s must be at least 20 s long to be taken first: studio and network idents, rating
# cards and content warnings open every episode, most under 20 s even back to back (Toei, FX's rating card and logo,
# A&E's warnings, BBC Earth), and 11 of the 12 shorter ones season audio took on the labelled intro set were one. One
# starting in the first 30 s must end on the same picture in the episodes it repeats in (end_picture); and every one
# needs a dense core: in the median partner, 8 s where the two recordings match with gaps of at most 4 points (an ident
# followed by a music bed, merged by the matcher's 3.5 s gap bridge, has none). The decision rules take an online
# listing for a logo by the same limits (``decide_model.is_short_opening``).
FILE_START_S = ONLINE_LOGO_BEFORE_MS / 1000
MIN_FILE_START_LENGTH_S = MIN_ONLINE_INTRO_AT_START_MS / 1000
# Some shows do open the file on a title sequence that short (Futurama 16 s, Bob's Burgers 19 s, Peppa Pig 14 s), and
# nothing in one episode's audio tells it from a logo. One of at least 10 s is answered when the walk finds nothing
# else; the decision rules never publish it on this answer alone (``decide_sources.without_audio_openings``).
MIN_SHORT_OPENING_S = MIN_SHORT_OPENING_MS / 1000
MIN_DENSE_CORE_S = 8.0
DENSE_CORE_GAP_PTS = 4
# A theme sung or played under dialogue has no dense core either, so two kinds of stretch are let off it:
# one starting at 2-30 s that is at least 30 s long (an ident or a music bed that long wasn't seen; its end
# picture is still checked), and one starting after 30 s, past the cold open, that is at least 10 s long and found by
# at least 2 other episodes. The limits were set after seeing what they leave out: an 8.8 s music bed after 30 s
# (Accused S04E06) and a recap only one other episode shares (The Fall, season 3). On 5,789 episodes moving a limit
# trades as many wrong intros as right ones, checked against the other sources: 30 s anywhere from 20 to 40 changes at
# most one answer; 9 and 8 s in place of 10 gain 16 and 70 (of those checkable, 5 right and 6 wrong at 8 s), 12 s loses
# 26; 1 supporting episode gains 30 (2 right, 5 wrong) and 3 lose 21 (2 right).
CORE_FREE_EARLY_MIN_S = 30.0
CORE_FREE_LATER_MIN_S = 10.0
CORE_FREE_LATER_MIN_SUPPORT = 2
# An opening split by a stretch that differs between episodes (a couch gag, an edit) is two clusters the matcher's gap
# bridge can't join. Pieces that follow each other here and in the partners are judged as one block. With these limits,
# 230 episodes labelled from frames went from 65 right, 86 wrong, 79 missed to 87, 70, 73.
# The most a varying middle separates two pieces in this episode.
BLOCK_MAX_GAP_S = 8.0
# Pieces may overlap by this much at the join.
BLOCK_MAX_OVERLAP_S = 1.0
# How far a partner's alignment may move from one piece to the next: the varying middle runs longer or shorter there.
BLOCK_MAX_SHIFT_CHANGE_S = 8.0
# chromaprint gives silence (and noise too quiet to hear) one constant value, so a shared quiet stretch matches like an
# intro would (the v3 matcher keeps that behaviour).
SILENCE_POINT = 0x256DF977
# An intro whose points are more than half silence (points the matcher would take for the silence value) is dropped.
# The 91 useful intros of the 118-episode eval (truth: each episode's intro chapter) hold at most 17.5 %.
MAX_INTRO_SILENCE = 0.5
# A pair whose shift search expands more point pairs than this (about 60 ms) is matched on a worker rather than a
# checking thread. Two silent 900 s openings are 53 million (about 1.2 s); the most any same-season pair of the
# 118-episode eval has is 3,893.
MAX_INLINE_PAIR_MATCHES = 2_000_000
# The matcher indexes values within ±2 of each other (matcher.VALUE_SHIFTS).
_VALUE_SPREAD = max(VALUE_SHIFTS)
# holds_no_intro's bounds: a run of ``_TOO_LONG_RUN_PTS`` points lasts longer than any intro, and a run that starts and
# ends within a gap's reach of an overlap's edges is at least the overlap minus 55 points long, so an overlap of
# ``_TOO_LONG_OVERLAP_PTS`` points only holds longer ones.
_TOO_LONG_RUN_PTS = math.floor(MAX_INTRO_S / POINT_S) + 1
_TOO_LONG_OVERLAP_PTS = _TOO_LONG_RUN_PTS + 2 * (GAP_PTS - 1) + 1


def silence_share(points: np.ndarray) -> float:
    """The share of fingerprint points the matcher would take for chromaprint's silence value (1.0 for no points).

    A point counts when its value is within ±2 of the silence value or differs from it in at most 6 bits: the matcher's
    own tests for two points being alike.
    """
    if len(points) == 0:
        return 1.0
    values = np.ascontiguousarray(points, dtype="<u4")
    near = np.abs(values.astype(np.int64) - SILENCE_POINT) <= _VALUE_SPREAD
    differing_bits = popcount32(values ^ np.uint32(SILENCE_POINT))
    return float(np.count_nonzero(near | (differing_bits <= MAX_BIT_DIFF))) / len(values)


def pair_value_matches(a: np.ndarray, b: np.ndarray) -> int:
    """How many point pairs the matcher's shift search expands: values of ``a`` and ``b`` within ±2 of each other.

    Args:
        a: The first episode's points.
        b: The second episode's points.

    Returns:
        The count, from sorted searches only (cheap however large it is).
    """
    if len(a) == 0 or len(b) == 0:
        return 0
    sorted_b = np.sort(b).astype(np.int64)
    a64 = a.astype(np.int64)
    upper = np.searchsorted(sorted_b, a64 + _VALUE_SPREAD, side="right")
    lower = np.searchsorted(sorted_b, a64 - _VALUE_SPREAD, side="left")
    return int((upper - lower).sum())


def _longest_stretch(outside: np.ndarray, width: int) -> int:
    """The most ``True`` values any ``width`` consecutive entries hold."""
    if len(outside) <= width:
        return int(np.count_nonzero(outside))
    totals = np.concatenate(([0], np.cumsum(outside, dtype=np.int64)))
    return int((totals[width:] - totals[:-width]).max())


def holds_no_intro(a: np.ndarray, b: np.ndarray) -> bool:
    """Whether the v3 matcher provably finds no run of ``MAX_INTRO_S`` or less between two openings (a pair it can
    skip).

    True for two openings of one constant value with at most short interruptions (a silent or muted file): matching
    them costs up to 1.2 s and can only find runs longer than any intro, which ``file_hits`` drops.

    Proof. Let v be the most common value of ``a``, K the points of ``a`` and ``b`` that aren't v, w the most non-v
    points any 28 consecutive points of ``a`` hold plus the same for ``b``, and m the shorter length. With w <= 27,
    every 28 aligned positions hold one where both are v (an exact match), so at any shift the matches have no gap of
    28 points, where the matcher breaks a run, and form one run from within the first 28 to within the last 28 aligned
    positions: at least the overlap minus 55 points. Write T for ``_TOO_LONG_OVERLAP_PTS``. The 40 shifts closest to
    full overlap each overlap by at least m - 39 points and so count at least m - 39 - K value matches, while a shift
    overlapping by T - 1 points or fewer counts at most T - 1. With K <= m - 39 - T the matcher's 40 best shifts all
    overlap by at least T points, so every run it finds is at least ``_TOO_LONG_RUN_PTS`` points long.

    Args:
        a: The first episode's points.
        b: The second episode's points.

    Returns:
        True only when the proof's conditions hold.
    """
    shorter = min(len(a), len(b))
    if shorter == 0:
        return False
    values, counts = np.unique(a, return_counts=True)
    common = values[np.argmax(counts)]
    outside_a, outside_b = a != common, b != common
    outside = int(np.count_nonzero(outside_a)) + int(np.count_nonzero(outside_b))
    if outside > shorter - (TOP_SHIFTS - 1) - _TOO_LONG_OVERLAP_PTS:
        return False
    return _longest_stretch(outside_a, GAP_PTS) + _longest_stretch(outside_b, GAP_PTS) < GAP_PTS


def slow_to_match(a: np.ndarray, b: np.ndarray) -> bool:
    """Whether matching a pair costs too much for a checking thread (and :func:`holds_no_intro` can't skip it)."""
    return pair_value_matches(a, b) > MAX_INLINE_PAIR_MATCHES and not holds_no_intro(a, b)


def season_pair_runs(a: np.ndarray, b: np.ndarray) -> list[Run]:
    """The matcher's runs between two episodes, or none for a pair that provably holds no intro-length run."""
    return [] if holds_no_intro(a, b) else matcher.pair_runs(a, b)


def mostly_silence(points: np.ndarray, segment: IntroSegment) -> bool:
    first = max(0, round(segment.start_s / POINT_S))
    last = min(len(points) - 1, round(segment.end_s / POINT_S))
    if last < first:
        return False
    return silence_share(points[first : last + 1]) > MAX_INTRO_SILENCE


def dense_core_s(target: str, candidate: IntroCandidate, points: Mapping[str, np.ndarray]) -> float:
    """How long a candidate's dense core is: per partner, the longest stretch of the candidate (its median start and
    end) where the two recordings, aligned as the partner's hit aligns them, differ in at most 6 bits with gaps of at
    most 4 points; the median over the partners (a partner hit more than once counts its longest).

    Args:
        target: The episode.
        candidate: One of its clusters.
        points: Fingerprint per file (``target``'s and its partners').

    Returns:
        Seconds; 0.0 when no partner overlaps the candidate.
    """
    a = np.ascontiguousarray(points[target], dtype="<u4")
    first, last = round(candidate.segment.start_s / POINT_S), round(candidate.segment.end_s / POINT_S)
    longest: dict[str, float] = {}
    for hit in candidate.members:
        b = np.ascontiguousarray(points[hit.partner], dtype="<u4")
        shift = round((hit.partner_start_s - hit.start_s) / POINT_S)
        lo, hi = max(first, -shift, 0), min(last, len(a), len(b) - shift)
        if hi <= lo:
            continue
        differing = popcount32(a[lo:hi] ^ b[lo + shift : hi + shift])
        alike = np.flatnonzero(differing <= MAX_BIT_DIFF)
        stretch = 0
        if len(alike):
            breaks = np.flatnonzero(np.diff(alike) > DENSE_CORE_GAP_PTS)
            starts = np.concatenate(([alike[0]], alike[breaks + 1]))
            ends = np.concatenate((alike[breaks], [alike[-1]]))
            stretch = int((ends - starts).max())
        longest[hit.partner] = max(longest.get(hit.partner, 0.0), stretch * POINT_S)
    return float(np.median(list(longest.values()))) if longest else 0.0


def needs_dense_core(segment: IntroSegment) -> bool:
    """Whether a stretch must have a dense core to be taken (``CORE_FREE_EARLY_MIN_S`` above).

    Args:
        segment: A cluster's segment, with its support.

    Returns:
        False for a stretch starting at 2-30 s that is at least 30 s long, and for one starting after 30 s that is at
        least 10 s long and found by at least 2 other episodes; True otherwise.
    """
    length_s = segment.end_s - segment.start_s
    if end_picture.is_early(segment.start_s):
        return segment.start_s < FILE_START_S or length_s < CORE_FREE_EARLY_MIN_S
    return length_s < CORE_FREE_LATER_MIN_S or segment.support < CORE_FREE_LATER_MIN_SUPPORT


def cut_by_window(segment: IntroSegment, points: np.ndarray) -> bool:
    """Whether a stretch reaches the end of the episode's fingerprint (within the matcher's 3.5 s gap bridge): its end
    there is the fingerprint window's, not the audio's, so the stretch may go on past it (Alias S02E09's title sequence
    runs from 881 s to 906 s, and the 900 s window ended it at 897.5 s).

    Args:
        segment: A cluster's segment, in the episode's matched seconds.
        points: The episode's fingerprint as matched.

    Returns:
        True when the stretch could go on past the window.
    """
    return segment.end_s >= (len(points) - 1) * POINT_S - MAX_GAP_S


def _chained_partners(earlier: IntroCandidate, later: IntroCandidate) -> set[str]:
    """The partners that match ``later`` right after ``earlier``, their alignment moved by at most
    ``BLOCK_MAX_SHIFT_CHANGE_S`` from one to the other."""
    return {
        h.partner
        for h in later.members
        for g in earlier.members
        if h.partner == g.partner
        and abs((h.partner_start_s - h.start_s) - (g.partner_start_s - g.start_s)) <= BLOCK_MAX_SHIFT_CHANGE_S
    }


def _assemble(
    anchor: IntroCandidate,
    candidates: Sequence[IntroCandidate],
    has_quorum: Callable[[IntroCandidate], bool],
) -> list[IntroCandidate]:
    """The pieces of the opening ``anchor`` is part of, in time order.

    The candidates are scanned in ranking order and the first that joins the block's start or end is added, then the
    scan starts again, until none joins. A candidate joins when it is a run long enough, lies within
    ``BLOCK_MAX_GAP_S`` of the block (or overlaps it by at most ``BLOCK_MAX_OVERLAP_S``), follows in at least half of
    its own partners (:func:`_chained_partners`), keeps the block within ``MAX_INTRO_S`` and has the quorum (asked
    last: it can be expensive).
    """
    pieces = [anchor]
    grew = True
    while grew:
        grew = False
        start_s, end_s = pieces[0].segment.start_s, pieces[-1].segment.end_s
        for d in candidates:
            segment = d.segment
            if d in pieces or segment.end_s - segment.start_s < MIN_RUN_S:
                continue
            if -BLOCK_MAX_OVERLAP_S <= segment.start_s - end_s <= BLOCK_MAX_GAP_S:
                chained, after = _chained_partners(pieces[-1], d), True
            elif -BLOCK_MAX_OVERLAP_S <= start_s - segment.end_s <= BLOCK_MAX_GAP_S:
                chained, after = _chained_partners(d, pieces[0]), False
            else:
                continue
            if not chained or 2 * len(chained) < len({h.partner for h in d.members}):
                continue
            if max(end_s, segment.end_s) - min(start_s, segment.start_s) > MAX_INTRO_S or not has_quorum(d):
                continue
            pieces = [*pieces, d] if after else [d, *pieces]
            grew = True
            break
    return pieces


def _block_segment(pieces: Sequence[IntroCandidate]) -> IntroSegment:
    """The block's segment: the first piece's start to the last piece's end, with the weakest piece's support."""
    return IntroSegment(pieces[0].segment.start_s, pieces[-1].segment.end_s, min(p.segment.support for p in pieces))


def opens_like_a_logo(start_s: float, end_s: float, titles_from_s: float = MIN_FILE_START_LENGTH_S) -> bool:
    """Whether a stretch opens the file and is too short for titles there (``titles_from_s``), so that it can be a logo
    or a promo."""
    return start_s < FILE_START_S and end_s - start_s < titles_from_s


def told_like_a_logo(told: tuple[int, int]) -> bool:
    """:func:`opens_like_a_logo` for titles in whole ms, compared as they are: 20 s exactly can come out just under in
    seconds."""
    return told[0] < ONLINE_LOGO_BEFORE_MS and told[1] - told[0] < MIN_ONLINE_INTRO_AT_START_MS


def _passes_stretch_guards(
    target: str,
    pieces: Sequence[IntroCandidate],
    points: Mapping[str, np.ndarray],
    min_file_start_s: float,
    end_s: float | None = None,
) -> bool:
    """Whether a block of pieces passes the guards that don't decode: not shorter than ``min_file_start_s`` at the
    file's start (``FILE_START_S`` above), not cut by the fingerprint window (:func:`cut_by_window`) and with a dense
    core where one is needed, judged over every piece's partners. ``end_s`` judges the block as if it ended there."""
    segment = _block_segment(pieces)
    if end_s is not None:
        segment = segment._replace(end_s=end_s)
    if opens_like_a_logo(segment.start_s, segment.end_s, min_file_start_s):
        return False
    if cut_by_window(segment, points[target]):
        return False
    if needs_dense_core(segment):
        whole = IntroCandidate(segment, tuple(h for p in pieces for h in p.members))
        return dense_core_s(target, whole, points) >= MIN_DENSE_CORE_S
    return True


def _passes_end_picture(pieces: Sequence[IntroCandidate], end_picture_passes: Callable[[IntroCandidate], bool]) -> bool:
    """Whether a block's end picture is the same in its partners (asked only of an early block, with the last piece's
    partners, at the block's end); it decodes, so it is asked last."""
    segment = _block_segment(pieces)
    return not end_picture.is_early(segment.start_s) or end_picture_passes(IntroCandidate(segment, pieces[-1].members))


def _cut_at_card(
    target: str,
    pieces: Sequence[IntroCandidate],
    points: Mapping[str, np.ndarray],
    min_file_start_s: float,
    end_picture_passes: Callable[[IntroCandidate], bool],
    card_end_s: Callable[[IntroCandidate], float | None],
) -> IntroSegment | None:
    """An early block whose end picture differs, up to the last card its partners share: music that runs on past the
    title card into the show ends over whatever each episode shows there. None without such a card, or when what is
    left fails the guards."""
    segment = _block_segment(pieces)
    if _passes_end_picture(pieces, end_picture_passes):
        return None
    end_s = card_end_s(IntroCandidate(segment, pieces[-1].members))
    if end_s is None or not _passes_stretch_guards(target, pieces, points, min_file_start_s, end_s):
        return None
    return segment._replace(end_s=end_s)


def guarded_pick(
    target: str,
    files: Sequence[str],
    points: Mapping[str, np.ndarray],
    runs_between: Callable[[str, str], list[Run]],
    *,
    end_picture_passes: Callable[[IntroCandidate], bool],
    card_end_s: Callable[[IntroCandidate], float | None] | None = None,
) -> IntroSegment | None:
    """The best ranked of the v3 matcher's clusters for one episode, with the pieces of its opening, that passes the
    guards (before the silence guard).

    The clusters are walked in the matcher's ranking order (:func:`matcher.intro_candidates`): the walk ends, with no
    intro, at the first cluster without the quorum, of the season or of its own opening
    (:func:`matcher.meets_opening_quorum`). Each cluster is first joined with the clusters that follow it here and in
    the partners (:func:`_assemble`: the pieces of an opening split by a stretch that differs between episodes, such as
    the couch gag of The Simpsons, or Blade Runner 2099 S01E02's), and the block is judged as one by the guards (too
    short at the file's start, no dense core where one is needed, an early one whose end picture differs, or one cut by
    the fingerprint window); one that fails is passed over. The anchor rule: a block that fails only the end picture,
    but whose anchor cluster passes every guard alone, is taken whole (Star Trek: TNG S01E01's first piece starts at
    0.7 s on a picture that differs, and the second piece passes alone).

    A pick starting in the first 2 s gives way to the best later cluster that floats (:func:`matcher.floats`), has the
    quorum and, assembled, passes the guards (with no anchor rule): a stretch at the very start of every file, found as
    widely as the title sequence that follows the cold open, is a bumper put before each episode (Star Trek: Strange
    New Worlds S04's "Star Trek 60", 0-28 s, found by 9 of 9 others against the title sequence's 7). The later block is
    assembled from the clusters after the pick only, so it never joins back into the pick.

    Where the walk finds nothing, it is done again letting through a stretch of ``MIN_SHORT_OPENING_S`` or more at the
    file's start, so a short one never hides an intro later in the episode.

    With ``card_end_s`` the blocks are cut at their last shared card instead (:func:`_cut_at_card`): for an episode
    whose blocks all fail the end picture.

    Args:
        target: The episode (one of ``files``).
        files: The group, in matching order.
        points: Fingerprint per file (``target``'s and every other file's of ``files``).
        runs_between: Runs for ``(earlier, later)`` (:func:`season_pair_runs`, cached).
        end_picture_passes: The end-picture check of a block starting in the first 30 s (:class:`EndPictures`).
        card_end_s: Where the last card such a block shares with its partners ends (:meth:`EndPictures.card_end_s`);
            None cuts none.

    Returns:
        The block's segment with its support, or None.
    """
    for min_file_start_s in (MIN_FILE_START_LENGTH_S, MIN_SHORT_OPENING_S):
        segment = _walk(target, files, points, runs_between, end_picture_passes, min_file_start_s, card_end_s)
        if segment is not None:
            return segment
    return None


def _walk(
    target: str,
    files: Sequence[str],
    points: Mapping[str, np.ndarray],
    runs_between: Callable[[str, str], list[Run]],
    end_picture_passes: Callable[[IntroCandidate], bool],
    min_file_start_s: float,
    card_end_s: Callable[[IntroCandidate], float | None] | None,
) -> IntroSegment | None:
    """:func:`guarded_pick`'s walk over the clusters, with one shortest length at the file's start. With
    ``card_end_s``, the first block that can be cut is taken."""
    others = len(files) - 1
    candidates = list(dict.fromkeys(intro_candidates(file_hits(target, files, runs_between))))
    memo: dict = {}

    def has_quorum(candidate: IntroCandidate) -> bool:
        return meets_quorum(candidate.segment.support, others) or meets_opening_quorum(
            target, candidate, files, runs_between, season_and_episode, memo
        )

    def passes(pieces: Sequence[IntroCandidate]) -> bool:
        return _passes_stretch_guards(target, pieces, points, min_file_start_s) and _passes_end_picture(
            pieces, end_picture_passes
        )

    for candidate in candidates:
        if not has_quorum(candidate):
            return None
        pieces = _assemble(candidate, candidates, has_quorum)
        if card_end_s is not None:
            cut = _cut_at_card(target, pieces, points, min_file_start_s, end_picture_passes, card_end_s)
            if cut is not None:
                return cut
        elif _passes_stretch_guards(target, pieces, points, min_file_start_s) and (
            _passes_end_picture(pieces, end_picture_passes) or (len(pieces) > 1 and passes([candidate]))
        ):
            break
    else:
        return None
    segment = _block_segment(pieces)
    if segment.start_s < FILE_START_S:
        after = [c for c in candidates if c.segment.start_s >= segment.end_s]
        for later in after:
            if floats(later) and has_quorum(later):
                later_pieces = _assemble(later, after, has_quorum)
                if passes(later_pieces):
                    return _block_segment(later_pieces)
    return segment


def season_intro(
    target: str,
    files: Sequence[str],
    points: Mapping[str, np.ndarray],
    runs_between: Callable[[str, str], list[Run]],
    *,
    end_picture_passes: Callable[[IntroCandidate], bool],
    card_end_s: Callable[[IntroCandidate], float | None] | None = None,
) -> IntroSegment | None:
    """One episode's intro from its group: :func:`guarded_pick`, unless it is mostly silence. Where that gives none, an
    early block that failed only its end picture is taken up to the last card it shares.

    Args:
        target: The episode (one of ``files``).
        files: The group, in matching order.
        points: Fingerprint per file (``target``'s and every other file's of ``files``).
        runs_between: Runs for ``(earlier, later)`` (:func:`season_pair_runs`, cached).
        end_picture_passes: The end-picture check of a cluster starting in the first 30 s (:class:`EndPictures`).
        card_end_s: As :func:`guarded_pick`; None never cuts a block.

    Returns:
        The intro with its support, or None.
    """
    for cut_at in (None, card_end_s) if card_end_s is not None else (None,):
        segment = guarded_pick(
            target, files, points, runs_between, end_picture_passes=end_picture_passes, card_end_s=cut_at
        )
        if segment is not None and not mostly_silence(points[target], segment):
            return segment
    return None
