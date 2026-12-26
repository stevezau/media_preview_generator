"""The speed a season group is matched at, and times read back in each file's own seconds."""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import cast

import numpy as np

from ..speed import FILM_FPS, PAL_FPS, match_speed, retime_factor
from ..store_audio import PAIR_VERSION_STEP
from .matcher import Hit, IntroCandidate, IntroSegment, Run
from .season_matching import mostly_silence

# What a pair's cached runs are versioned by (with the speeds, below). Apart from the season step's own version, so a
# change to how runs are picked keeps the cached pairs: raise it only with a change to what a pair's runs are
# (:func:`season_pair_runs`).
PAIR_RUNS_VERSION = 9
# A pair's runs are cached under a version naming the speed each side was matched at (its own, or retimed to film or
# to 25 fps), so runs matched from one pair of fingerprints never stand in for another pair's. A file's cached pairs
# also go when its stored frame rate changes (``MarkerStore.set_frame_rate``).
RETIMED_TO = {FILM_FPS: 1, PAL_FPS: 2}


@dataclass(frozen=True)
class SeasonClock:
    """The speed a season group is matched at, and the retime factor of each file that plays at another speed.

    A 25 fps release of a film-rate show plays 4.3 % fast, pitch raised with it, and its opening fingerprints like
    nothing a film-rate release of the same show plays (Bones season 5: 0 of 85 such pairs matched, against 85 of 85
    with the 25 fps audio slowed to film speed). A group whose files play at two speeds is matched at the speed most of
    them play at (``speed.match_speed``); each file at the other frame rate whose audio says it plays at the other speed
    (:func:`clock_by_audio`) is matched on its audio retimed to it, and what it matches is read back at its own speed
    (``factors``: its own seconds per second of the group's).

    Attributes:
        speed: The group's speed, None when nothing is retimed.
        factors: Per retimed file, its :func:`speed.retime_factor`.
    """

    speed: float | None = None
    factors: Mapping[str, float] = field(default_factory=dict)

    def pair_version(self, first: str, second: str) -> int:
        """The version a pair's runs are cached under: :data:`PAIR_RUNS_VERSION` for two files at their own speed,
        and another for each combination of the two sides' speeds (own, retimed to film, retimed to 25 fps)."""
        return speeds_pair_version(self.side(first), self.side(second))

    def side(self, path: str) -> int:
        """The speed a file is matched at as the pair version names it: 0 as it plays, else the speed retimed to."""
        return RETIMED_TO[cast(float, self.speed)] if path in self.factors else 0


def speeds_pair_version(first_side: int, second_side: int) -> int:
    return PAIR_RUNS_VERSION + PAIR_VERSION_STEP * (3 * first_side + second_side)


def season_clock(speeds: Mapping[str, float | None]) -> SeasonClock:
    """The clock a season group is matched with.

    Args:
        speeds: Each file's :func:`speed.playback_speed` (None: unknown, matched as it plays).

    Returns:
        The group's speed and the files to retime; no speed and nothing to retime for a group at one speed.
    """
    group_speed = match_speed(speeds.values())
    factors = {path: factor for path, own in speeds.items() if (factor := retime_factor(own, group_speed)) is not None}
    return SeasonClock(group_speed, factors)


def clock_by_audio(
    clock: SeasonClock, references: Sequence[str], heard: Callable[[str, bool, str], bool]
) -> SeasonClock:
    """The clock with only the files whose audio plays at the other speed retimed, told by the audio itself.

    A frame rate alone doesn't say it. A 25 fps release of a film-rate show plays its audio 4.3 % fast (Bones: slowed
    to film speed it matches the Blu-rays, as it plays nothing), but a release can change only the frame rate and keep
    the audio as it was (RuPaul's Drag Race UK S08E04: a 23.976 fps AMZN release of a 25 fps show, whose audio, sped
    up, matched nothing, and as it plays matched the 25 fps copy of the episode 897 of 900 s). So each file at the other
    frame rate is matched both ways against the files at the group's speed, and is retimed only when its retimed audio
    matches more of them than its own does; on a tie it is matched as it plays.

    Args:
        clock: :func:`season_clock`, from the files' frame rates.
        references: The files at the group's speed (as they play).
        heard: Whether a file (as it plays, or retimed: the second argument) has a run with a reference that isn't
            mostly silence (:func:`heard_in`).

    Returns:
        The clock with the files that stay as they play left out of its factors.
    """
    retimed = {}
    for path, factor in clock.factors.items():
        others = [reference for reference in references if reference != path]
        if sum(heard(path, True, r) for r in others) > sum(heard(path, False, r) for r in others):
            retimed[path] = factor
    return SeasonClock(clock.speed, retimed)


def heard_in(runs: Sequence[Run], points: np.ndarray, *, first: bool) -> bool:
    """Whether a pair's runs hold one that isn't mostly silence on one file's side: silence fingerprints to one value
    whatever the speed, so a run over it tells nothing about which speed the file plays at.

    Args:
        runs: The pair's runs.
        points: The file's points (as matched).
        first: Whether the file is the pair's first (its side of a run is ``a``).
    """
    for run in runs:
        start_s, end_s = (run.a_start_s, run.a_end_s) if first else (run.b_start_s, run.b_end_s)
        if not mostly_silence(points, IntroSegment(start_s, end_s, 0)):
            return True
    return False


def in_own_time(segment: IntroSegment, factor: float | None) -> IntroSegment:
    """A segment matched at the group's speed in the file's own seconds (its retime factor; None: not retimed)."""
    if factor is None:
        return segment
    return IntroSegment(segment.start_s * factor, segment.end_s * factor, segment.support)


def in_own_times(candidate: IntroCandidate, target: str, factors: Mapping[str, float]) -> IntroCandidate:
    """A cluster matched at the group's speed in each file's own seconds, for the end-picture check.

    The target's stretch and hits are scaled by its factor. A partner's start is set so that its offset (its start
    minus the hit's) is exact at the stretch's end, where the pictures are compared: across the 3 s compared, a 4.3 %
    speed difference drifts 0.13 s, inside the check's half-second grid.

    Args:
        candidate: One of the target's clusters, at the group's speed.
        target: The episode.
        factors: :attr:`SeasonClock.factors`.

    Returns:
        The cluster in own seconds; the same cluster when neither the target nor a partner was retimed.
    """
    if target not in factors and not any(hit.partner in factors for hit in candidate.members):
        return candidate
    own = factors.get(target, 1.0)
    end_s = candidate.segment.end_s
    hits = []
    for hit in candidate.members:
        partner_end_s = (end_s + hit.partner_start_s - hit.start_s) * factors.get(hit.partner, 1.0)
        offset_s = partner_end_s - end_s * own
        hits.append(Hit(hit.start_s * own, hit.end_s * own, hit.partner, hit.start_s * own + offset_s))
    return IntroCandidate(in_own_time(candidate.segment, own), tuple(hits))
