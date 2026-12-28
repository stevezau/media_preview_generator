"""Where an episode's final scene ends when its credits begin over it (#620).

Many shows put the first names over the closing scene, and a skip from the first name jumps over the end of the
episode. Two things tell that apart from real credits, one look and one sound a second. The names lie on the picture,
not on a card or on a panel beside it, and the story goes on in it: someone speaks through it, or, in a scene with
little talk, it is still the place the seconds before the names showed and the names are captions on it. Pure rules on
what each second shows and sounds like; :mod:`.detector` reads them.
"""

from __future__ import annotations

from collections.abc import Sequence
from itertools import pairwise
from typing import NamedTuple

import numpy as np

from .frames import FRAME_H
from .roll_rule import Box

# A credit card, a logo on a plain ground or a black frame has most of its pixels in two brightness values (the ground
# and the lettering); footage spreads over many. Measured on 505 frames sorted by eye: 0 of 204 footage frames and 2 of
# 301 cards fall on the wrong side.
PLAIN_SHARE = 0.85
_PLAIN_SPREAD = 3
# A dark scene spreads over the near-black values too, where a black card holds one of them: a value this dark counts
# only its next neighbours (Brooklyn Nine-Nine S03E14's night scene: 8 of 40 frames plain without it, none with it).
_DARK = 20
_DARK_SPREAD = 1
# A dark card's ground is one shade all over. In a night scene no shade holds half the picture and parts are a little
# lighter: at most 33% and at least 17% on people in the dark (Brooklyn Nine-Nine S03E14 and S03E18, The Son S02E08).
# Grey and black pages of names have nothing a little lighter, and names that glow (Looking S02E02) leave 67% one shade.
# In the middle of 260 other episodes, dark footage is at up to 43% one shade.
_NIGHT = 24
_LITTLE_LIGHTER = 12
NIGHT_SHARE = 0.1
ONE_SHADE_SHARE = 0.5
# Credits that open on cards are read no further: more than this share of their first seconds is plain.
OPENING_S = 6
OPENING_CARDS_SHARE = 0.4
# The scene ends at two plain seconds in a row that go on being mostly plain (a fade or a cut to black inside the scene
# doesn't).
ENDS_WITHIN_S = 15
ENDS_PLAIN_SHARE = 0.6
# Names on a panel stand on one shade: at least this share of the few pixels around the middle one of them is in it, and
# so is at least PANEL_SHARE of the picture (a wall or a sleeve behind a caption is less). The panel lasts while
# PANEL_HELD_SHARE of it keeps its shade and some of the boxed text, if any, stands on it: drawings beside the names are
# often boxed too, and black bars stay through every cut while names lie on the picture between them. Credits stay on
# their panel for at least PANEL_STAYS_SHARE of what is left. Measured on endings heard as talk: all 22 of Bob's Burgers
# with their names beside a drawing pass (on a panel for at least 82% of their seconds), 43 of 51 other panels, and 1 of
# 673 scenes with names over them. A held share of 0.75 answers the same; a stays share of 0.6 passes one more scene.
# A subtitle that stays in a black bar while names lie on the picture still passes for a panel (none of the 673 does).
GROUND_SHARE = 0.8
_AROUND_PX = 3
PANEL_SHARE = 0.15
PANEL_HELD_SHARE = 0.8
PANEL_STAYS_SHARE = 0.65
# Someone speaks in at least this share of the scene's seconds. Names over a montage with music stay credits: almost all
# of those hold under a tenth.
MIN_SPEECH_SHARE = 0.3
# No longer than this passes without a word before the scene's last one. Credits over a song with the next episode's
# preview after them are quiet for longer.
MAX_QUIET_S = 12
# A scene shorter than this is the lead-in to the credits.
MIN_SCENE_S = 6
# One longer than this is an ending song: they run about 90 s, and singing can be heard as talk.
MAX_SCENE_S = 75
# Seconds past these can't change :func:`scene_end`'s answer, so no more are decoded: the latest end it gives, the
# seconds that end looks ahead, one more for the night-scene check's neighbour and one in case the decode's last second
# is missing.
LOOKED_AT_S = MAX_SCENE_S + ENDS_WITHIN_S + 2
# A scene with little talk goes on from the seconds before the names. They are read from this long before the first name
# up to a few seconds before it: names are often read a little late, and a credits backdrop would match itself.
BEFORE_S = 20
BEFORE_GAP_S = 5
# Two seconds show the same place when their light and colours overlap by this much (1 is the same picture), and the
# story goes on when at least this share of the scene shows a place from before the names. A new place, a drawn backdrop
# or scenery hardly overlaps. A share from 0.25 to 0.4 and an overlap from 0.75 to 0.8 answer nearly the same.
SAME_PLACE = 0.75
SAME_PLACE_SHARE = 0.25
# Names roll over one held shot of the closing place too (a tree, a coast, a portrait); a scene cuts from shot to shot.
# Neither this nor the correlation below has a recorded measurement.
MAX_SHOT_S = 10
# Two seconds are one shot when their pictures' layouts match by at least this (a correlation).
_SAME_SHOT = 0.6
# Names over a scene keep to one part of the picture: on 23 such scenes sorted by eye the text's height, on its tallest
# quarter of seconds, is 4 to 54% of the frame's. Pages of names over a backdrop or clips are 57 to 94% (12 credits).
PAGE_HEIGHT_SHARE = 0.55
PAGES_SHARE = 0.25
# A frame flatter than this is black or a plain card, which looks the same everywhere. People at night are at 5 to 7
# (The Son S02E08).
_FLAT = 4
# The fewest seconds before the names that can say what the place looked like. A convention.
_MIN_BEFORE = 3
_LAYOUT_ROWS, _LAYOUT_COLUMNS = 18, 32
# The credits left after the scene must be worth a marker (``marker_types.MIN_SEGMENT_MS``).
MIN_CREDITS_LEFT_S = 3


def is_plain(plane: np.ndarray) -> bool:
    """Whether a frame is a card, a logo on a plain ground or black, not footage.

    Args:
        plane: One uint8 luma plane.
    """
    counts = np.bincount(plane.ravel(), minlength=256)
    plain = 0
    for _ in range(2):
        peak = int(np.argmax(counts))
        spread = _spread(peak)
        near = slice(max(0, peak - spread), peak + spread + 1)
        plain += int(counts[near].sum())
        counts[near] = 0
    return plain >= PLAIN_SHARE * plane.size


def _spread(shade: int) -> int:
    """How far from a plain ground's shade its pixels lie."""
    return _DARK_SPREAD if shade < _DARK else _PLAIN_SPREAD


def shows_cards(planes: Sequence[np.ndarray]) -> list[bool]:
    """Which seconds show a card (:func:`is_plain`) and not a night scene, which is as plain. A lone dark second is a
    scene fading to black, not a night scene (Bunheads S01E17).

    Args:
        planes: One uint8 luma plane a second.
    """
    plain = [is_plain(plane) for plane in planes]
    dark = [flat and is_night(plane) for flat, plane in zip(plain, planes, strict=True)]
    in_a_night_scene = [night and sum(dark[max(0, s - 1) : s + 2]) > 1 for s, night in enumerate(dark)]
    return [flat and not night for flat, night in zip(plain, in_a_night_scene, strict=True)]


def is_night(plane: np.ndarray) -> bool:
    """Whether a frame is dark footage: near black, with parts a little lighter than the rest.

    Args:
        plane: One uint8 luma plane.
    """
    # A block's middle value looks past grain and lettering.
    shades = np.median(_blocks(plane), axis=(1, 3)).astype(np.intp)
    ground = int(np.argmax(np.bincount(shades.ravel())))
    if ground >= _NIGHT or (shades == ground).mean() >= ONE_SHADE_SHARE:
        return False
    lighter = (shades > ground + 1) & (shades < ground + _LITTLE_LIGHTER)
    return bool(lighter.mean() > NIGHT_SHARE)


def _blocks(plane: np.ndarray) -> np.ndarray:
    """A luma plane cut into ``_LAYOUT_ROWS`` x ``_LAYOUT_COLUMNS`` blocks: (block row, row, block column, column)."""
    rows, columns = plane.shape[0] // _LAYOUT_ROWS, plane.shape[1] // _LAYOUT_COLUMNS
    whole = plane[: rows * _LAYOUT_ROWS, : columns * _LAYOUT_COLUMNS]
    return whole.reshape(_LAYOUT_ROWS, rows, _LAYOUT_COLUMNS, columns)


def opens_on_cards(plain: Sequence[bool]) -> bool:
    """Whether credits begin on cards, so no scene runs under them.

    Args:
        plain: One flag a second from the credits start (:func:`shows_cards`); only the first ``OPENING_S`` count.
    """
    opening = plain[:OPENING_S]
    return sum(opening) > OPENING_CARDS_SHARE * len(opening)


def scene_end(plain: Sequence[bool]) -> int | None:
    """The second at which the footage under a stretch of names gives way to cards, logos or black for good.

    Args:
        plain: One flag a second over the stretch.

    Returns:
        Seconds after the names start, the stretch's whole length when the footage never gives way, or None when there
        is no scene to keep: the credits open on cards, the footage is only a lead-in, or it runs too long to be one.
    """
    if opens_on_cards(plain):
        return None
    end = len(plain)
    for second in range(len(plain) - 1):
        ahead = plain[second : second + ENDS_WITHIN_S]
        if plain[second] and plain[second + 1] and sum(ahead) >= ENDS_PLAIN_SHARE * len(ahead):
            end = second
            break
    return end if MIN_SCENE_S <= end <= MAX_SCENE_S else None


class _Panel(NamedTuple):
    """The ground names stand on: its shade, and which pixels of the picture are in it."""

    shade: int
    area: np.ndarray


def _in_shade(plane: np.ndarray, shade: int) -> np.ndarray:
    """Which pixels of a luma plane are in a plain ground's shade."""
    return np.abs(plane.astype(np.int16) - shade) <= _spread(shade)


def _around(picture: np.ndarray, boxes: Sequence[Box]) -> list[np.ndarray]:
    """The few pixels around each box that no text covers; a box with none is left out.

    Args:
        picture: A luma plane, or a mask of its size.
        boxes: Where the second's text is, in the plane's own pixels.
    """
    text = np.zeros(picture.shape, dtype=bool)
    for left, top, right, bottom in boxes:
        text[top : bottom + 1, left : right + 1] = True
    around = []
    for left, top, right, bottom in boxes:
        near = (slice(max(0, top - _AROUND_PX), bottom + _AROUND_PX + 1),
                slice(max(0, left - _AROUND_PX), right + _AROUND_PX + 1))  # fmt: skip
        around.append(picture[near][~text[near]])
    return [pixels for pixels in around if pixels.size]


def _panel_under(plane: np.ndarray, boxes: Sequence[Box]) -> _Panel | None:
    """The panel the names of one second stand on, or None when they lie on the picture.

    Args:
        plane: The second's uint8 luma plane.
        boxes: Where its text is, in the plane's own pixels.
    """
    around = _around(plane, boxes)
    if not around:
        return None
    shade = int(np.argmax(np.bincount(np.concatenate(around))))
    area = _in_shade(plane, shade)
    if area.mean() < PANEL_SHARE or np.median([_in_shade(pixels, shade).mean() for pixels in around]) < GROUND_SHARE:
        return None
    return _Panel(shade, area)


def _lasts(panel: _Panel, plane: np.ndarray, boxes: Sequence[Box]) -> bool:
    """Whether a later second still has the panel, with some of the second's text on it if there is any."""
    left = panel.area & _in_shade(plane, panel.shade)
    if left.sum() < PANEL_HELD_SHARE * panel.area.sum():
        return False
    return not boxes or any(pixels.mean() >= GROUND_SHARE for pixels in _around(left, boxes))


def on_panels(planes: Sequence[np.ndarray], shown: Sequence[Sequence[Box]]) -> list[bool]:
    """Which seconds show their names on a panel: a plain ground laid out for them, with a picture beside it.

    Such a second is a credit card that shares the screen, so :func:`shows_cards` takes it for footage.

    Args:
        planes: One uint8 luma plane a second.
        shown: Each second's text boxes, without the ones that never move (a channel's logo).
    """
    seconds = []
    panel: _Panel | None = None
    for plane, boxes in zip(planes, shown, strict=False):
        under = _panel_under(plane, boxes) if boxes else None
        if under is None and panel is not None and _lasts(panel, plane, boxes):
            under = panel
        panel = under
        seconds.append(panel is not None)
    return seconds


def panel_start(on_panel: Sequence[bool]) -> int | None:
    """The second from which names stand on a panel for good, or None when they never do.

    A dark or bare part of a shot passes for a panel until the next cut, so a panel that doesn't open the stretch lasts
    at least ``ENDS_WITHIN_S``.

    Args:
        on_panel: One flag a second over the footage under a stretch of names (:func:`on_panels`).
    """
    for second in range(max(1, len(on_panel) - ENDS_WITHIN_S + 1)):
        ahead = on_panel[second:]
        if sum(ahead[:2]) == 2 and sum(ahead) >= PANEL_STAYS_SHARE * len(ahead):
            return second
    return None


def is_spoken(speech: Sequence[bool]) -> bool:
    """Whether people talk in enough of a stretch, with no long quiet before the last word: a scene, not music.

    Args:
        speech: One flag a second (``voice.analyze.run``).
    """
    if not speech or sum(speech) < MIN_SPEECH_SHARE * len(speech):
        return False
    spoken = [second for second, speaks in enumerate(speech) if speaks]
    return all(after - before - 1 <= MAX_QUIET_S for before, after in pairwise([-1, *spoken]))


class Look(NamedTuple):
    """What one frame shows, for comparing two of them.

    Attributes:
        colours: The square roots of the shares of its pixels in each step of light and colour, so that two frames'
            product is their overlap: 1 for the same shares, 0 for none in common.
        layout: Its picture shrunk to a few blocks, centred and of length 1, so that two frames' product is their
            correlation.
        flat: Black, or hardly more than one brightness.
    """

    colours: np.ndarray
    layout: np.ndarray
    flat: bool


def look(frame: np.ndarray) -> Look:
    """What a frame shows.

    Args:
        frame: One NV12 frame: the uint8 luma rows, then half as many rows of U and V bytes in turn.
    """
    rows = frame.shape[0] * 2 // 3
    luma, chroma = frame[:rows], frame[rows:].reshape(rows // 2, -1, 2)
    light = luma.reshape(rows // 2, 2, -1, 2).mean(axis=(1, 3)).astype(np.intp) >> 5
    # Colours crowd around grey (128): steps of 8 within 36 of it, one more on each side.
    u, v = np.moveaxis(np.clip((chroma.astype(np.intp) - 92) // 8, 0, 8), 2, 0)
    counts = np.bincount((light * 81 + u * 9 + v).ravel(), minlength=8 * 81)
    layout = _blocks(luma).mean(axis=(1, 3)).ravel()
    layout -= layout.mean()
    return Look(np.sqrt(counts / counts.sum()), layout / max(1e-6, float(np.linalg.norm(layout))),
                float(luma.std()) <= _FLAT)  # fmt: skip


def same_place(before: Sequence[Look], after: Sequence[Look]) -> bool:
    """Whether a stretch goes back to a place shown before it for at least ``SAME_PLACE_SHARE`` of its seconds. Black
    and plain frames look the same everywhere, so too few others before it tell nothing.

    Args:
        before: One look a second of the earlier stretch.
        after: One look a second of the later one.
    """
    places = [seen.colours for seen in before if not seen.flat]
    if len(places) < _MIN_BEFORE or not after:
        return False
    overlap = np.stack([seen.colours for seen in after]) @ np.stack(places).T
    return bool((overlap.max(axis=1) > SAME_PLACE).mean() >= SAME_PLACE_SHARE)


def carries_on(before: Sequence[Look], scene: Sequence[Look]) -> bool:
    """Whether the footage under the names goes on with the scene playing before them, cutting from shot to shot.

    Args:
        before: One look a second from ``BEFORE_S`` before the names to ``BEFORE_GAP_S`` before them.
        scene: One look a second under the names, up to where the footage gives way (:func:`scene_end`).
    """
    if not same_place(before, scene):
        return False
    cuts = [
        s
        for s, (a, b) in enumerate(pairwise(scene), start=1)
        if float(a.layout @ b.layout) < _SAME_SHOT and not (a.flat and b.flat)
    ]
    return max(end - start for start, end in pairwise([0, *cuts, len(scene)])) <= MAX_SHOT_S


def shows_pages(shown: Sequence[Sequence[Box]]) -> bool:
    """Whether the names fill pages, which are credits whatever plays behind them, and aren't captions on a scene.

    Args:
        shown: Each second's text boxes, without the ones that never move (a channel's logo).
    """
    heights = [max(box[3] for box in boxes) - min(box[1] for box in boxes) + 1 for boxes in shown if boxes]
    pages = sum(height > PAGE_HEIGHT_SHARE * FRAME_H for height in heights)
    return pages > 0 and pages >= PAGES_SHARE * len(heights)
