"""Season intro matcher v3: a vectorised port of tests/helpers/season_matcher_reference.py.

For every pair of episodes: the 40 best alignment shifts (inverted index, values within ±2), runs of points whose
fingerprints differ in ≤ 6 bits with gaps ≤ 3.5 s, at least 8 s long, all non-overlapping runs kept (runs over
``MAX_INTRO_S`` are dropped per episode).
Per episode: cluster its runs within ±4 s, rank by (≥ 15 s, supporting episodes, length), and
require support from half of the other episodes (at least one). Orders that break ties are the reference's; the tests
compare the two run for run.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import NamedTuple, cast

import numpy as np

from . import POINT_S

# Which fingerprint points are alike, what a run and a cluster are, and which cluster wins. Measured together on 118
# episodes with studio chapters: 91 right, 13 wrong, 14 missed. ``TOP_SHIFTS`` and ``VALUE_SHIFTS`` also limit the cost
# of a pair.
MAX_BIT_DIFF = 6
MAX_GAP_S = 3.5
MIN_RUN_S = 8.0
# Shorter than the longest intro of any other source (``decide_model.MAX_INTRO_MS``, 300 s). At 300 s, eight of the 40
# episodes it could change gained the rest of a two-minute opening they cut at 85 s, but in three episodes of one show
# the song starts under the scene before the titles, and their intros began 8 to 9 s early, in the story.
MAX_INTRO_S = 120.0
PREFERRED_MIN_S = 15.0
CLUSTER_TOLERANCE_S = 4.0
QUORUM = 0.5
TOP_SHIFTS = 40
VALUE_SHIFTS = (-2, -1, 0, 1, 2)
GAP_PTS = int(MAX_GAP_S / POINT_S)
_MATCHES_PER_CHUNK = 1 << 18
# How finely :func:`_near_any` cuts up the 32-bit values: enough ranges that most hold none of an episode's 7,000 or so.
_RANGE_BITS = 18


class Hit(NamedTuple):
    """One run on the target episode's side, with the episode it matched and where the run starts there."""

    start_s: float
    end_s: float
    partner: str
    partner_start_s: float


class Run(NamedTuple):
    """Matching stretch between episode a and episode b (seconds from each file's start)."""

    a_start_s: float
    a_end_s: float
    b_start_s: float
    b_end_s: float


class IntroSegment(NamedTuple):
    """An episode's intro and how many other episodes support it."""

    start_s: float
    end_s: float
    support: int


class IntroCandidate(NamedTuple):
    """One cluster of an episode's hits: the segment it would publish and the hits it was made of."""

    segment: IntroSegment
    members: tuple[Hit, ...]


def popcount32(x: np.ndarray) -> np.ndarray:
    return np.bitwise_count(x)


def _near_any(a: np.ndarray, b: np.ndarray) -> np.ndarray:
    """Which positions of ``a`` can hold a value within ``VALUE_SHIFTS`` of one of ``b``: those in a range of values
    ``b`` has one in or right beside. Most of an episode's values are in no such range, and marking the ranges costs far
    less than looking each value up."""
    values, drop = b.astype(np.int64), 32 - _RANGE_BITS
    has_any = np.zeros((1 << _RANGE_BITS) + 1, dtype=bool)  # one more, for a value past the last range
    has_any[np.maximum(values + VALUE_SHIFTS[0], 0) >> drop] = True
    has_any[(values + VALUE_SHIFTS[-1]) >> drop] = True
    return np.flatnonzero(has_any[a.astype(np.int64) >> drop])


def _top_shifts(a: np.ndarray, b: np.ndarray) -> list[int]:
    """The best alignment shifts (j - i), most matching values first; ties keep the order first seen scanning ``a``.

    The reference counts shifts in a dict while looping i over ``a``, d over -2..2 and j over ``b``'s positions of
    that value, then sorts stably by count: the key below is that loop's position, so the first sighting of each
    shift is its minimum key, whatever order the pairs are visited in. Pairs are expanded a chunk of ``a``'s positions
    at a time because silence fingerprints to one constant value: two silent 15-minute openings make 53 million
    point pairs, about 5 GB if expanded at once.
    """
    if len(a) == 0 or len(b) == 0:
        return []
    order = np.argsort(b)
    near = _near_any(a, b)
    # Where the values from a[i] - 2 to a[i] + 3 start in the sorted ``b``: they are whole numbers, so each one's
    # matches end where the next one's start.
    values = np.arange(VALUE_SHIFTS[0], VALUE_SHIFTS[-1] + 2)
    starts = np.searchsorted(b[order].astype(np.int64), a[near].astype(np.int64)[:, None] + values)
    matches = np.diff(starts, axis=1).ravel()
    found = np.flatnonzero(matches)  # each an (i, d) with matches, in the reference's order
    matches, first_match = matches[found], starts[:, :-1].ravel()[found]
    scanned = near[found // len(VALUE_SHIFTS)] * len(VALUE_SHIFTS) + found % len(VALUE_SHIFTS)
    matches_up_to = np.cumsum(matches)
    width = len(b) + 1
    # Shift s = j - i lies in (-len(a), len(b)); it is counted at index s + len(a).
    counts = np.zeros(len(a) + len(b), dtype=np.int64)
    first_seen = np.full(len(a) + len(b), np.iinfo(np.int64).max, dtype=np.int64)
    lo = 0
    while lo < len(scanned):
        before = int(matches_up_to[lo - 1]) if lo else 0
        hi = max(lo + 1, int(np.searchsorted(matches_up_to, before + _MATCHES_PER_CHUNK, side="right")))
        per_scanned = matches[lo:hi]
        at = np.repeat(scanned[lo:hi], per_scanned)
        within = np.arange(len(at)) - np.repeat(np.cumsum(per_scanned) - per_scanned, per_scanned)
        j = order[np.repeat(first_match[lo:hi], per_scanned) + within]
        slot = j - at // len(VALUE_SHIFTS) + len(a)
        counts += np.bincount(slot, minlength=len(counts))
        np.minimum.at(first_seen, slot, at * width + j)
        lo = hi
    seen = np.flatnonzero(counts)
    ranked = seen[np.lexsort((first_seen[seen], -counts[seen]))]
    return [int(slot) - len(a) for slot in ranked[:TOP_SHIFTS]]


def pair_runs(a: np.ndarray, b: np.ndarray, min_run_s: float = MIN_RUN_S) -> list[Run]:
    """Every non-overlapping matching run between two fingerprints, longest first on side ``a``.

    Args:
        a: The first episode's points (its path sorts first).
        b: The second episode's points.
        min_run_s: The shortest run kept.

    Returns:
        Runs of at least ``min_run_s``; overlaps on side ``a`` resolved in favour of the longer run.
    """
    min_pts = int(min_run_s / POINT_S)
    a = np.ascontiguousarray(a, dtype="<u4")
    b = np.ascontiguousarray(b, dtype="<u4")
    found: list[Run] = []
    for s in _top_shifts(a, b):
        a0, b0 = (0, s) if s >= 0 else (-s, 0)
        n = min(len(a) - a0, len(b) - b0)
        if n <= 0:
            continue
        idx = np.flatnonzero(popcount32(a[a0 : a0 + n] ^ b[b0 : b0 + n]) <= MAX_BIT_DIFF)
        if len(idx) < 2 or (len(idx) - 1) * GAP_PTS < min_pts:  # too few points to reach over a run
            continue
        breaks = np.flatnonzero(np.diff(idx) > GAP_PTS)
        starts = np.concatenate(([idx[0]], idx[breaks + 1]))
        ends = np.concatenate((idx[breaks], [idx[-1]]))
        for x, y in zip(starts.tolist(), ends.tolist(), strict=True):
            if y - x >= min_pts:
                found.append(Run((a0 + x) * POINT_S, (a0 + y) * POINT_S, (b0 + x) * POINT_S, (b0 + y) * POINT_S))
    found.sort(key=lambda r: -(r.a_end_s - r.a_start_s))
    kept: list[Run] = []
    for run in found:
        if all(not (run.a_start_s < k.a_end_s and k.a_start_s < run.a_end_s) for k in kept):
            kept.append(run)
    return kept


def file_hits(target: str, files: Sequence[str], runs_between: Callable[[str, str], list[Run]]) -> list[Hit]:
    """One episode's intro-length runs against every other episode, in the reference's pair-loop order.

    Args:
        target: The episode (one of ``files``).
        files: The group, sorted.
        runs_between: Runs for ``(earlier, later)``; asked only in that order.

    Returns:
        Each run on the target's side with its partner and the partner's start, runs over ``MAX_INTRO_S`` left out.
    """
    k = list(files).index(target)
    hits: list[Hit] = []
    for earlier in files[:k]:
        hits.extend(
            Hit(r.b_start_s, r.b_end_s, earlier, r.a_start_s) for r in runs_between(earlier, target) if not _too_long(r)
        )
    for later in files[k + 1 :]:
        hits.extend(
            Hit(r.a_start_s, r.a_end_s, later, r.b_start_s) for r in runs_between(target, later) if not _too_long(r)
        )
    return hits


def _too_long(run: Run) -> bool:
    return run.a_end_s - run.a_start_s > MAX_INTRO_S


def meets_quorum(support: int, others: int) -> bool:
    """Whether a cluster is supported by half of the other episodes (at least one)."""
    return support >= max(1, QUORUM * others)


def floats(candidate: IntroCandidate) -> bool:
    """Whether a cluster sits at another time in most of the episodes it was found in (its partners' stretches start
    more than the cluster tolerance, 4 s, from its own): what follows a cold open whose length varies does."""
    moved = sum(abs(hit.partner_start_s - hit.start_s) > CLUSTER_TOLERANCE_S for hit in candidate.members)
    return 2 * moved > len(candidate.members)


def meets_opening_quorum(
    target: str,
    candidate: IntroCandidate,
    files: Sequence[str],
    runs_between: Callable[[str, str], list[Run]],
    order_of: Callable[[str], tuple[int, int] | None],
    memo: dict | None = None,
) -> bool:
    """Whether a cluster below the season's quorum has the quorum of its own opening, in a season whose opening changes
    once (an anime's second cour: SPY x FAMILY S01's 25 episodes hold two, each found by 10 or 11 of the 24 others).

    Only a cluster at least 15 s long counts, like the second opening. The other episodes that don't support it hold a
    second opening when some of them each have their best cluster, among those episodes only, at least 15 s long and
    found by half of them. The cluster is an opening of its own when none of its supporters has that second opening
    (their best cluster among its episodes, with the same limits: otherwise it is a stretch shared with an episode
    that has the season's opening, a recap say), and when its episodes (the target and its supporters) all come before
    or all after the second opening's, by season and episode number. It then needs half of the other episodes that
    don't have the second opening.

    Args:
        target: The episode (one of ``files``).
        candidate: One of its clusters.
        files: The group, in matching order.
        runs_between: Runs for ``(earlier, later)`` in that order (pairs of other episodes are asked too).
        order_of: A file's (season, episode) numbers, None when its name carries none.
        memo: Shared by the calls for one episode's clusters.

    Returns:
        True when the cluster has its opening's quorum.
    """
    if candidate.segment.end_s - candidate.segment.start_s < PREFERRED_MIN_S:
        return False
    memo = {} if memo is None else memo
    supporters = frozenset(hit.partner for hit in candidate.members)
    rest = frozenset(f for f in files if f != target and f not in supporters)
    second = frozenset(f for f in rest if _has_opening_among(f, rest - {f}, files, runs_between, memo))
    if not second or any(_has_opening_among(f, second, files, runs_between, memo) for f in supporters):
        return False
    ours = [order_of(f) for f in supporters | {target}]
    theirs = [order_of(f) for f in second]
    if None in ours or None in theirs:
        return False
    known_ours = cast(list[tuple[int, int]], ours)
    known_theirs = cast(list[tuple[int, int]], theirs)
    if not (max(known_ours) < min(known_theirs) or min(known_ours) > max(known_theirs)):
        return False
    return meets_quorum(candidate.segment.support, len(files) - 1 - len(second))


def _has_opening_among(
    episode: str, pool: frozenset[str], files: Sequence[str], runs_between: Callable[[str, str], list[Run]], memo: dict
) -> bool:
    """Whether an episode's best cluster against ``pool`` only is at least 15 s long and found by half of ``pool``."""
    key = (episode, pool)
    if key not in memo:
        members = [f for f in files if f == episode or f in pool]
        candidates = intro_candidates(file_hits(episode, members, runs_between))
        best = candidates[0].segment if candidates else None
        memo[key] = (
            best is not None and best.end_s - best.start_s >= PREFERRED_MIN_S and meets_quorum(best.support, len(pool))
        )
    return memo[key]


def intro_candidates(hits: Sequence[Hit]) -> list[IntroCandidate]:
    """Every cluster of one episode's hits, best first.

    One cluster per hit (the same cluster can appear once per hit it holds), ranked by that hit's (≥ 15 s, supporting
    episodes, length), ties in hit order. The season step takes them in this order.

    Args:
        hits: From :func:`file_hits`.

    Returns:
        The clusters with their median start/end, support and member hits, best first.
    """
    tol = CLUSTER_TOLERANCE_S
    ranked: list[tuple[tuple, IntroCandidate]] = []
    for hit in hits:
        s, e = hit.start_s, hit.end_s
        cluster = tuple(h for h in hits if abs(h.start_s - s) <= tol and abs(h.end_s - e) <= tol)
        support = len({h.partner for h in cluster})
        segment = IntroSegment(
            float(np.median([h.start_s for h in cluster])), float(np.median([h.end_s for h in cluster])), support
        )
        ranked.append((((e - s) >= PREFERRED_MIN_S, support, e - s), IntroCandidate(segment, cluster)))
    ranked.sort(key=lambda pair: pair[0], reverse=True)  # stable: equal keys keep hit order
    return [candidate for _, candidate in ranked]
