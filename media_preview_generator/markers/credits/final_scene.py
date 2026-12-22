"""Where an episode's final scene ends when its credits begin over it (#620).

Many shows put the first names over the closing scene: people are still talking, and a skip from the first name jumps
over the end of the episode. Two things tell that apart from real credits, one look and one sound a second: the picture
isn't a credit card, and someone speaks through it. Pure rules on those two lists; :mod:`.detector` reads them.
"""

from __future__ import annotations

from collections.abc import Sequence
from itertools import pairwise

import numpy as np

# A credit card, a logo on a plain ground or a black frame has most of its pixels in two brightness values (the ground
# and the lettering); footage spreads over many. Measured on 505 frames sorted by eye: 0 of 204 footage frames and 2 of
# 301 cards fall on the wrong side.
PLAIN_SHARE = 0.85
_PLAIN_SPREAD = 3
# A dark scene spreads over the near-black values too, where a black card holds one of them: a value this dark counts
# only its next neighbours (Brooklyn Nine-Nine S03E14's night scene: 8 of 40 frames plain without it, none with it).
_DARK = 20
_DARK_SPREAD = 1
# Credits that open on cards are read no further: more than this share of their first seconds is plain.
OPENING_S = 6
OPENING_CARDS_SHARE = 0.4
# The scene ends at two plain seconds in a row that go on being mostly plain (a fade or a cut to black inside the scene
# doesn't).
ENDS_WITHIN_S = 15
ENDS_PLAIN_SHARE = 0.6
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
# The credits left after the scene must be worth a marker (``decide.MIN_SEGMENT_MS``).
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
        spread = _DARK_SPREAD if peak < _DARK else _PLAIN_SPREAD
        near = slice(max(0, peak - spread), peak + spread + 1)
        plain += int(counts[near].sum())
        counts[near] = 0
    return plain >= PLAIN_SHARE * plane.size


def opens_on_cards(plain: Sequence[bool]) -> bool:
    """Whether credits begin on cards, so no scene runs under them.

    Args:
        plain: One flag a second from the credits start (:func:`is_plain`); only the first ``OPENING_S`` count.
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


def is_spoken(speech: Sequence[bool]) -> bool:
    """Whether people talk in enough of a stretch, with no long quiet before the last word: a scene, not music.

    Args:
        speech: One flag a second (``voice.analyze.run``).
    """
    if not speech or sum(speech) < MIN_SPEECH_SHARE * len(speech):
        return False
    spoken = [second for second, speaks in enumerate(speech) if speaks]
    return all(after - before - 1 <= MAX_QUIET_S for before, after in pairwise([-1, *spoken]))
