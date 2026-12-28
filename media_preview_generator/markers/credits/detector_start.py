"""Where the roll starts: one reading of the ending with the roll rule, at its end or around an online source's
start."""

from __future__ import annotations

import functools
import os
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, Any

from loguru import logger

from ...subprocesses.freeze import Freeze
from ..changes import Step
from ..decide_agreement import CREDITS_START_TOLERANCE_MS
from ..job_log import clock
from . import frames, roll_rule
from .cards import RETRY_SCALE
from .detector_ends import LOOK_BACK_TIMEOUT_S, next_step_start, not_seen, picture_end_s, small_text, step_rows
from .detector_reads import CreditsTextResult
from .textdet_helper import TextDetShuttingDownError, TextDetUnavailableError

if TYPE_CHECKING:
    pass


# An episode whose tail gave no roll is read again around the online sources' credits start
# (:func:`read_at_online_start`): from this long before it (the story the roll rule needs before a run, the agreement
# tolerance and some slack) to this long after it (enough of the roll for a run), at this many frames a second.
ONLINE_READ_SLACK_S = 5.0
ONLINE_READ_BEFORE_S = roll_rule.STORY_BEFORE_RUN_S + CREDITS_START_TOLERANCE_MS / 1000.0 + ONLINE_READ_SLACK_S
ONLINE_READ_AFTER_S = 80.0
ONLINE_READ_FPS = 2
# ... and whose roll starts on a frame this dense (``roll_rule.start_on_dense_text``): a dark credit frame, or a lit one
# with this many boxes, twice the 3 a lit credit frame needs. Swept at 4, 5, 6 and 8 over a set of real rolls: 4 and 5
# leave a start on court footage whose small print boxes four and five a frame, 68 s early; 6 and 8 give every file the
# same verdict, but 8 starts one 241 s later.
DENSE_BOXES = 6
REFINING_PHASE = "Refining the credits start…"
REFINING_END_PHASE = "Finding where the credits end…"
# Shown while an episode with no roll in its keyframes is read again around the online sources' credits start.
ONLINE_READING_PHASE = "Reading the credits at the time online sources give…"


def read_at_online_start(
    path: str,
    online_start_s: float,
    duration_ms: int,
    decode: dict[str, Any],
    thinning: frames.KeyframeThinning,
    show: Callable[[str], None],
) -> CreditsTextResult | None:
    """Read an episode's tail once more around the credits start the online sources give, at ``ONLINE_READ_FPS``.

    Some rolls hold too few keyframes for a run (a short roll, a long GOP), so the keyframe reading finds nothing even
    though the online sources and the frames agree on the start. Around that start the frames are read at 2 a second
    with the same roll rule, refine and card steps, from ``ONLINE_READ_BEFORE_S`` before it (the story a run needs) to
    ``ONLINE_READ_AFTER_S`` after it (enough of the roll for a run). The answer counts only when it starts within the
    decision's own agreement tolerance of the online start, so the decision reads it with the online answer it was
    found at: the frames have to hold a roll there, the online answer says where to look. The 640x360 reading after an
    answer's end (:func:`the_roll`) isn't done: a later roll in the window is no start near the online one. An end is
    only kept with a scene read after it inside the window (:func:`read_credits`).

    A GPU failure, a read that stalled or the app stopping is the file's, as in the keyframe reading; a GPU that read no
    frames in the window adds nothing to the keyframe reading, which did read the file. A timeout, or a decode or text
    detection that fails otherwise, keeps the "nothing found" the keyframe reading gave, as a failed 640x360 reading
    does: the file is read at this online start once, and a decode that every frame of the window makes slower than
    the keyframe reading isn't repeated each day.

    Args:
        path: The media file (read only).
        online_start_s: One of the online sources' credits starts (:func:`online_credits_starts_ms`).
        duration_ms: The file's duration.
        decode: The keyframe reading's decode arguments.
        thinning: The keyframe reading's thinning (unused at a fixed frame rate, passed through).
        show: Shows the step on the worker row.

    Returns:
        The answer, or None when the frames there hold no roll starting near the online start.
    """
    window_start_s = max(0.0, online_start_s - ONLINE_READ_BEFORE_S)
    window_end_s = min(duration_ms / 1000.0, online_start_s + ONLINE_READ_AFTER_S)
    tolerance_s = CREDITS_START_TOLERANCE_MS / 1000.0
    name = os.path.basename(path)
    show(ONLINE_READING_PHASE)
    read = functools.partial(read_credits, path, duration_ms=duration_ms, tail_start=window_start_s, decode=decode,
                             thinning=thinning, earliest_start_s=online_start_s - tolerance_s, show=show,
                             sample_fps=ONLINE_READ_FPS, window_end_s=window_end_s)  # fmt: skip
    try:
        found = the_roll(path, read, after_end=False)
    except frames.GpuReadNothingError as exc:
        logger.warning("No credits read in {} at the online start: the GPU read no frames there: {}", name, exc)
        return None
    except (frames.GpuDecodeError, frames.ReadStalledError, TextDetShuttingDownError):
        raise
    except (frames.FrameDecodeError, TextDetUnavailableError) as exc:
        logger.warning('Stored "nothing found" for the credits of {}: reading them at the online start failed: {}',
                       name, exc)  # fmt: skip
        return None
    if found.start_s is None or abs(found.start_s - online_start_s) > tolerance_s:
        logger.info("No credits in {} at the online start {}", name, clock(int(online_start_s * 1000)))
        return None
    logger.info(
        "Credits of {} found at {}, at the online start {}",
        name,
        clock(int(found.start_s * 1000)),
        clock(int(online_start_s * 1000)),
    )
    return found


def the_roll(path: str, read: Callable[..., CreditsTextResult], *, after_end: bool = True) -> CreditsTextResult:
    """:func:`find_credits`' two readings, 320x180 and then 640x360, and which one's answer is kept. Without
    ``after_end`` a 320x180 answer is kept as it is, its end or not (the 640x360 reading looks for a roll after it)."""
    seen: list[roll_rule.Row] = []
    found = read(scale=1, seen=(), decoded=seen)
    # An answer from a short run at the file's end still has the larger reading look: it may be a card after a roll the
    # 320x180 reading missed (an anime's next-episode card, say), which the 640x360 reading finds.
    short = found.start_s is not None and roll_rule.short_end_run_only(found.key_rows)
    if not found.key_rows or (found.start_s is not None and not short and (found.end_s is None or not after_end)):
        return found
    found = found.through(Step.LARGER_FRAMES)
    after = {}
    if found.end_s is not None and not short:
        after = {"from_s": found.end_s, "rows_before": [row for row in found.key_rows if row[0] < found.end_s]}
    try:
        larger = read(scale=RETRY_SCALE, seen=seen, decoded=None, **after)
    except (frames.GpuDecodeError, TextDetShuttingDownError):
        # The CPU reads both sizes again (the detector's own reading after one that read no frames, the worker's rerun
        # after any other failure); the app stopping mid-read (worker threads are daemons, so the pool closes under
        # them) is no answer, as it is at 320x180, not a "nothing found" kept for good.
        raise
    except (frames.FrameDecodeError, TextDetUnavailableError) as exc:
        if found.start_s is not None:
            # An answer read after its end keeps that answer: it was found, and a larger reading that can't finish
            # there is no reason to lose it or to read the file again every day.
            logger.warning("Kept the 320x180 answer for the credits of {}: reading the rest of its file at 640x360 "
                           "failed: {}", os.path.basename(path), exc)  # fmt: skip
            return found
        if isinstance(exc, frames.DecodeTimeoutError):
            # A tail with no answer times out like one at 320x180, the look-back's shared deadline included: a
            # mount that stalled between the readings, or a larger reading slow on this host, is no answer, and the
            # file is asked again in a day rather than kept as "nothing found" for good.
            raise
        # The 320x180 reading of the same tail has just completed, so the larger reading failed on its own account (a
        # decode that can't be read, a text detection helper that died); raised, both readings would run and fail
        # again every day. The trade-off: a CPU helper that dies of something passing (the OOM killer) stores
        # "nothing found", and the file is next read when it changes or on a forced re-detect.
        logger.warning('Stored "nothing found" for the credits of {}: reading its tail at 640x360 failed: {}',
                       os.path.basename(path), exc)  # fmt: skip
        return found
    if larger.start_s is None or (not short and found.end_s is not None and larger.start_s < found.end_s):
        # Its start walked back (1 fps rows) into the answer's own stretch: the scene the answer ended on is not where
        # the larger reading's run begins, so it is no roll after that scene (OMG 2 (2023): 90 s later still, and late).
        return found
    return larger.through(*(found.steps or ()))


def read_credits(
    path: str,
    *,
    duration_ms: int,
    tail_start: float,
    decode: dict[str, Any],
    thinning: frames.KeyframeThinning,
    earliest_start_s: float | None,
    show: Callable[[str], None],
    scale: int,
    seen: Sequence[roll_rule.Row],
    decoded: list[roll_rule.Row] | None,
    sample_fps: int | None = None,
    window_end_s: float | None = None,
    from_s: float | None = None,
    rows_before: Sequence[roll_rule.Row] = (),
) -> CreditsTextResult:
    """One reading of the ending at ``scale`` times 320x180: the tail and the steps before it, the roll rule, and the
    refine windows of its answer, every decode at that scale (:func:`find_credits` has the rest). With ``from_s``, only
    the keyframes from there to the end are read, after ``rows_before`` (another reading's keyframes before it).

    In the larger reading every row -- keyframes and 1 fps alike -- is read without the boxes taller than small text
    makes that the 320x180 reading didn't box in the same keyframe (:func:`small_text`), right as it is decoded: they
    are not text. ``seen`` is every keyframe row the 320x180 reading decoded, when this is the larger one. The text it
    boxed is left out wherever the roll rule finds the runs or reads a frame's own text (:func:`not_seen`), the join
    before the tail included -- except, after ``from_s``, on a keyframe that also holds text only the larger frame
    boxes, which is read whole; the overlays and ``roll_rule.text_all_through`` read the rows as decoded, as they do at
    320x180. The larger reading's roll starts on dense text (``roll_rule.start_on_dense_text``). ``decoded``, when
    given, collects every keyframe row this reading decodes, joined or not.

    With ``sample_fps`` (:func:`read_at_online_start`) the "keyframe" rows are every frame at that rate instead, none
    of them past ``window_end_s``, and an end is looked for only when more than 30 s of those rows follow the roll.
    """
    decode = {**decode, "scale": scale}
    cancel_check = decode["cancel_check"]
    freeze: Freeze = decode["pause_check"]
    seen_boxes = {row[0]: roll_rule.boxes_of(row) for row in seen}
    # After a 320x180 answer's end, a keyframe holding text only the larger frame boxes is read whole: a roll that
    # reading half boxed (as blocks, a frame short of a 15 s run) is that text too (I Survived a Serial Killer S01E04:
    # left out, the roll kept too few boxes for a run and story captions stayed the answer, 92 s early). A keyframe
    # whose text it boxed all of -- an epilogue card on black after the answer's end -- still has none, or the 24 s
    # join glues the card onto the roll (Accused (2020) S04E05, S07E02: 25.5 and 17.5 s early read whole). A tail
    # without an answer keeps the rule it was measured with: read whole there too, no wrong answer is fixed and five
    # move, one from no answer to 20 s before its chapter.
    read_whole = from_s is not None

    def decode_rows(*, keyframes_only: bool, **window: Any) -> list[roll_rule.Row]:
        rows = frames.decode_rows(path, **decode, keyframes_only=keyframes_only, **window)
        if scale == 1:
            return rows
        # 1 fps frames aren't matched to the 320x180 keyframes: one landing on a keyframe's time would keep a tall box
        # its neighbours drop.
        return small_text(rows, seen_boxes if keyframes_only else {})

    def keyframes(start_s: float, length_s: float | None, timeout_s: float | None = None) -> list[roll_rule.Row]:
        limit = {} if timeout_s is None else {"timeout_s": timeout_s}
        if sample_fps is None:
            rows = decode_rows(
                start_s=start_s, length_s=length_s, keyframes_only=True, fps=None,
                keep_every=thinning.keep_every, drop_non_key=thinning.drop_non_key, **limit,
            )  # fmt: skip
        else:
            if window_end_s is not None:
                bounded = max(0.0, window_end_s - start_s)
                length_s = bounded if length_s is None else min(length_s, bounded)
            if length_s is not None and length_s <= 0.0:
                return []
            rows = decode_rows(
                start_s=start_s, length_s=length_s, keyframes_only=False,
                fps=sample_fps, keep_every=None, drop_non_key=False, **limit,
            )  # fmt: skip
        if decoded is not None:
            decoded.extend(rows)
        return rows

    if from_s is None:
        key_rows = keyframes(tail_start, None)
    else:
        # A stride keeps one packet in so many counted from the seek, so read from the answer's end it would keep
        # others than the 320x180 reading did, and none of their text would be matched to it (not_seen, small_text):
        # a strided pass seeks where the tail's did and drops what comes before the end. A keyframe pass decodes the
        # same keyframes from any seek.
        seek_s = tail_start if thinning.keep_every else from_s
        key_rows = [*rows_before, *(row for row in keyframes(seek_s, None) if row[0] >= from_s)]
    # Text that never moves off one spot across the story is a channel or score bug, a ticker or a timecode, not
    # credits, so everything that reads a frame's own text reads the rows without it: which of the run's frames are
    # credit frames, the anchor's spacing, and the band steps' own bands and cadences.
    # Which run is the last one is still read from the rows with their overlays, and so is the share
    # text_all_through counts: that step is what catches a file whose overlay this one doesn't find, and counting the
    # overlay out would take its answer away. The larger reading finds its runs as well as a frame's own text without
    # the text the 320x180 reading boxed (new_text): that text held no roll there, and counted again, the words of a
    # lower third that box apart at 640x360 make a run over lit story (A Season to Remember (2024), decoded on the CPU:
    # 347 s early, published at Medium). The overlays and text_all_through still read that text: gathered from rows
    # without it, a bug boxed at both sizes would have no sightings and stay in the 1 fps rows.
    overlays = roll_rule.overlay_boxes(key_rows)

    def new_text(rows: Sequence[roll_rule.Row]) -> list[roll_rule.Row]:
        return not_seen(rows, seen_boxes, read_whole=read_whole)

    def own_text(rows: Sequence[roll_rule.Row]) -> list[roll_rule.Row]:
        return roll_rule.without_overlays(new_text(rows), overlays)

    rule_rows = own_text(key_rows)
    # At 640x360 a keyframe blank in new_text may hold text the 320x180 reading boxed: no black to read there.
    black_reads = scale == 1
    coarse = roll_rule.coarse_start(new_text(key_rows), without=rule_rows, black_reads=black_reads)
    # Everything that reads the *runs* rather than one run's frames reads the rows the runs were found on:
    # opens_on_the_run and joined_before both find the runs again, and they have to find the run coarse came from. The
    # tail's overlays carry over to the joined rows and are not gathered again from them: a roll that began before the
    # tail is exactly the shape that must not be read as its own overlay. A real bug excludes itself from the tail's own
    # overlays on this branch -- opens_on_the_run only says yes when every row before the run *in decode order* is dark,
    # and a dark row a bug is boxed on is a credit frame, which dark frames then merge into the run. What is left is a
    # shape nothing measured has: four or more keyframes emitted after the whole chosen run yet timestamped before its
    # earliest frame, since overlay_boxes takes its story by time while that check reads decode order (the reordering
    # measured on the 80 is 10-21 s, and this branch's story is under 30 s all told).
    if coarse is not None and tail_start > 0 and roll_rule.opens_on_the_run(new_text(key_rows), coarse):
        deadline = freeze.clock() + LOOK_BACK_TIMEOUT_S
        # The first step reads what it always has, even where the whole of it lies before the earliest start the
        # decision keeps (a movie on Automatic): narrowed to that bound, or to 30 s before it, it turns stored answers
        # into none -- ones the decision refuses anyway, but answers that were found.
        before_start = max(0.0, tail_start - roll_rule.READ_BEFORE_TAIL_S)
        before_rows = keyframes(before_start, tail_start - before_start)
        joins = (
            roll_rule.joined_before(
                new_text(before_rows), new_text(key_rows), overlays=overlays, black_reads=black_reads
            )
            is not None
        )
        joined = roll_rule.rows_before(before_rows, key_rows) if joins else None
        while joined is not None:
            key_rows = joined
            rule_rows = own_text(key_rows)
            coarse = roll_rule.coarse_start(new_text(key_rows), without=rule_rows, black_reads=black_reads)
            # Stopping with too little story before the run leaves it to text_all_through, which answers nothing.
            if coarse is None or not roll_rule.too_little_story(key_rows, coarse):
                break
            next_start = next_step_start(before_start, earliest_start_s)
            if next_start is None:
                break
            read_from, before_start = before_start, next_start
            before_rows = step_rows(keyframes, before_start, read_from, deadline, cancel_check, os.path.basename(path),
                                     now=freeze.clock)  # fmt: skip
            # The run crossed the tail's edge at the first step, so a later step is kept whatever it holds: more of the
            # roll moves the start back, and story is what the start needs before it.
            joined = roll_rule.rows_before(before_rows, key_rows)
    run_rows = tuple(new_text(key_rows)) if scale > 1 else ()
    if coarse is not None and scale > 1:
        shown = roll_rule.without_overlays(key_rows, overlays)
        coarse = roll_rule.start_on_dense_text(rule_rows, coarse, run_rows, shown, dense_boxes=DENSE_BOXES)

    def read_1fps(start_s: float, length_s: float) -> list[roll_rule.Row]:
        return decode_rows(start_s=start_s, length_s=length_s, keyframes_only=False, fps=1)

    refined = roll_rule.credits_start(
        key_rows, rule_rows, coarse, overlays, read_1fps, on_refine=lambda: show(REFINING_PHASE)
    )
    if coarse is None or refined is None:
        return CreditsTextResult(None, None, tuple(key_rows), (), (), overlays, scale, run_rows)
    start_s, fine_rows = refined
    duration_s = duration_ms / 1000.0 if window_end_s is not None else picture_end_s(key_rows, duration_ms / 1000.0)
    last_keyframe = roll_rule.coarse_end_s(rule_rows, coarse)
    # A reading that stops at ``window_end_s`` saw a scene after the roll only when one fits before it: past it the
    # roll may go on to the end of the file.
    if not roll_rule.keeps_a_scene_after(last_keyframe, duration_s if window_end_s is None else window_end_s):
        return CreditsTextResult(start_s, None, tuple(key_rows), tuple(fine_rows), (), overlays, scale, run_rows)
    show(REFINING_END_PHASE)
    # From where the end's walk starts to where the latest credit keyframe's walk may reach: credits_end decides
    # whether there is an end from the latest one, then where it is from end_keyframe_s (the same keyframe unless the
    # end steps back over scene text; then at most 24 s earlier, the join's reach).
    end_start = max(0.0, roll_rule.end_keyframe_s(rule_rows, coarse) - roll_rule.REFINE_END_BEFORE_S)  # as fine_start
    end_length = last_keyframe + roll_rule.REFINE_END_AFTER_S - end_start
    end_rows = decode_rows(start_s=end_start, length_s=end_length, keyframes_only=False, fps=1)
    end_s = roll_rule.credits_end(rule_rows, coarse, roll_rule.without_overlays(end_rows, overlays), duration_s)
    return CreditsTextResult(
        start_s, end_s, tuple(key_rows), tuple(fine_rows), tuple(end_rows), overlays, scale, run_rows
    )
