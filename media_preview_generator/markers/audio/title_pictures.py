"""Titles told by their pictures: a presenter can talk over a title sequence, or a release can have other music, but its
pictures stay the same in every episode.

An episode nothing else gives an intro is compared with the intros its season's other episodes have
(``season_known.pictured_titles``), and with the openings of the ones that have none either. Every frame is kept as 64
bits (which of each two neighbouring blocks of an 8x8 grid is brighter), so a stretch is decoded once per file and then
compared from markers.db. Of 1,610 comparisons with another show's titles none shared as much as 35 % of their frames
within ``MAX_BIT_DIFF``; titles a season shares had 50 to 100 %.
"""

from __future__ import annotations

from typing import NamedTuple

import numpy as np

from .end_picture import FRAME_H, FRAME_W, Frames

# Stored with every hash: a change to how frames are hashed makes them read again.
VERSION = 1
FPS = 4
MAX_BIT_DIFF = 8
# Frames whose grey levels vary by less than this (fades, black) show no picture: they are stored as 0, which no picture
# hashes to, and match nothing. This limit and the shares and lengths below have no recorded measurement: they are
# conventions for the least that can be told from pictures.
MIN_STD = 8.0
# How much of an intro's pictures, and how many seconds of them, an episode must show to have those titles.
MIN_SHARE = 0.5
MIN_SHOWN_S = 4.0
# How much one other episode's intro takes to tell them without a second one.
ALONE_SHARE = 0.8
ALONE_SHOWN_S = 10.0
# Titles fade in and out: where their pictures start or stop this near the intro's own start or end, that is it.
FADE_S = 3.0
# A stretch two episodes without an intro share: how long, how much of it may differ, and how long at once (an
# episode's own shot, or a fade between two).
MIN_STRETCH_S = 8.0
MIN_STRETCH_SHARE = 0.7
MAX_STRETCH_GAP_S = 1.0

_GRID = 8
_BLOCK_H, _BLOCK_W = FRAME_H // _GRID, FRAME_W // _GRID


class Shown(NamedTuple):
    """Where an episode shows another's titles: from and to in its pictures, and how much of them."""

    start_s: float
    end_s: float
    share: float
    shown_s: float


def hashes(decoded: Frames, start_s: float, length_s: float) -> np.ndarray:
    """The pictures of a stretch, ``FPS`` a second.

    Args:
        decoded: Its decoded frames (``end_picture.decode_frames``).
        start_s: Where it starts, in seconds from the start of the file.
        length_s: How long it is.

    Returns:
        One 64-bit hash per moment; 0 where the frame shows no picture, or the file has none.
    """
    found = np.zeros(round(length_s * FPS), dtype=np.uint64)
    if not decoded:
        return found
    at_s = np.array([time for time, _frame in decoded])
    for moment in range(len(found)):
        wanted_s = start_s + moment / FPS
        nearest = int(np.argmin(np.abs(at_s - wanted_s)))
        if abs(at_s[nearest] - wanted_s) <= 1 / FPS:
            found[moment] = _hash(decoded[nearest][1])
    return found


def _hash(frame: np.ndarray) -> np.uint64:
    if frame.std() < MIN_STD:
        return np.uint64(0)
    inside = frame[: _GRID * _BLOCK_H, : _GRID * _BLOCK_W]
    blocks = inside.reshape(_GRID, _BLOCK_H, _GRID, _BLOCK_W).mean(axis=(1, 3))
    brighter = np.roll(blocks, -1, axis=1) > blocks
    return np.packbits(brighter).view("<u8")[0]


def _alike(own: np.ndarray, other: np.ndarray) -> tuple[np.ndarray, np.ndarray]:
    """The moments of both that show the same picture."""
    same = np.bitwise_count(own[:, None] ^ other[None, :]) <= MAX_BIT_DIFF
    return np.nonzero(same & (own != 0)[:, None] & (other != 0)[None, :])


def titles_shown(own: np.ndarray, titles: np.ndarray) -> Shown | None:
    """Where an episode shows another's titles, all at the same distance: as they play there.

    Args:
        own: The episode's pictures.
        titles: Those of the other's intro.

    Returns:
        Where, in seconds from its first picture; None when it shows less than ``MIN_SHARE`` or ``MIN_SHOWN_S`` of them.
    """
    pictures = int(np.count_nonzero(titles))
    own_at, titles_at = _alike(own, titles)
    if not pictures or not len(own_at):
        return None
    shifts = own_at - titles_at
    counts = np.bincount(shifts + len(titles))
    shift = int(np.argmax(counts)) - len(titles)
    shown = int(np.max(counts))
    if shown < MIN_SHARE * pictures or shown < MIN_SHOWN_S * FPS:
        return None
    at = np.sort(titles_at[shifts == shift])
    first, last = int(at[0]), int(at[-1]) + 1
    fade = FADE_S * FPS
    first = 0 if first <= fade else first
    last = len(titles) if len(titles) - last <= fade else last
    return Shown(max(0, first + shift) / FPS, min(len(own), last + shift) / FPS, shown / pictures, shown / FPS)


def shared_stretch(own: np.ndarray, other: np.ndarray) -> tuple[float, float] | None:
    """The longest stretch of pictures two episodes share, in seconds from the first one's first picture; None when
    there is none of ``MIN_STRETCH_S``."""
    own_at, other_at = _alike(own, other)
    if not len(own_at):
        return None
    shifts = own_at - other_at
    counts = np.bincount(shifts + len(other))
    best: tuple[int, int] | None = None
    for shift in np.flatnonzero(counts >= MIN_STRETCH_SHARE * MIN_STRETCH_S * FPS) - len(other):
        at = np.sort(own_at[shifts == shift])
        for run in np.split(at, np.flatnonzero(np.diff(at) > MAX_STRETCH_GAP_S * FPS + 1) + 1):
            first, last = int(run[0]), int(run[-1]) + 1
            long_enough = last - first >= MIN_STRETCH_S * FPS and len(run) >= MIN_STRETCH_SHARE * (last - first)
            if long_enough and (best is None or last - first > best[1] - best[0]):
                best = first, last
    return None if best is None else (best[0] / FPS, best[1] / FPS)
