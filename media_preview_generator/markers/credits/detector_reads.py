"""What one reading of a file's ending gives (its result and credits sections), how a stretch is read for words, and
the reader of single frames."""

from __future__ import annotations

import dataclasses
import math
import os
from collections.abc import Callable, Sequence
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, Any

import numpy as np
from loguru import logger

from ...subprocesses.freeze import Freeze
from ..changes import Step
from . import cards, frames, roll_rule
from .textdet_helper import TextDetUnavailableError

if TYPE_CHECKING:
    pass


# Frames read for words in each stretch of text: its first, middle and last text frame, stopping once the section is
# proven.
SECTION_READS = 3
# A longer one is read every this many seconds, at most SERVER_SECTION_MAX_READS times: one card between fades (a
# director's card between an epilogue and a dedication) shows for a few seconds.
SERVER_SECTION_STEP_S = 3.0
SERVER_SECTION_MAX_READS = 20
# An episode's edge in a file holding several (:func:`decide_model.part_edges_ms`) is read every this many seconds, at
# most EDGE_MAX_READS times: no server says where in it the staff cards are, and each shows for 2 to 4 s. Its time limit
# is EDGE_READ_S a read, never less than SERVER_SECTIONS_TIMEOUT_S (a read takes about 1 s): a long double episode's
# edge (190 s for two 31-minute episodes) needs more reads than a short one's.
EDGE_STEP_S = 2.0
EDGE_MAX_READS = 150
READING_SERVER_SECTIONS_PHASE = "Checking the server's credits sections…"
READING_EPISODE_ENDS_PHASE = "Checking where each episode ends…"
# Failures of a later step that are the whole file's, as the main reading's are: the worker's CPU rerun, a mount that
# stalled and a text detector that can't answer. A step that keeps its answer on a failed read raises these.
FILES_OWN_FAILURES = (frames.GpuDecodeError, frames.ReadStalledError, TextDetUnavailableError)


@dataclass(frozen=True)
class ReadKind:
    """How a stretch handed to the reader to check (:func:`_proven_server_sections`) is read and proven.

    Attributes:
        step_s: It is read about this often.
        max_reads: And at most this many times.
        needs_role: Only a card holding a role can prove it.
        ends_at_last_card: It ends a step past its last card; nothing else says where it ends.
        phase: The worker row's step text while it is read.
        name: What the job log calls it.
        flags_unread: Left unread, the result is flagged ``server_sections_unread``.
        recorded_as: The step saved with the answer.
    """

    step_s: float
    max_reads: int
    needs_role: bool
    ends_at_last_card: bool
    phase: str
    name: str
    flags_unread: bool
    recorded_as: Step


SERVER_SECTION = ReadKind(
    step_s=SERVER_SECTION_STEP_S,
    max_reads=SERVER_SECTION_MAX_READS,
    needs_role=False,
    ends_at_last_card=False,
    phase=READING_SERVER_SECTIONS_PHASE,
    name="the server's credits sections",
    flags_unread=True,
    recorded_as=Step.SERVER_SECTIONS,
)
# The end of an episode in a file holding several. A staff card holds a role, while signs mid-story read as cards and as
# billing; and no server says where its cards end.
EPISODE_EDGE = ReadKind(
    step_s=EDGE_STEP_S,
    max_reads=EDGE_MAX_READS,
    needs_role=True,
    ends_at_last_card=True,
    phase=READING_EPISODE_ENDS_PHASE,
    name="the episode endings",
    flags_unread=False,
    recorded_as=Step.EPISODE_ENDS,
)


@dataclass(frozen=True)
class CreditsTextResult:
    """What one file's ending gave.

    Attributes:
        start_s: The credits start, or None for no credits: no credit run in the tail, text on screen all through it
            (``roll_rule.text_all_through``) or a captioned story (``roll_rule.no_roll``), or a roll left out as story
            (:func:`find_sections`, :func:`without_scenes`).
        end_s: Where the skip ends, or None: it runs to the end of the file.
        key_rows: The tail's keyframe rows, each ``(pts, box count, luma, boxes)``.
        fine_rows: The 1 fps rows before the coarse start (empty without an answer).
        end_rows: The 1 fps rows from 1 s before ``roll_rule.end_keyframe_s`` to 20 s past the run's latest credit
            keyframe (empty unless more than 30 s follows that keyframe).
        overlays: The text that never moved (``roll_rule.overlay_boxes``), gathered from the **tail's** rows. Anything
            reading ``key_rows`` back has to be handed these rather than gather them again: on the branch that reads
            the steps before the tail, ``key_rows`` is the joined rows, and a roll that began before the tail is
            exactly the shape that must not be read as its own overlay.
        scale: The frames the answer was read at, in multiples of 320x180: 1, or ``RETRY_SCALE`` when the larger reading
            answered (the 320x180 one had no answer, or its answer ended in a scene or came from a short run at the
            file's end and the larger reading found a roll: ``key_rows`` before that end are then the 320x180
            reading's). The boxes are in 320x180 pixels either way. At ``RETRY_SCALE`` every row decoded at that size is
            as decoded less the boxes too tall for small text (:func:`small_text`), and ``key_rows`` still holds the
            text the 320x180 reading had boxed.
        run_rows: At ``RETRY_SCALE``, the keyframe rows the roll rule found the runs on: ``key_rows`` without the text
            the 320x180 reading had already boxed (:func:`not_seen`; after a 320x180 answer's end, a keyframe that also
            holds text only the larger frame boxes keeps all of its text), which can't be gathered again from
            ``key_rows`` alone; a frame's own text is these without ``overlays``. Empty at 1, where the runs are
            ``key_rows``'.
        prose_start_s: Where the roll rule started the roll when the cards there read as prose and the start moved past
            them (:func:`past_prose`); None when it didn't move.
        sections: Every credits section of the ending, word-verified (:func:`find_sections`), in time order; empty when
            nothing was read for words (no card reading, no roll, or a failed reading). ``start_s`` and ``end_s`` are
            the section holding the roll.
        server_sections_unread: The servers' credits sections handed in weren't all checked (the check ran out of
            time or its reading failed): a "nothing found" doesn't count them as read (:func:`detect_credits_text`).
        scene_start_s: Where the names of the section holding the roll began when they were shown over a scene and its
            start moved to the scene's end (:func:`without_scenes`); None when it didn't move.
        story_spans: ``(start, end)`` of each section that went because people talk behind its names until they end
            (:func:`without_scenes`): a credits chapter on one is story too (:func:`story_chapter_evidence`).
        steps: The steps the reading went through that only some files do (``changes.Step``), found something or not;
            None from a node that doesn't say.
    """

    start_s: float | None
    end_s: float | None
    key_rows: tuple[roll_rule.Row, ...]
    fine_rows: tuple[roll_rule.Row, ...]
    end_rows: tuple[roll_rule.Row, ...]
    overlays: tuple[roll_rule.Box, ...] = ()
    scale: int = 1
    run_rows: tuple[roll_rule.Row, ...] = ()
    prose_start_s: float | None = None
    sections: tuple[Section, ...] = ()
    server_sections_unread: bool = False
    scene_start_s: float | None = None
    story_spans: tuple[tuple[float, float], ...] = ()
    steps: tuple[str, ...] | None = field(default=(), compare=False)  # how it was read, no part of the answer

    def through(self, *steps: str) -> CreditsTextResult:
        """This result with ``steps`` among the ones it went through."""
        return dataclasses.replace(self, steps=tuple(sorted({*(self.steps or ()), *steps})))


@dataclass(frozen=True)
class Section:
    """One credits section: a stretch of credit cards (and the roll), between scenes.

    Attributes:
        start_s: Its first credit card.
        end_s: Where it ends, or None: it runs to the end of the file.
        words: Up to ``SECTION_WORDS`` roles or names read on its cards (the job log says what proved it); empty for
            the section holding the roll when its cards read no words (the roll is kept anyway).
    """

    start_s: float
    end_s: float | None
    words: tuple[str, ...] = ()


class StepReader:
    """The words on single frames, for one step of the reading with a time limit of its own.

    The limit is left out of the clock while paused, and every card read and decode of the step shares it.
    """

    def __init__(
        self,
        path: str,
        *,
        decode: dict[str, Any],
        read_text: Callable[[np.ndarray], list[list[str]]],
        show: Callable[[str], None],
        phase: str,
        step: str,
        limit_s: float,
        blank_where_no_frame: bool = False,
    ) -> None:
        """Start the step's clock.

        Args:
            path: The media file.
            decode: :func:`find_credits`' decode arguments.
            read_text: The words on luma planes.
            show: Shows the step on the worker row.
            phase: The step text shown before each read.
            step: What the timeout message says ran out of time ("finding the credits sections").
            limit_s: The step's time limit.
            blank_where_no_frame: A frame the GPU gives none at (past the last frame) reads as no text, so one seek
                past the end can't send the whole file to the CPU (:func:`past_prose` reruns it there on purpose).
        """
        self._path = path
        self._name = os.path.basename(path)
        self._reading = reading_args(decode)
        self._read_text = read_text
        self._show = show
        self._phase = phase
        self._step = step
        self._limit_s = limit_s
        self._blank_where_no_frame = blank_where_no_frame
        self._freeze = Freeze.of(decode["pause_check"])
        self._deadline = self._freeze.clock() + limit_s

    def time_left(self) -> float:
        """What is left of the step's time limit.

        Raises:
            frames.DecodeTimeoutError: None is.
        """
        left_s = self._deadline - self._freeze.clock()
        if left_s <= 0:
            raise frames.DecodeTimeoutError(f"{self._step} of {self._name} ran past {self._limit_s:g} s")
        return left_s

    def read(self, at_s: float) -> list[str]:
        """The words on the frame at ``at_s``.

        Raises:
            frames.DecodeTimeoutError: The step's time ran out before or during the read.
            frames.FrameDecodeError, TextDetUnavailableError, ...: As :func:`frames.read_text_at`.
        """
        left_s = self.time_left()
        self._show(self._phase)
        try:
            lines = frames.read_text_at(self._path, at_s=at_s, scale=cards.READ_SCALE, read_text=self._read_text,
                                        timeout_s=left_s, **self._reading)  # fmt: skip
        except frames.GpuReadNothingError:
            if not self._blank_where_no_frame:
                raise
            lines = []
        logger.debug("{}: the frame at {:.1f} s reads {}", self._name, at_s, lines)
        return lines


def section_holding(sections: Sequence[Section], at_s: float) -> Section | None:
    """The section covering ``at_s``, or None."""
    return next((s for s in sections if s.start_s <= at_s < (math.inf if s.end_s is None else s.end_s)), None)


def reading_args(decode: dict[str, Any]) -> dict[str, Any]:
    """The arguments of a decode that :func:`frames.read_text_at` takes too."""
    keys = ("ffmpeg", "gpu", "gpu_device_path", "cancel_check", "start_time_s", "download_format", "pause_check",
            "ffmpeg_threads", "progress_callback")  # fmt: skip
    return {key: decode[key] for key in keys}


def read_picks(times: Sequence[float], reads: int = SECTION_READS) -> list[float]:
    """``reads`` of a stretch's text frame times spread from its first to its last (the first, middle and last for
    ``SECTION_READS``), each once."""
    if len(times) <= reads:
        return list(times)
    last = len(times) - 1
    return sorted({times[round(last * k / (reads - 1))] for k in range(reads)})
