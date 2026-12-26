"""Where the picture and a section end, which text is small enough to count, and the steps back before the tail."""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING

from . import frames, roll_rule
from .detector_reads import CreditsTextResult

if TYPE_CHECKING:
    pass


# The first step before the tail keeps the one decode's time limit it always had, counted from its start, and every
# later step gets what is left of it, so a reading's worst case stays what it was (a file with no answer at 320x180 has
# two readings, :func:`find_credits`). Every later step that would start past it, or runs past it, is a timeout like any
# decode's: the file is asked again the next day. Time paused (:class:`..freeze.Freeze`) doesn't count, as it doesn't
# for one decode's own limit.
LOOK_BACK_TIMEOUT_S = frames.DECODE_TIMEOUT_S
# In the 640x360 reading (``cards.RETRY_SCALE``) a box more than this many pixels tall (in 320x180 pixels) is not the
# small text that reading is for, and is dropped unless the 320x180 reading boxed it too (a keyframe's logo or title,
# text either way): small text makes boxes 4-11 px tall there (2,054 of the 2,084 boxes only the larger frame found on
# 18 real rolls; 20 more are 12-15 px), while at 640x360 the model also boxes dark footage -- blobs up to the frame's
# height -- which on a dark frame (one box makes a credit frame) join into runs. Measured on the files the larger
# reading answered: 11 px loses a real roll, 19 px lets a making-of's blobs back in as a run 336 s before its credits,
# 15 px has neither.
SMALL_TEXT_MAX_HEIGHT_PX = 15


def picture_end_s(rows: Sequence[roll_rule.Row], duration_s: float) -> float:
    """Where the file's picture ends, for whether a scene follows the credits: its last decoded frame when the frames
    stop more than ``roll_rule.KEEP_AFTER_CREDITS_S`` before the file does, else the file's end.

    The sound can run on past the last frame (The Prom's credits song plays 82 s over no picture): skipping the credits
    to the last frame would land on that. A file decoded to its end has a frame within a keyframe of it, so this
    changes nothing for it.

    Args:
        rows: Rows read to the end of the file (the tail's, never a window's that stops short of it).
        duration_s: The file's length.

    Returns:
        Seconds.
    """
    last_s = max((row[0] for row in rows), default=None)
    return last_s if last_s is not None and roll_rule.keeps_a_scene_after(last_s, duration_s) else duration_s


def section_end(
    rows: Sequence[roll_rule.Row],
    first: int,
    last: int,
    next_first_s: float,
    found: CreditsTextResult,
    duration_s: float,
    one_fps: Callable[[float, float], list[roll_rule.Row]],
) -> float | None:
    """A section's end: the roll's end when it lies in the stretch (from its first frame to the next stretch's); else
    the stretch's last text frame, refined at 1 fps (``roll_rule.credits_end``), or None when the file ends within
    ``roll_rule.KEEP_AFTER_CREDITS_S`` of it."""
    last_s = rows[last][0]
    if found.end_s is not None and rows[first][0] <= found.end_s < next_first_s:
        return found.end_s
    if not roll_rule.keeps_a_scene_after(last_s, duration_s):
        return None
    coarse = roll_rule.Coarse(first, last, rows[first][0])
    fine = one_fps(
        max(0.0, roll_rule.end_keyframe_s(rows, coarse) - roll_rule.REFINE_END_BEFORE_S),
        last_s + roll_rule.REFINE_END_AFTER_S,
    )
    return roll_rule.credits_end(rows, coarse, fine, duration_s)


def small_text(
    rows: Sequence[roll_rule.Row], seen_boxes: dict[float, tuple[roll_rule.Box, ...]]
) -> list[roll_rule.Row]:
    """The larger reading's rows without the boxes taller than ``SMALL_TEXT_MAX_HEIGHT_PX`` that the 320x180 reading
    didn't box, each recounted.

    That reading is for text too small to box at 320x180, and such text makes boxes at most that tall. A taller box the
    640x360 frame gives is either text the 320x180 reading boxes too -- kept: a logo or a title boxed at every size is
    text, and the overlays and ``roll_rule.text_all_through`` have to see it, as they do at 320x180 -- or no text at
    all: the model boxes dark footage at 640x360. A tall box is the 320x180 reading's when it lies
    ``roll_rule.OVERLAY_CONTAINMENT`` or more inside one of that frame's boxes there, the test :func:`not_seen` uses.

    Args:
        rows: Rows decoded at ``RETRY_SCALE``, boxes in 320x180 pixels.
        seen_boxes: Each 320x180 keyframe row's boxes by its time; empty for rows no 320x180 keyframe matches.

    Returns:
        Rows of the same length, order and times.
    """
    out = []
    for row in rows:
        tall = tuple(box for box in row[3] if box[3] - box[1] + 1 > SMALL_TEXT_MAX_HEIGHT_PX)
        unseen = set(roll_rule.without_overlays([(row[0], len(tall), row[2], tall)], seen_boxes.get(row[0], ()))[0][3])
        kept = tuple(box for box in row[3] if box not in unseen)
        out.append((row[0], len(kept), row[2], kept))
    return out


def not_seen(
    rows: Sequence[roll_rule.Row], seen_boxes: dict[float, tuple[roll_rule.Box, ...]], *, read_whole: bool = False
) -> list[roll_rule.Row]:
    """The larger reading's keyframe rows without the text the 320x180 reading already boxed in the same frame.

    That text was read at 320x180 and the roll rule found no roll in it; the larger reading is for text too small to box
    there, so it finds its runs and reads a frame's own text without it. Read again, a card the smaller frame already
    showed -- an epilogue card on black, story captions, burnt-in subtitles -- is a credit frame the 24 s join glues
    onto the roll only the larger frame shows (Accused (2020): 4 of the 14 files with no answer at 320x180 started
    13-34 s early on such cards). A box goes when it lies ``roll_rule.OVERLAY_CONTAINMENT`` or more inside one of that
    frame's 320x180 boxes, the same test an overlay's boxes are dropped by, so a frame keeps whatever text only the
    larger frame shows. Frames are matched by their time: both readings decode the same keyframes. A row the smaller
    reading never decoded (a step before the tail it didn't take) keeps all its boxes.

    With ``read_whole`` (the rest of a file after a 320x180 answer's end, :func:`find_credits`), a frame that keeps any
    box is kept whole instead: it shows text only the larger frame boxes, so the 320x180 reading saw only part of it,
    and a roll it half boxed there is made of both. A frame whose every box it boxed still has none.

    Args:
        rows: The larger reading's keyframe rows, boxes in 320x180 pixels.
        seen_boxes: Each 320x180 keyframe row's boxes by its time.
        read_whole: Keep a frame whole when it holds any box the 320x180 reading didn't box.

    Returns:
        Rows of the same length, order and times, each recounted.
    """
    if not seen_boxes:
        return list(rows)
    out = []
    for row in rows:
        unseen = roll_rule.without_overlays([row], seen_boxes.get(row[0], ()))[0]
        out.append(row if read_whole and unseen[1] > 0 else unseen)
    return out


def next_step_start(read_from_s: float, earliest_start_s: float | None) -> float | None:
    """Where the step after the first that ends at ``read_from_s`` starts, or None when no such step is read.

    A step is ``roll_rule.READ_BEFORE_TAIL_S`` long and reads no further back than the ``roll_rule.STORY_BEFORE_RUN_S``
    of story a start at ``earliest_start_s`` needs before it: any start further back is one the decision refuses. Nor is
    it ever shorter than that 30 s: a remainder under it is read with the step before it (up to 150 s long), and one
    left over after the first step is not read. What that saves is a decode of its own -- an ffmpeg start, a seek and a
    hardware decoder brought up -- for a sliver that holds a keyframe or two at most, and often none: a keyframe pass
    over a window without one gives the first keyframe after it (exit 0, on the GPU and the CPU alike), which is the
    first row already read, so :func:`roll_rule.rows_before` drops it.
    None (no bound given) reads no step after the first.
    """
    if earliest_start_s is None:
        return None
    floor_s = earliest_start_s - roll_rule.STORY_BEFORE_RUN_S
    if read_from_s - floor_s < roll_rule.STORY_BEFORE_RUN_S:
        return None
    start_s = read_from_s - roll_rule.READ_BEFORE_TAIL_S
    return start_s if start_s - floor_s >= roll_rule.STORY_BEFORE_RUN_S else floor_s


def step_rows(
    keyframes: Callable[[float, float, float], list[roll_rule.Row]],
    start_s: float,
    end_s: float,
    deadline: float,
    cancel_check: Callable[[], bool] | None,
    name: str,
    *,
    now: Callable[[], float],
) -> list[roll_rule.Row]:
    """One later step's keyframes, decoded within what is left of the look-back's time (``deadline`` on ``now``'s clock,
    which leaves time paused out).

    Raises:
        frames.DecodeCancelledError: The job was cancelled. Asked first, so a cancel that lands once the time has also
            run out is recorded as a cancel, not as a timeout that keeps the file back for a day.
        frames.DecodeTimeoutError: The look-back's time ran out before or during the decode. It is a timeout like any
            decode's, so a stalled mount leaves the file for a day rather than storing "nothing found" --
            in either reading of a tail without an answer; after an answer, :func:`find_credits` keeps that answer.
    """
    if cancel_check and cancel_check():
        raise frames.DecodeCancelledError(f"cancelled before decoding {name}")
    remaining_s = deadline - now()
    if remaining_s <= 0:
        raise frames.DecodeTimeoutError(
            f"reading before the tail of the credits of {name} ran past {LOOK_BACK_TIMEOUT_S:g} s before {end_s:.0f} s"
        )
    return keyframes(start_s, end_s - start_s, remaining_s)
