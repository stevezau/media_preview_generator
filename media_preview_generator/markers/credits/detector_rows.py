"""Reading rows for words: the card a roll starts on, the dense rows before it, and whether a frame reads as a card."""

from __future__ import annotations

import dataclasses
import os
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, cast

import numpy as np
from loguru import logger

from . import cards, frames, roll_rule
from .cards import RETRY_SCALE
from .detector_ends import small_text
from .detector_reads import CreditsTextResult, reading_args

if TYPE_CHECKING:
    pass


# The part of the tail before the roll is read at this many frames a second (Plex's rate), because keyframes can lie
# 10 s apart and miss a short run of cards.
SECTION_FPS = 0.5
READING_CARD_PHASE = "Reading the card the credits start on…"
# The first card read has to start within this of the start's own text: two 1 fps decodes sample up to a second apart,
# and a card fading in can box a second later.
LANDS_ON_S = 2.0
# Words of the ending's legal text ("This motion picture was created by ... for purposes of copyright law", "All Rights
# Reserved"): a card holding two of them is credits however its sentences read. One alone is a story's word too.
LEGAL_MARKERS = ("copyright", "rights reserved", "motion picture", "for purposes of", "©")


def is_card(lines: list[str]) -> bool:
    return (
        cards.card_kind(lines) is cards.CardKind.CREDIT
        or cards.is_billing(lines)
        or sum(marker in " ".join(lines).lower() for marker in LEGAL_MARKERS) >= 2
    )


def past_prose(
    path: str,
    found: CreditsTextResult,
    *,
    decode: dict[str, Any],
    read_text: Callable[[np.ndarray], list[list[str]]],
    show: Callable[[str], None],
) -> CreditsTextResult:
    """The answer with its start moved past the prose cards it lands on.

    Only a start on a card on black is read: the first text at or after it, in the rows already read, has to be dark.
    The card itself comes from 1 fps rows from the start (``cards.FIRST_CARD_WINDOW_S``, overlays left out:
    :func:`cards.cards`) and is read once at full size (``cards.READ_SCALE``) on the worker's device. When it reads as
    prose, the rest of ``cards.CARD_WINDOW_S`` after it is decoded at 1 fps at both sizes, the 640x360 frames without
    the tall boxes 320x180 didn't box (:func:`small_text`: small credit cards count, dark footage doesn't), and each
    card there is read in turn: the start moves to the first that isn't prose. Both windows stop at the answer's end
    when it has one (a scene follows the roll). The start never moves to or past that end, and the end never moves.

    Args:
        path: The media file.
        found: The answer, with a start.
        decode: :func:`find_credits`' decode arguments.
        read_text: The words on luma planes.
        show: Shows the step on the worker row.

    Returns:
        ``found``, or ``found`` with the new start and ``prose_start_s`` set to the old one.
    """
    start = cast(float, found.start_s)
    shown = roll_rule.without_overlays(
        sorted([*found.fine_rows, *found.key_rows], key=lambda row: row[0]), found.overlays
    )
    text_at_start = next((row for row in shown if row[0] >= start and roll_rule.boxes_of(row)), None)
    if text_at_start is None or text_at_start[2] >= roll_rule.ROLL_RULE.dark:
        return found
    name = os.path.basename(path)
    reading = reading_args(decode)

    def one_fps(start_s: float, end_s: float, scale: int = 1) -> list[roll_rule.Row]:
        return frames.decode_rows(path, **decode, start_s=start_s, length_s=end_s - start_s, keyframes_only=False,
                                  fps=1, scale=scale)  # fmt: skip

    def read(card: cards.Card) -> list[str]:
        show(READING_CARD_PHASE)
        lines = frames.read_text_at(path, at_s=card.read_s, scale=cards.READ_SCALE, read_text=read_text, **reading)
        logger.debug("{}: the card at {:.1f} s reads {}", name, card.read_s, lines)
        return lines

    def window_end(length_s: float) -> float:
        # Never past the roll's end: there only the scene after it plays, and no card there could be the new start. The
        # end is the roll's last credit frame, and a -t window leaves its own last second out, so it runs 1 s beyond.
        return start + length_s if found.end_s is None else min(start + length_s, found.end_s + 1.0)

    show(READING_CARD_PHASE)
    near = roll_rule.without_overlays(one_fps(start, window_end(cards.FIRST_CARD_WINDOW_S)), found.overlays)
    first = next(iter(cards.cards(near, start)), None)
    if first is None or first.first_s > text_at_start[0] + LANDS_ON_S:
        # 320x180 first sees text later than the start's own: the start is on text only a 640x360 reading boxed (small
        # credits), and the card found is another, never the one the start lands on.
        return found

    def rest() -> list[cards.Card]:
        end_s = window_end(cards.CARD_WINDOW_S)
        if end_s <= first.last_s + 1.0:  # the first card runs to the roll's end: no second card to find
            return []
        cut_by_the_window = found.end_s is None or end_s < found.end_s + 1.0
        seen = {row[0]: roll_rule.boxes_of(row) for row in one_fps(first.last_s, end_s)}
        larger = roll_rule.without_overlays(small_text(one_fps(first.last_s, end_s, RETRY_SCALE), seen), found.overlays)
        # A card still on screen in the window's last second is cut short there (it would read as a one-second card);
        # one at the roll's own end just ends with the roll.
        return [
            card
            for card in cards.cards(larger, first.last_s)
            if first.last_s < card.first_s and not (cut_by_the_window and card.last_s + 1.0 >= end_s)
        ]

    moved = cards.past_prose(first, rest, read)
    if moved is None or (found.end_s is not None and moved >= found.end_s):
        return found
    logger.debug("{}: the credits start at {:.1f} s is on prose cards; moved to {:.1f} s", name, start, moved)
    return dataclasses.replace(found, start_s=moved, prose_start_s=start)


def dense_rows(
    path: str, from_s: float, to_s: float, decode: dict[str, Any], *, scale: int = 1, timeout_s: float | None = None
) -> tuple[roll_rule.Row, ...]:
    """The frames from ``from_s`` to ``to_s`` at ``SECTION_FPS``: the tail before the roll, read denser than the
    keyframes so a short run of cards isn't missed. Frames the others are predicted from are the only ones decoded
    (``-skip_frame noref``, as Plex's own credits pass does). The worker's device, cancel, pause and time limit are the
    other decodes' (``decode`` is :func:`find_credits`' argument set).

    Args:
        path: The media file.
        from_s: The first second read.
        to_s: Where reading stops (the roll's start).
        decode: :func:`find_credits`' decode arguments.
        scale: The size the answer was read at, in multiples of 320x180.
        timeout_s: The decode's time limit; None keeps the decode's own.

    Returns:
        The rows, boxes as detected (overlays not yet left out; at ``RETRY_SCALE`` without the boxes too tall for small
        text, :func:`small_text`); none when the window is shorter than one frame.
    """
    if to_s - from_s < 1.0 / SECTION_FPS:
        return ()
    limit: dict[str, Any] = {} if timeout_s is None else {"timeout_s": timeout_s}
    rows = frames.decode_rows(path, **decode, start_s=from_s, length_s=to_s - from_s, keyframes_only=False,
                              skip_non_ref=True, fps=SECTION_FPS, scale=scale, **limit)  # fmt: skip
    return tuple(rows if scale == 1 else small_text(rows, {}))


@dataclass(frozen=True)
class Proof:
    """What a stretch's read frames showed.

    Attributes:
        first_credit_s: The earliest read frame that was a credit card holding a role (None when none was).
        proven: A card with a role over a name, ``SECTION_CREDIT_CARDS`` different cards holding a role, or two
            billing cards (``cards.is_billing``) with no name in common.
        words: The roles found, then the names, at most ``SECTION_WORDS``; with a line in Japanese, Chinese or Korean
            among them when the cards hold one.
        first_billing_s: The earliest read frame of the two billing cards that proved the stretch (None when they
            didn't).
    """

    first_credit_s: float | None
    proven: bool
    words: tuple[str, ...]
    first_billing_s: float | None = None
