"""The credit text detector: keyframes of the tail → rule J → one frame a second just before its start (and around its
end when a scene follows the roll) → one credits candidate from ``credits_text``. The pipeline registers it as a local
detector that runs on a worker whenever it decodes (:func:`credits_text_needs_worker`).

The rows the result carries are the ones that were decoded. Rule J reads the chosen run without the text that sits in
one place right across the story (``rule_j.overlay_boxes``), and the 1 fps refine and end rows the same way -- which is
also what keeps its band steps (``rule_j.same_roll``, ``rule_j.reach_back``) from walking a start back over story
keyframes whose only box is a channel bug.
"""

from __future__ import annotations

import dataclasses
import functools
import math
import os
from collections.abc import Callable, Sequence
from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING, Any, NamedTuple, cast

import numpy as np
from loguru import logger

from ...media_length import is_cut_short
from ...shutdown import is_shutting_down
from ...voice import analyze as voice_analyze
from ...voice.analyze import VoiceCancelled, VoiceError, VoiceNoDecoder
from ...voice.tracks import language_key
from ..decide import (
    CREDITS_START_TOLERANCE_MS,
    chapter_hint,
    chapter_over_story,
    credits_chapter_start_ms,
    credits_limits_ms,
    earliest_credits_start_ms,
    episode_parts,
    part_edges_ms,
    timed_on_any_release,
)
from ..freeze import Freeze
from ..job_log import clock
from ..models import ONLINE_SOURCES, SERVER_SOURCES, Candidate, FileIdentity, MarkerType, Source
from ..probe import AudioStream, ProbeError, ProbeStalledError, audio_streams, ffprobe_path_for
from ..progress import WorkerProgress
from ..speed import online_time_scale
from . import cards, credit_words, final_scene, frames, rule_j
from .cards import RETRY_SCALE
from .textdet_helper import TextDetCancelledError, TextDetShuttingDownError, TextDetUnavailableError, get_textdet_pool

if TYPE_CHECKING:
    from ..pipeline import DetectorAnswer, LocalDetectorSpec, PipelineContext
    from ..store import FileRecord

# Stored with every answer. Bump it when rule J, the tail lengths, the frame format or the model change: stored answers
# of another version are asked again, even for decided types. What the current rules do that older ones didn't:
# - rule J reads where a frame's text is, so text fixed in one place across the story (a channel or score bug, a
#   ticker, a burnt-in timecode) doesn't count as text inside the credit run, and a roll the 24 s join split is put
#   back together from the band its text keeps to;
# - every decode path scales frames the same way (the whole decoded frame, downloaded from the GPU when it was decoded
#   there, to 320x180 by the nearest pixel, ``frames._scale_filter``), because each vendor's own scaler blurred text a
#   few pixels tall differently; a tail with no answer at 320x180 is read again at 640x360 (``RETRY_SCALE``);
# - at 640x360 a keyframe is read whole when it holds text only that frame boxes, and a roll starts on dense text or
#   the text it runs into without a break (``rule_j.start_on_dense_text``);
# - the 1 fps refine walks back over a roll's first cards that read one or two boxes on a lit frame, in the roll's
#   band, and never starts from a caption cut off from the coarse start (``rule_j.refine_start``); a file with a
#   credits chapter is read against it (``rule_j.chapter_moves_to``, ``decide.chapter_hint``);
# - the anchor keeps a card on black that only black separates from the next card (``rule_j._anchored``), and a 1 fps
#   walk that reaches its window's floor reads one 24 s join further back (``rule_j.refine_reaches_floor``);
# - the card the start lands on is read, and a start on prose cards on black (an epilogue's sentences) moves on to the
#   first card after them that isn't prose (``cards``, :func:`_past_prose`, :func:`chapter_origin`);
# - a run whose story carries text on most keyframes and that holds more than one join of text-free lit keyframes is
#   the story's captions, not a roll (``rule_j.captions_all_through``).
# Reading on before the tail step by step while the run still starts too close to the first row read is not a version:
# no answer that was found moves. A "nothing found" stored before it is asked again once instead, and only where a
# step after the first can be read (:func:`credits_text_due`).
# Version 10 answers with every credits section, not only the roll (:func:`_sections`): the part of the tail before the
# roll is read at ``SECTION_FPS``, stretches of text split by scenes (``rule_j.stretches``) are read for credit words
# (``credit_words``), and each stretch a role over a name, or two credit cards, proves is a section starting at its
# first credit card. Every file whose answer is not locked is read once more at version 10, whoever decided it.
# Version 11 joins sections whose gap reads as more credits (:func:`_bridged`: small or faint credits the 320x180 decode
# misses) and reads a card of mostly names as a credit card (``cards.ROLL_NAME_LINES``); every file is read once more.
# Version 12 reads the end of each episode of a file holding several (:func:`decide.episode_parts`). It also covers
# the reader changes made at version 11 without a bump: credit cards in more languages and between bullets, a roll
# followed past where the 320x180 decode lost it, a start at the file's own title card. Every file is read once more.
# Version 13 reads a long double episode's edges every 2 s, and keeps a roll found only as a short run at the file's
# end only where its words prove credits; every file is read once more.
# Version 14 counts names listed between commas, in lower case, and parts beside actors in capitals, matches a role
# read without its spaces or with a small kana read full size, and walks every section's start back over the cards
# that open it; every file is read once more.
# Version 15 starts an episode's last credits after the scene its first names are shown over, while people still talk or
# the place from before the names goes on (:func:`_without_scenes`).
# Version 16 leaves an episode's credits out where people talk behind the names until they end, or where the text is
# the story's own (:func:`_prove_roll`, :func:`_all_in_latin_letters`), and no longer takes a dark scene for black
# cards.
# Version 17 no longer takes a night scene for black cards either when all of it lies just above black.
CREDITS_TEXT_VERSION = 17
# A stored answer's version is CREDITS_TEXT_VERSION for Automatic and CREDITS_TEXT_VERSION + window seconds * this
# for a window the user chose; a version bump reads every file again. The smallest window
# (300 s) gives 300,000 plus the version, so a chosen window's version never equals Automatic's, and another window's
# answer is asked again.
_WINDOW_VERSION_STEP = 1000
# Stored with every answer as what it was based on (``detector_runs``). An answer without it was read when the look-back
# stopped after one step (:func:`credits_text_due`).
LOOK_BACK_BASIS = "steps back to the earliest kept start"
# The first step before the tail keeps the one decode's time limit it always had, counted from its start, and every
# later step gets what is left of it, so a reading's worst case stays what it was (a file with no answer at 320x180
# has two readings, :func:`find_credits`). Every later step that would start past
# it, or runs past it, is a timeout like any decode's: the file is asked again the next day. Time paused
# (:class:`..freeze.Freeze`) doesn't count, as it doesn't for one decode's own limit.
LOOK_BACK_TIMEOUT_S = frames.DECODE_TIMEOUT_S
# An episode whose tail gave no roll is read again around the online sources' credits start
# (:func:`_read_at_online_start`): from this long before it (30 s of story for rule J, the 10 s agreement tolerance,
# 5 s of slack) to this long after it (enough of the roll for a run), at this many frames a second.
ONLINE_READ_BEFORE_S = 45.0
ONLINE_READ_AFTER_S = 80.0
ONLINE_READ_FPS = 2
# In the 640x360 reading (``cards.RETRY_SCALE``) a box more than this many pixels tall (in 320x180 pixels) is not the
# small text that reading is for, and is dropped unless the 320x180 reading boxed it too (a keyframe's logo or title,
# text either way): small text makes boxes 4-11 px tall there (2,054 of the 2,084 boxes only the larger frame found on
# 18 real rolls; 20 more are 12-15 px), while at 640x360 the model also boxes dark footage -- blobs up to the frame's
# height -- which on a dark frame (one box makes a credit frame) join into runs. Measured on the files the larger
# reading answered: 11 px loses a real roll, 19 px lets a making-of's blobs back in as a run 336 s before its credits,
# 15 px has neither.
SMALL_TEXT_MAX_HEIGHT_PX = 15
# ... and whose roll starts on a frame this dense (``rule_j.start_on_dense_text``): a dark credit frame, or a lit one
# with this many boxes, twice the 3 a lit credit frame needs. Swept at 4, 5, 6 and 8 over a set of real rolls: 4 and 5
# leave a start on court footage whose small print boxes four and five a frame, 68 s early; 6 and 8 give every file the
# same verdict, but 8 starts one 241 s later.
DENSE_BOXES = rule_j.RULE_J.dense * RETRY_SCALE
# A scene (lit frames without text) of this many seconds splits one credits section from the next (a mid-credits
# scene); a shorter one is a cut inside the same cards. Dev-tuned.
SCENE_MIN_S = 12.0
# Frames read for words in each stretch of text: its first, middle and last text frame, stopping once the section is
# proven.
SECTION_READS = 3
# An episode's roll no word proves in SECTION_READS frames, with a scene after it, is read this many times: the first,
# middle and last frame of real credits are often a legal line or a logo, while signs, captions and a scoreboard in
# the story prove nothing however often they are read.
SECTION_ROLL_READS = 10
# ... and is story when everyday words are read on at least this share of them. Credits in a script the reader can't
# read show next to none, and stay.
SIGNS_SHARE = 0.5
# ... unless this many of them are cards of names, each naming other people: a cast list without a role on it.
SECTION_NAME_CARDS = 3
# A stretch without one card of a role over a name is still a section when this many different credit cards were read.
SECTION_CREDIT_CARDS = 2
# The part of the tail before the roll is read at this many frames a second (Plex's rate), because keyframes can lie
# 10 s apart and miss a short run of cards.
SECTION_FPS = 0.5
# The dense read never reaches back further than this before the roll: a roll with a long film's tail before it would
# otherwise decode the whole tail at ``SECTION_FPS``.
SECTION_DENSE_MAX_S = 600.0
# The whole sections step (the dense decode, every card read and every refine) shares this one time limit, left out of
# the clock while paused like the look-back's. When it runs out the roll's answer stands without its sections.
SECTIONS_TIMEOUT_S = 240.0
# At most this many stretches are read for words, the ones nearest the roll's.
SECTION_MAX_STRETCHES = 6
# Words kept per section for the job log.
SECTION_WORDS = 3
# The roll's start may sit this much after its stretch's first text frame (the fade in before it).
ROLL_LEAD_S = 5.0
# The frames between two sections are read every this many seconds, at most BRIDGE_MAX_READS of them (gaps longer than
# that stay): the 320x180 decode that split them misses small or faint credits (a roll beside bloopers, names over a
# textured background), which the larger read sees. A mid-credits scene shows no text on a read, so it stays a gap.
BRIDGE_STEP_S = 12.0
BRIDGE_MAX_READS = 24
# How far back a credits section's start looks for the cards that open it (:func:`_from_cards_before`): 12 s.
TITLE_BEFORE_STEP_S = 1.5
TITLE_BEFORE_READS = 8
# A server's credits section the reader's sections don't cover is read at this many frames, spread across it, and kept
# when their words prove it (:func:`_proven_server_sections`); every read shares one time limit.
SERVER_SECTION_READS = 5
# A part of a server's section shorter than this isn't read: a fade's tail beside one of the answer's sections.
SERVER_PART_MIN_S = 5.0
# A longer one is read every this many seconds, at most SERVER_SECTION_MAX_READS times: one card between fades (a
# director's card between an epilogue and a dedication) shows for a few seconds.
SERVER_SECTION_STEP_S = 3.0
SERVER_SECTION_MAX_READS = 20
# An episode's edge in a file holding several (:func:`decide.part_edges_ms`) is read every this many seconds, at most
# EDGE_MAX_READS times: no server says where in it the staff cards are, and each shows for 2 to 4 s. Its time limit is
# EDGE_READ_S a read, never less than SERVER_SECTIONS_TIMEOUT_S (a read takes about 1 s): a long double episode's edge
# (190 s for two 31-minute episodes) needs more reads than a short one's.
EDGE_STEP_S = 2.0
EDGE_MAX_READS = 150
EDGE_READ_S = 1.5
# A proven server section starts at its first credit card: the frames between the server's start and the first card
# read are halved this many times to find it.
SERVER_START_HALVINGS = 3
# A part of a server's section starting this close to the end of one of the answer's sections goes on from it: it joins
# it when most of its frames read as credit cards, proven or not.
JOIN_GAP_S = 1.0
# Plex reads the last tenth of a file for credits; Automatic never reads less than that on a long file.
TAIL_FRACTION = 0.10
SERVER_SECTIONS_TIMEOUT_S = 60.0
# How far past the credits start the end of a scene under the names is looked for, and the time limit of that step.
FINAL_SCENE_TIMEOUT_S = 120.0
READING_SERVER_SECTIONS_PHASE = "Checking the server's credits sections…"
READING_EPISODE_ENDS_PHASE = "Checking where each episode ends…"
READING_PHASE = "Reading the credits…"
READING_SECTIONS_PHASE = "Finding the credits sections…"
REFINING_PHASE = "Refining the credits start…"
REFINING_END_PHASE = "Finding where the credits end…"
CHECKING_SCENE_PHASE = "Checking whether a scene is still playing…"
READING_CARD_PHASE = "Reading the card the credits start on…"
# The first card read has to start within this of the start's own text: two 1 fps decodes sample up to a second apart,
# and a card fading in can box a second later.
LANDS_ON_S = 2.0
# Shown while the CPU reads again a tail the GPU read no frames from (and how the job log tells that reading apart).
CPU_RECHECK_PHASE = "The GPU read no frames there; reading the credits on the CPU…"
# Shown while an episode with no roll in its keyframes is read again around the online sources' credits start.
ONLINE_READING_PHASE = "Reading the credits at the time online sources give…"
# A file whose decode timed out isn't decoded again for this long unless it changes or the run is forced.
TIMEOUT_RETRY = timedelta(days=1)
_GIVES_UP = "credits_text_gives_up"
# Failures of a later step that are the whole file's, as the main reading's are: the worker's CPU rerun, a mount that
# stalled and a text detector that can't answer. A step that keeps its answer on a failed read raises these.
_FILES_OWN_FAILURES = (frames.GpuDecodeError, frames.ReadStalledError, TextDetUnavailableError)
# Why a file's credit text can't be read when its tail gave no frame on the CPU because its video stops before the tail
# (a download or copy cut short: 105 MB of a 42-minute remux). Kept as the file's detector
# failure: it isn't read again until it changes (a new download) or a forced re-detect (:func:`_gives_up`).
CUT_SHORT = "the file ends before its stated length"
# The failure kept for a file others decided when the read that only checks it timed out or stalled, followed by the
# version it was read at: not asked again until the version changes or the file does (``credits_text_failed_here``).
CHECK_GAVE_UP = "reading it to check the decided credits ran out of time; read at version "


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
    """

    step_s: float
    max_reads: int
    needs_role: bool
    ends_at_last_card: bool
    phase: str
    name: str
    flags_unread: bool


SERVER_SECTION = ReadKind(
    step_s=SERVER_SECTION_STEP_S,
    max_reads=SERVER_SECTION_MAX_READS,
    needs_role=False,
    ends_at_last_card=False,
    phase=READING_SERVER_SECTIONS_PHASE,
    name="the server's credits sections",
    flags_unread=True,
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
)


@dataclass(frozen=True)
class CreditsTextResult:
    """What one file's ending gave.

    Attributes:
        start_s: The credits start, or None when the tail holds no credit run or its text is on screen all through the
            tail (``rule_j.text_all_through``).
        end_s: Where the skip ends, or None: it runs to the end of the file.
        key_rows: The tail's keyframe rows, each ``(pts, box count, luma, boxes)``.
        fine_rows: The 1 fps rows before the coarse start (empty without an answer).
        end_rows: The 1 fps rows from 1 s before ``rule_j.end_keyframe_s`` to 20 s past the run's latest credit keyframe
            (empty unless more than 30 s follows that keyframe).
        overlays: The text that never moved (``rule_j.overlay_boxes``), gathered from the **tail's** rows. Anything
            reading ``key_rows`` back has to be handed these rather than gather them again: on the branch that reads
            the steps before the tail, ``key_rows`` is the joined rows, and a roll that began before the tail is
            exactly the shape that must not be read as its own overlay.
        scale: The frames the answer was read at, in multiples of 320x180: 1, or ``RETRY_SCALE`` when the larger
            reading answered (the 320x180 one had no answer, or its answer ended in a scene and the rest of the file
            held a roll: ``key_rows`` before that end are then the 320x180 reading's). The boxes are in 320x180 pixels
            either way. At ``RETRY_SCALE`` every row decoded at that size is as decoded less the boxes too tall for
            small text (:func:`_small_text`), and ``key_rows`` still holds the text the 320x180 reading had boxed.
        run_rows: At ``RETRY_SCALE``, the keyframe rows rule J found the runs on: ``key_rows`` without the text the
            320x180 reading had already boxed (:func:`_not_seen`; after a 320x180 answer's end, a keyframe that also
            holds text only the larger frame boxes keeps all of its text), which can't be gathered again from
            ``key_rows`` alone; a frame's own text is these without ``overlays``. Empty at 1, where the runs are
            ``key_rows``'.
        prose_start_s: Where rule J started the roll when the cards there read as prose and the start moved past them
            (:func:`_past_prose`); None when it didn't move.
        sections: Every credits section of the ending, word-verified (:func:`_sections`), in time order; empty when
            nothing was read for words (no card reading, no roll, or a failed reading). ``start_s`` and ``end_s`` are
            the section holding the roll.
        server_sections_unread: The servers' credits sections handed in weren't all checked (the check ran out of
            time or its reading failed): a "nothing found" doesn't count them as read (:func:`detect_credits_text`).
        scene_start_s: Where the names of the section holding the roll began when they were shown over a scene and its
            start moved to the scene's end (:func:`_without_scenes`); None when it didn't move.
        story_start_s: Where a section that went began, because people talk behind its names until they end
            (:func:`_without_scenes`): a credits chapter on it is story too (:func:`_chapter_over_story`). None for none.
        story_end_s: Where that section ended.
    """

    start_s: float | None
    end_s: float | None
    key_rows: tuple[rule_j.Row, ...]
    fine_rows: tuple[rule_j.Row, ...]
    end_rows: tuple[rule_j.Row, ...]
    overlays: tuple[rule_j.Box, ...] = ()
    scale: int = 1
    run_rows: tuple[rule_j.Row, ...] = ()
    prose_start_s: float | None = None
    sections: tuple[Section, ...] = ()
    server_sections_unread: bool = False
    scene_start_s: float | None = None
    story_start_s: float | None = None
    story_end_s: float | None = None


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


def find_credits(
    path: str,
    *,
    duration_ms: int,
    is_episode: bool,
    tail_s: float | None = None,
    ffmpeg: str,
    detect_boxes: Callable[[np.ndarray], list[tuple[rule_j.Box, ...]]],
    gpu: str | None,
    gpu_device_path: str | None,
    cancel_check: Callable[[], bool] | None = None,
    phase: Callable[[str], None] | None = None,
    earliest_start_s: float | None = None,
    pause_check: Callable[[], bool] | None = None,
    ffmpeg_threads: int | None = None,
    read_text: Callable[[np.ndarray], list[list[str]]] | None = None,
    progress_callback: WorkerProgress | None = None,
    online_starts_s: Sequence[float] = (),
    server_sections_s: Sequence[tuple[float, float | None]] = (),
    original_title: str | None = None,
) -> CreditsTextResult:
    """Decode the tail, find the roll, refine its start and, when a scene follows it, its end.

    The container's start time is probed here, once, and handed to every
    decode: the pipeline's own probe is None on the re-run path, and a stale or defaulted start time would put a
    recording's answers tens of thousands of seconds out.

    An intra-only stream (every frame a keyframe: ProRes, DNxHD, MJPEG, an all-I H.264) has its keyframe pass thinned
    before the decoder to one frame per ``frames.INTRA_ONLY_SPACING_S``, the keyframe spacing rule J was measured at;
    decoded and read for text in full it would run past the decode timeout and never answer (the tail is still read
    from disk in full). A VP9 stream's decoder ignores ``-skip_frame``, so its keyframe pass drops the packets not
    flagged as keyframes before the decoder instead (``frames.keyframe_thinning``). Nothing else is thinned: other
    files' keyframe passes and every file's 1 fps refine decodes are decoded in full.

    A roll can begin before the tail does. When the run starts under 30 s into the tail and nothing lit comes before it
    (``rule_j.opens_on_the_run``), the keyframes of the ``rule_j.READ_BEFORE_TAIL_S`` before the tail are read through
    the same keyframe pass, and rule J runs on both when the run continues into them (``rule_j.joined_before``). The
    run has then crossed the tail's edge, so while it still starts under 30 s after the first row read
    (``rule_j.too_little_story``) the step before is read and put in front too (``rule_j.rows_before``), whether it is
    more of the roll or the story the start needs, until the start has that story. The first step reads what it always
    has; the later ones never read further back than 30 s before ``earliest_start_s`` and are never shorter than 30 s
    (:func:`_next_step_start`), and all of them share one decode's time limit (``LOOK_BACK_TIMEOUT_S``): a later step
    that runs past it is a timeout, as any decode's is. A run still too close to the first row when the steps stop has
    no answer, as one that began too early always had. A step whose window holds no keyframe isn't empty: ffmpeg gives
    the first keyframe after the window (exit 0, on the GPU and the CPU alike), which is the first row already read,
    and the join drops it, so the step adds nothing.

    All of that reads 320x180 frames. When it gives no answer and decoded any frame at all, it is done once more at
    ``RETRY_SCALE`` times the size, 640x360 -- the tail, its steps and its refine windows, through the same keyframe
    pass and start time, with the boxes brought back to 320x180 pixels (``frames.run_decode``) -- because credit cards
    too small to box at 320x180 leave the roll no run, or leave story captions as the last run to be refused. The
    larger reading finds its runs, and reads a frame's own text, without what the 320x180 one boxed
    (:func:`_not_seen`): that text was read and held no roll, and the larger reading is for the text too small to box
    there, so its roll has to be made of that text. Read again, an epilogue card the smaller frame boxed is glued onto
    the roll only the larger frame shows, and a lower third whose words box apart at 640x360 makes a run over lit
    story. The larger reading's answer is kept when it has one, the 320x180 reading otherwise.

    An answer at 320x180 that ends in a scene -- more than 30 s of the file follows its end (``rule_j.credits_end``) --
    has the rest of the file, from that end, read again at 640x360 the same way, the keyframes before it being the
    320x180 reading's (all of their text seen). The roll whose names only the larger frame boxes is then the last run,
    after the scene: at 320x180 verdict and epilogue cards, or a card mid-episode, were the last run and answered 20 s
    to 6 min early (Accused (2020): 26 of 47 answers). After the end, a keyframe holding any text only the larger
    frame boxes is read whole: a roll the 320x180 reading half boxed there -- its cards boxed as blocks, a frame short
    of a 15 s run -- is made of that text too (I Survived a Serial Killer S01E04: without it, the roll kept too few boxes
    for a run and story captions stayed the answer, 92 s early), while a card it boxed whole (an epilogue card on
    black) is still seen text. The larger reading's roll starts on dense text (``rule_j.start_on_dense_text``, in
    either case). The larger reading's answer is kept only when it starts at or
    after that end (its keyframes before it are all seen text, but its start's 1 fps walk can reach back past it); an
    answer that runs to the end of the file has nowhere after it for a roll to be, and is not read again.

    A GPU failure, a cancel or the app stopping in either reading is the file's, and so is a timeout of the larger
    reading of a tail without an answer (it waits a day, as a 320x180 timeout does). A larger reading that times out
    after an answer, can't be decoded or can't have its text detected keeps the 320x180 answer or "nothing found"
    (raised, both readings would run and fail again every day). A card at the start that can't be read keeps the start
    the same way (a GPU failure, a cancel or the app stopping there is the file's too). A file takes up to two readings'
    time and, where its start is on black, the card step's: a 30 s decode and one read, and on prose cards two decodes
    of the rest of 90 s and a read per card, each decode with the decode limit. The sections step after them has one
    limit of its own, ``SECTIONS_TIMEOUT_S``, for the dense decode, every card read and every refine; when it runs out
    the roll's answer stands without sections.

    An episode whose readings find no roll, given the online sources' credits start inside its tail, has its frames
    read again around that start (:func:`_read_at_online_start`): two more readings of a 125 s window at 2 frames a
    second, with their own steps back and refine windows. A second start (the same one on the file's clock) is read
    the same way when the first holds no roll.

    Args:
        path: The media file (read only).
        duration_ms: Its duration.
        is_episode: Picks the default tail when ``tail_s`` is None: the last 450 s instead of 900 s.
        tail_s: The length of the tail to read, overriding both (the user's window in Settings); None = by kind.
        ffmpeg: ffmpeg binary.
        detect_boxes: Text boxes per chunk of luma planes.
        gpu: The worker's GPU type, None on a CPU worker.
        gpu_device_path: The worker's device.
        cancel_check: True once the job is cancelled.
        phase: Shows the step on the worker row.
        earliest_start_s: The earliest credits start the decision keeps for this file
            (``decide.earliest_credits_start_ms``): the steps after the first stop 30 s before it, the story a start
            there needs. None reads the first step only.
        pause_check: True while everything is paused (Pause all, quiet hours, the job's schedule's stop time): the
            running decode's ffmpeg stops where it is and no decode starts until the resume (``frames.run_decode``),
            and the time limits leave the pause out, the look-back's shared one included.
        ffmpeg_threads: The GPU worker's own ``ffmpeg_threads`` (``frames.decode_command``); None on a CPU worker.
        read_text: The words on luma planes (``TextDetectorPool.read_text``): the card the start lands on is read, and
            a start on prose cards moves past them (:func:`_past_prose`). None reads no card.
        progress_callback: The worker row's progress callback; each decode reports its own percent, speed and ETA
            through it (``frames.run_decode``), starting over with the next decode.
        online_starts_s: Where the online sources put the credits start (:func:`online_credits_starts_ms`), in the
            order to read them; empty for none. Only an episode's, inside its tail, are read at.
        server_sections_s: The servers' own credits sections (start, end or None for the file's end), in seconds; the
            ones the answer's sections don't cover are read and kept when their words prove them credits
            (:func:`_proven_server_sections`), the answer's only sections when the tail held no roll. Empty for none.
            An episode file holding several episodes (:func:`decide.episode_parts`) has the end of each but the last
            read the same way, each with a time limit of its own.
        original_title: A film's title in its original language, as its server gives it; its end title card may read it
            instead of the name the file carries (:func:`credit_words.title_keys_of`). None for none.

    Returns:
        The start, the end, and the rows they came from, with the scale they were read at.

    Raises:
        frames.GpuReadNothingError: A GPU decode gave no frames. A keyframe pass gives none only when no keyframe
            follows its start anywhere in the file (a VP9 tail whose container flags none, or a file cut short before
            it): a window without one gives the first keyframe after it instead.
        frames.GpuDecodeError: A GPU decode failed.
        frames.DecodeTimeoutError: A decode, or the start time or video packet probe before them, ran past its time
            limit.
        frames.FrameDecodeError: ffprobe couldn't read the start time, either probe wasn't started (earlier ffprobes
            being stuck), or ffmpeg couldn't decode the frames.
        frames.DecodeCancelledError: The job was cancelled before or during a decode.
        TextDetCancelledError: The job was cancelled while text detection waited for a helper (either reading).
        TextDetUnavailableError: Text detection couldn't answer.
    """
    show = phase or (lambda _text: None)
    show(READING_PHASE)
    start_time_s = frames.container_start_s(path, ffmpeg, cancel_check=cancel_check)
    thinning = frames.keyframe_thinning(path, ffmpeg, cancel_check=cancel_check)
    # One freeze for every decode of the file, so the time it holds adds up for the look-back's shared limit.
    decode = {"ffmpeg": ffmpeg, "gpu": gpu, "gpu_device_path": gpu_device_path, "detect_boxes": detect_boxes,
              "cancel_check": cancel_check, "start_time_s": start_time_s,
              "download_format": thinning.download_format, "pause_check": Freeze.of(pause_check),
              "ffmpeg_threads": ffmpeg_threads, "progress_callback": progress_callback,
              "duration_s": duration_ms / 1000.0}  # fmt: skip
    tail_start = frames.tail_start_s(
        duration_ms,
        tail_s=tail_length_s(is_episode=is_episode, duration_ms=duration_ms) if tail_s is None else tail_s,
    )
    read = functools.partial(_read_credits, path, duration_ms=duration_ms, tail_start=tail_start, decode=decode,
                             thinning=thinning, earliest_start_s=earliest_start_s, show=show)  # fmt: skip
    found = _the_roll(path, read)
    # The tail's rows run to the end of the file (an online start's reading stops at its window).
    picture_end = picture_end_s(found.key_rows, duration_ms / 1000.0)
    if found.start_s is None and is_episode:
        for online_start_s in online_starts_s:
            at_online_start = (
                _read_at_online_start(path, online_start_s, duration_ms, decode, thinning, show)
                if tail_start <= online_start_s
                else None
            )
            if at_online_start is not None:
                found = at_online_start
                break
    if read_text is None:
        return found
    own_titles = credit_words.title_keys(path) | credit_words.title_keys_of(original_title)
    # A show puts its own title on screen mid-episode as often as at its end: only a film's title card is credits.
    titles = frozenset() if is_episode else own_titles
    # A file holding several episodes ends each but the last with credits of its own, around where it ends: each such
    # edge is read like a server's section, and kept only where credit words prove it.
    edges_s = (
        [(lo / 1000, hi / 1000) for lo, hi in part_edges_ms(duration_ms, episode_parts(path))] if is_episode else []
    )
    sections_of = functools.partial(_with_server_sections, path, decode=decode, read_text=read_text, show=show,
                                    earliest_start_s=earliest_start_s, titles=titles, edges_s=edges_s)  # fmt: skip

    def check(found: CreditsTextResult) -> CreditsTextResult:
        checked = sections_of(found, server_sections_s=server_sections_s)
        # Each edge has a time limit of its own.
        for edge in edges_s:
            reads = min(EDGE_MAX_READS, (edge[1] - edge[0]) / EDGE_STEP_S)
            limit_s = max(SERVER_SECTIONS_TIMEOUT_S, reads * EDGE_READ_S)
            checked = sections_of(checked, server_sections_s=[edge], timeout_s=limit_s, kind=EPISODE_EDGE)
        return checked

    # Right before its credits, a show's logo card is the ending's as much as a film's title card is.

    def finish(found: CreditsTextResult) -> CreditsTextResult:
        read_on = _read_on(path, check(found), decode=decode, read_text=read_text, show=show, picture_end=picture_end,
                           titles=own_titles)  # fmt: skip
        return (
            _without_scenes(path, read_on, decode=decode, show=show, picture_end=picture_end) if is_episode else read_on
        )

    if found.start_s is None:
        return finish(found)
    try:
        found = _past_prose(path, found, decode=decode, read_text=read_text, show=show)
    except (frames.GpuDecodeError, TextDetShuttingDownError):
        # As at 640x360: a GPU failure is the worker's CPU rerun of the file, and the app stopping is no answer.
        raise
    except (frames.FrameDecodeError, TextDetUnavailableError) as exc:
        # The answer was found: a card that can't be read (a slow or stalled decode, a helper that died) keeps the start
        # where the roll's frames put it, rather than losing the answer or reading the file again every day.
        logger.warning("Kept the credits start of {} at {:.1f} s: reading the card there failed: {}",
                       os.path.basename(path), found.start_s, exc)  # fmt: skip
    try:
        found = _sections(path, found, decode=decode, read_text=read_text, show=show, tail_start_s=tail_start,
                          earliest_start_s=earliest_start_s, picture_end=picture_end,
                          is_episode=is_episode)  # fmt: skip
    except _FILES_OWN_FAILURES:
        # The worker's CPU rerun, a mount that stalled and a reader that can't answer are the file's, as in the main
        # read: the sections are asked again, not stored as missing.
        raise
    except frames.FrameDecodeError as exc:
        # A timeout or a file no decoder reads: the roll's answer stands without its sections, rather than being lost
        # or read again every day.
        logger.warning("Kept the credits of {} without sections: reading them failed: {}", os.path.basename(path), exc)
        return _without_scenes(path, found, decode=decode, show=show, picture_end=picture_end) if is_episode else found
    return finish(found)


class _StepReader:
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
                past the end can't send the whole file to the CPU (:func:`_past_prose` reruns it there on purpose).
        """
        self._path = path
        self._name = os.path.basename(path)
        self._reading = _reading_args(decode)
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


def _read_on(
    path: str,
    found: CreditsTextResult,
    *,
    decode: dict[str, Any],
    read_text: Callable[[np.ndarray], list[list[str]]],
    show: Callable[[str], None],
    picture_end: float,
    titles: frozenset[str] = frozenset(),
) -> CreditsTextResult:
    """``found`` with its sections going on while the frames after them read as credit cards (:func:`_extended`), once
    the servers' sections have joined them: a server's section the answer's own runs into keeps its end. Its start then
    takes in the cards that open it right before it (:func:`_from_cards_before`). The reads share
    ``SECTIONS_TIMEOUT_S``; a read that fails the way the sections' reading may keeps ``found`` as it was. A GPU that
    gives no frame at a read (past the last frame) reads no text there."""
    if not found.sections:
        return found
    name = os.path.basename(path)
    read = _StepReader(path, decode=decode, read_text=read_text, show=show, phase=READING_SECTIONS_PHASE,
                       step="reading on past the credits sections", limit_s=SECTIONS_TIMEOUT_S,
                       blank_where_no_frame=True).read  # fmt: skip

    try:
        sections = _from_cards_before(_extended(list(found.sections), read, picture_end=picture_end, name=name),
                                      read, titles)  # fmt: skip
    except _FILES_OWN_FAILURES:
        raise
    except frames.FrameDecodeError as exc:
        logger.warning("Kept the credits sections of {} without reading on past them: {}", name, exc)
        return found
    if sections == list(found.sections):
        return found
    logger.debug("{}: credits sections read on {}", name, [(s.start_s, s.end_s, s.words) for s in sections])
    found_s = found.start_s
    holding = [(old, new) for old, new in zip(found.sections, sections, strict=True)
               if found_s is not None and old.start_s <= found_s and not _ends_before(old.end_s, found_s)]  # fmt: skip
    if found_s is None or not holding:
        return dataclasses.replace(found, sections=tuple(sections))
    old, new = holding[0]
    # The start moves only with its section's opening cards: a section starting before it (prose the start was moved
    # past) keeps it.
    opens_at_start = new.start_s < old.start_s and abs(old.start_s - found_s) <= JOIN_GAP_S
    start_s = min(found_s, new.start_s) if opens_at_start else found_s
    return dataclasses.replace(found, start_s=start_s, end_s=new.end_s, sections=tuple(sections))


def _without_scenes(
    path: str,
    found: CreditsTextResult,
    *,
    decode: dict[str, Any],
    show: Callable[[str], None],
    picture_end: float,
) -> CreditsTextResult:
    """``found`` without the scenes its names are shown over: a skip there jumps over the story.

    An episode often shows names over a scene that is still playing (:func:`_scene_under`). Such a section starts where
    the scene gives way to cards or logos. With fewer than ``final_scene.MIN_CREDITS_LEFT_S`` left after the scene there
    is nothing to skip, and a section people talk through goes. It stays when no words were read on it. When the section
    holding the roll goes, the last one left stands in for it; with none left nothing was found.

    Credits in Japanese, Chinese or Korean often run over an ending song, whose singing is heard as talk. Such a section
    never goes, its start moves only when at least as much is left as the scene took, and never past a quiet ending: its
    drawings go on from card to card as a scene does.

    The sections share ``FINAL_SCENE_TIMEOUT_S``. A read that fails the way the sections' reading may keeps the
    section as it was, and so does speech that can't be told.
    """
    sections = list(found.sections)
    if not sections and found.start_s is not None:
        sections = [Section(found.start_s, found.end_s)]
    name = os.path.basename(path)
    freeze = Freeze.of(decode["pause_check"])
    deadline = freeze.clock() + FINAL_SCENE_TIMEOUT_S
    kept: list[Section] = []
    roll_start_s = found.start_s
    scene_start_s: float | None = None
    story_start_s: float | None = None
    story_end_s: float | None = None
    for section in sections:
        end_s = picture_end if section.end_s is None else section.end_s
        try:
            scene = _scene_under(path, section.start_s, end_s, found, decode, show, lambda: deadline - freeze.clock())
        except (frames.GpuDecodeError, frames.ReadStalledError):
            raise  # the file's own failures, not this section's: read again on the CPU, or later
        except (frames.FrameDecodeError, VoiceError, ProbeError) as exc:
            logger.warning("Kept the credits start of {} at {}: checking for a scene under it failed: {}",
                           name, clock(int(section.start_s * 1000)), exc)  # fmt: skip
            scene = None
        cjk = any(credit_words.is_cjk(word) for word in section.words)
        if scene is None or (cjk and not scene.spoken):
            kept.append(section)
            continue
        start_s = section.start_s + scene.seconds
        stays = end_s - start_s >= max(final_scene.MIN_CREDITS_LEFT_S, scene.seconds if cjk else 0)
        if not stays and (cjk or not section.words or not scene.spoken):
            kept.append(section)
            continue
        holds_roll = found.start_s is not None and section.start_s <= found.start_s < end_s
        if stays:
            logger.info("{}: {} behind the names at {}; the credits start after that scene, at {}",
                        name, "people still talk" if scene.spoken else "the last scene still plays",
                        clock(int(section.start_s * 1000)), clock(int(start_s * 1000)))  # fmt: skip
            kept.append(dataclasses.replace(section, start_s=start_s))
        else:
            logger.info("{}: people talk behind the names from {} until they end; that is story, so no credits there",
                        name, clock(int(section.start_s * 1000)))  # fmt: skip
            story_start_s, story_end_s = section.start_s, end_s
        if holds_roll:
            scene_start_s = section.start_s if stays else None
            roll_start_s = max(cast(float, found.start_s), start_s) if stays else None
    if len(kept) == len(sections) and all(new is old for new, old in zip(kept, sections, strict=True)):
        return found
    if not kept:
        roll_start_s = roll_end_s = None
    elif roll_start_s is None:
        roll_start_s, roll_end_s = kept[-1].start_s, kept[-1].end_s
    else:
        roll_end_s = found.end_s
    return dataclasses.replace(found, start_s=roll_start_s, end_s=roll_end_s, sections=tuple(kept),
                               scene_start_s=scene_start_s, story_start_s=story_start_s,
                               story_end_s=story_end_s)  # fmt: skip


class _Scene(NamedTuple):
    """A scene still playing behind the names: its length in seconds, and whether people talk through it."""

    seconds: int
    spoken: bool


def _scene_under(
    path: str,
    start_s: float,
    end_s: float,
    found: CreditsTextResult,
    decode: dict[str, Any],
    show: Callable[[str], None],
    time_left: Callable[[], float],
) -> _Scene | None:
    """The story the names from ``start_s`` to ``end_s`` are shown over, or None for none.

    The picture is read at 1 fps for where footage gives way to cards (``final_scene.scene_end``), then the sound up
    to there for people talking (``final_scene.is_spoken``). With little talk, the seconds before the names tell whether
    the scene playing there goes on (``final_scene.carries_on``) and the text under it whether the names are captions on
    it (``final_scene.shows_pages``), but only when credits are left after it: at the end of a file that also fits a
    documentary's closing montage. Credits that open on cards, and names over a backdrop or a montage with music, hold no
    scene.
    """
    length_s = min(final_scene.LOOKED_AT_S, end_s - start_s)
    if length_s < final_scene.MIN_SCENE_S:
        return None
    show(CHECKING_SCENE_PHASE)

    def seconds(from_s: float, for_s: float) -> tuple[list[bool], list[final_scene.Look]]:
        planes: list[np.ndarray] = []
        looks: list[final_scene.Look] = []

        def see(shown: np.ndarray) -> list[tuple[rule_j.Box, ...]]:
            planes.extend(frame[: frames.FRAME_H].copy() for frame in shown)
            looks.extend(final_scene.look(frame) for frame in shown)
            return [() for _ in shown]

        frames.decode_rows(path, **{**decode, "detect_boxes": see}, start_s=from_s, length_s=for_s,
                           keyframes_only=False, skip_non_ref=True, fps=1, with_colour=True,
                           timeout_s=max(1.0, time_left()))  # fmt: skip
        return final_scene.shows_cards(planes), looks

    # Most credits open on cards: a few seconds tell, and the rest isn't decoded. One more second tells whether the last
    # of them is a night scene or a fade.
    if final_scene.opens_on_cards(seconds(start_s, min(length_s, final_scene.OPENING_S + 1))[0]):
        return None
    plain, looks = seconds(start_s, length_s)
    scene_s = final_scene.scene_end(plain)
    if scene_s is None:
        return None
    if final_scene.is_spoken(_speech(path, start_s, scene_s, decode, timeout_s=max(1.0, time_left()))):
        return _Scene(scene_s, spoken=True)
    if len(plain) - scene_s < final_scene.MIN_CREDITS_LEFT_S:
        return None
    before_s = min(start_s, float(final_scene.BEFORE_S))
    if before_s <= final_scene.BEFORE_GAP_S:
        return None
    _, before = seconds(start_s - before_s, before_s - final_scene.BEFORE_GAP_S)
    if not final_scene.carries_on(before, looks[:scene_s]):
        return None
    # At the size the credits were found at: the smaller one boxes no small names, and pages of them would pass for none.
    rows = frames.decode_rows(path, **decode, start_s=start_s, length_s=float(scene_s), keyframes_only=False,
                              skip_non_ref=True, fps=1, scale=found.scale, timeout_s=max(1.0, time_left()))  # fmt: skip
    rows = rows if found.scale == 1 else _small_text(rows, {})
    names = [rule_j.boxes_of(row) for row in rule_j.without_overlays(rows, found.overlays)]
    return None if final_scene.shows_pages(names) else _Scene(scene_s, spoken=False)


def _audio(path: str, decode: dict[str, Any], *, timeout_s: float) -> list[AudioStream]:
    """The file's audio streams.

    Raises:
        frames.ReadStalledError: Earlier ffprobes are stuck on their files, so none was started.
        ProbeError: They couldn't be listed.
    """
    try:
        return audio_streams(path, ffprobe=ffprobe_path_for(decode["ffmpeg"]),
                             timeout_s=min(frames.PROBE_TIMEOUT_S, timeout_s))  # fmt: skip
    except ProbeStalledError as exc:
        raise frames.ReadStalledError(f"couldn't list the audio of {os.path.basename(path)}: {exc}") from exc


def _all_in_latin_letters(path: str, decode: dict[str, Any], *, timeout_s: float) -> bool:
    """Whether every audio stream is in a language written in Latin letters: its credits are then too, except in a show
    that only has a dub left. A stream without a language, or a file whose streams can't be listed, tells nothing."""
    try:
        streams = _audio(path, decode, timeout_s=timeout_s)
    except ProbeError as exc:
        logger.debug("Couldn't list the audio languages of {}: {}", os.path.basename(path), exc)
        return False
    return bool(streams) and all(language_key(s.language) in credit_words.LATIN_LANGUAGES for s in streams)


def _speech(path: str, start_s: float, seconds: int, decode: dict[str, Any], *, timeout_s: float) -> list[bool]:
    """Whether someone speaks, one flag a second from ``start_s``, on the file's first audio stream, or the next one
    ffmpeg has a decoder for: people talk in the same places whatever the language. Empty without a readable stream.

    Raises:
        frames.DecodeCancelledError: The job was cancelled.
        frames.ReadStalledError: Earlier ffprobes are stuck on their files, so none was started.
        VoiceError: The audio couldn't be analysed.
        ProbeError: The audio streams couldn't be listed.
    """
    for stream in _audio(path, decode, timeout_s=timeout_s):
        try:
            return voice_analyze.run(decode["ffmpeg"], path, stream.index, seconds, start_s=start_s, timeout_s=timeout_s,
                                     cancel_check=decode["cancel_check"], pause_check=decode["pause_check"])  # fmt: skip
        except VoiceNoDecoder:
            continue
        except VoiceCancelled as exc:
            raise frames.DecodeCancelledError(str(exc)) from exc
    return []


def _from_cards_before(
    sections: list[Section], read: Callable[[float], list[str]], titles: frozenset[str]
) -> list[Section]:
    """``sections`` with each (mid-credits and after-credits ones too) starting at the cards that open it when they show
    right before it, with only frames
    without words between: the file's own title card (Sons of Anarchy: its logo, black, then the cast) or a card that
    opens credits (:func:`_opens_credits`: "WRITTEN & DIRECTED BY", a cast heading). Read every ``TITLE_BEFORE_STEP_S``
    back for ``TITLE_BEFORE_READS`` reads, after the section before it, stopping at a frame with other words; the
    earliest such frame is the start."""
    walked: list[Section] = []
    for section in sections:
        floor_s = max((s.end_s for s in sections if s.end_s is not None and s.end_s <= section.start_s), default=0.0)
        lead_s = None
        for k in range(1, TITLE_BEFORE_READS + 1):
            at_s = section.start_s - TITLE_BEFORE_STEP_S * k
            if at_s <= floor_s:
                break
            lines = read(at_s)
            if credit_words.shows_title_start(lines, titles) or _opens_credits(lines):
                lead_s = at_s
            elif lines:
                break
        walked.append(section if lead_s is None else dataclasses.replace(section, start_s=lead_s))
    return walked


def _opens_credits(lines: list[str]) -> bool:
    """Whether a card is one credits open with: a role over a name, a role read as "... by" ("WRITTEN & DIRECTED BY
    MIKE MILLS", "WRITTEN BY" over a name too faint to read), a staff card in Japanese, Chinese or Korean
    (:func:`credit_words.cjk_staff_card`), billing, characters beside their actors, or a roll of names. A role word alone ("DIRECTOR") is a door's sign as
    often."""
    if _is_story(lines):
        return False
    roles = credit_words.roles_in(lines)
    return (
        credit_words.role_then_name(lines)
        or any(role.endswith(" by") for role in roles)
        or credit_words.cjk_staff_card(lines)
        or cards.is_billing(lines)
        or credit_words.is_cast_list(lines)
        or cards.is_roll(lines)
    )


def _with_server_sections(
    path: str,
    found: CreditsTextResult,
    *,
    server_sections_s: Sequence[tuple[float, float | None]],
    decode: dict[str, Any],
    read_text: Callable[[np.ndarray], list[list[str]]],
    show: Callable[[str], None],
    earliest_start_s: float | None,
    titles: frozenset[str] = frozenset(),
    edges_s: Sequence[tuple[float, float]] = (),
    timeout_s: float = SERVER_SECTIONS_TIMEOUT_S,
    kind: ReadKind = SERVER_SECTION,
) -> CreditsTextResult:
    """``found`` with the servers' credits sections, or the episode ends, its words prove
    (:func:`_proven_server_sections`). A read that fails the way the sections' reading may (a file no decoder reads)
    leaves ``found`` as it was (the servers' sections flagged ``server_sections_unread``); a GPU failure, a stalled read
    or a missing text detector is raised as everywhere else."""
    if not server_sections_s:
        return found
    try:
        return _proven_server_sections(path, found, server_sections_s, decode=decode, read_text=read_text, show=show,
                                       earliest_start_s=earliest_start_s, titles=titles, edges_s=edges_s,
                                       timeout_s=timeout_s, kind=kind)  # fmt: skip
    except _FILES_OWN_FAILURES:
        raise
    except frames.FrameDecodeError as exc:
        logger.warning("Kept the credits of {} without {}: reading them failed: {}", os.path.basename(path), kind.name,
                       exc)  # fmt: skip
        return dataclasses.replace(found, server_sections_unread=True) if kind.flags_unread else found


def _proven_server_sections(
    path: str,
    found: CreditsTextResult,
    server_sections_s: Sequence[tuple[float, float | None]],
    *,
    decode: dict[str, Any],
    read_text: Callable[[np.ndarray], list[list[str]]],
    show: Callable[[str], None],
    earliest_start_s: float | None,
    titles: frozenset[str] = frozenset(),
    edges_s: Sequence[tuple[float, float]] = (),
    timeout_s: float = SERVER_SECTIONS_TIMEOUT_S,
    kind: ReadKind = SERVER_SECTION,
) -> CreditsTextResult:
    """Add the parts of the servers' credits sections that the answer's sections don't cover and whose words prove
    them credits.

    A server marks every stretch of text at the end as credits, story text too (an epilogue, a sign, a newspaper). Each
    part of a server's section that no answer section covers, from the earliest start the decision keeps, is read every
    ``SERVER_SECTION_STEP_S`` (``SERVER_SECTION_READS`` to ``SERVER_SECTION_MAX_READS`` frames) and kept when
    :func:`_prove` proves it, or two of its cards list characters beside their actors (:func:`_cast_cards`): from its
    first role, billing or cast-list card (:func:`_first_card_s`) to a step past its last card
    (:func:`_last_card_end_s`), or to the server's end when it runs into an answer section. A part going on from an
    answer section joins it when most of its frames are credit cards (a cast list of names beside characters holds no
    role). A part nothing proves keeps only the file's own title card (:func:`_title_card`). The end of an episode
    (``kind`` ``EPISODE_EDGE``) is read every ``EDGE_STEP_S`` (at most ``EDGE_MAX_READS`` frames), needs a card holding
    a role, and ends a step past its last card. Every read shares ``timeout_s``; running past it keeps what was
    proven, and for the servers' sections flags the result ``server_sections_unread``. With no roll, the proven sections
    are the answer, its start the first's.

    Args:
        path: The media file.
        found: The answer, with or without a start.
        server_sections_s: The stretches to check, in seconds (end None: the file's end): the servers' credits sections,
            or one episode's end.
        decode: :func:`find_credits`' decode arguments.
        read_text: The words on luma planes.
        show: Shows the step on the worker row.
        earliest_start_s: The earliest credits start the decision keeps; None for none.
        edges_s: Where each episode but the last of a file holding several ends (:func:`decide.part_edges_ms`): a
            section starting there is read whole, before the earliest start.
        titles: A film's own title, as its file name and its server's original-language title give it
            (:func:`credit_words.title_keys`, :func:`credit_words.title_keys_of`); empty for an episode.
        timeout_s: The time limit every read shares.
        kind: What the stretches are, and so how they are read and proven.

    Returns:
        ``found``, with the proven sections among its sections.
    """
    duration_s = decode["duration_s"]
    sections = list(found.sections) or ([Section(found.start_s, found.end_s)] if found.start_s is not None else [])
    name = os.path.basename(path)
    reader = _StepReader(path, decode=decode, read_text=read_text, show=show, phase=kind.phase,
                         step=f"checking {kind.name}", limit_s=timeout_s, blank_where_no_frame=True)  # fmt: skip
    read = functools.cache(reader.read)

    added: list[Section] = []
    try:
        for start_s, end_s in server_sections_s:
            stop_s = duration_s if end_s is None else min(end_s, duration_s)
            if earliest_start_s is not None and not any(lo <= start_s <= hi for lo, hi in edges_s):
                start_s = max(start_s, earliest_start_s)
            for piece_s, piece_stop_s in _uncovered(start_s, stop_s, [*sections, *added]):
                if piece_stop_s - piece_s < SERVER_PART_MIN_S:
                    continue
                reads = min(kind.max_reads, max(SERVER_SECTION_READS, int((piece_stop_s - piece_s) // kind.step_s)))
                step_s = (piece_stop_s - piece_s) / (reads + 1)
                picks = [piece_s + step_s * (k + 1) for k in range(reads)]
                piece_end_s = None if end_s is None and piece_stop_s >= stop_s else piece_stop_s
                runs_into_answer = any(abs(s.start_s - piece_stop_s) <= JOIN_GAP_S for s in sections)
                proof = _prove(picks, read, reads)
                goes_on = any(s.end_s is not None and abs(s.end_s - piece_s) <= JOIN_GAP_S for s in sections)
                # A part going on from the answer's section needs only to look like its cards (a cast list of names
                # beside characters holds no role); one standing alone needs the words' proof, or two cards of
                # characters beside their actors.
                if kind.needs_role and proof.first_credit_s is None:
                    continue
                if not (
                    proof.proven
                    or _cast_cards(picks, read) >= SECTION_CREDIT_CARDS
                    or (goes_on and sum(_is_card(read(at_s)) for at_s in picks) > len(picks) / 2)
                ):
                    # A part no card proves may still hold the film's own end title card ("I CAN ONLY IMAGINE 2"
                    # before an epilogue): kept from that card to a step past its last pick.
                    if title := _title_card(piece_s, piece_end_s, picks, step_s, read, titles):
                        added.append(title)
                    continue
                # A part going on from a section starts where it does only when its cards do (no scene in between).
                if goes_on:  # a continuation starts with its first card, names beside characters or not
                    card_s = piece_s if _is_card(read(picks[0])) else _first_card_s(piece_s, picks, read, _is_card)
                else:
                    card_s = _first_card_s(piece_s, picks, read, _starts_section)
                if kind.ends_at_last_card:
                    # With no card read in it, nothing says where it ends.
                    cards_at = [at_s for at_s in picks if _is_card(read(at_s))]
                    if not cards_at:
                        continue
                    piece_end_s = cards_at[-1] + step_s
                elif piece_end_s is not None and not runs_into_answer:
                    piece_end_s = _last_card_end_s(piece_end_s, picks, step_s, read)
                added.append(Section(card_s, piece_end_s, proof.words))
    except frames.DecodeTimeoutError as exc:
        logger.warning("Checked only part of {} of {}: {}", kind.name, name, exc)
        if kind.flags_unread:
            found = dataclasses.replace(found, server_sections_unread=True)
    if not added:
        return found
    merged = _joined(_kept([*sections, *added]), added)
    logger.debug("{}: credits sections with {} {}", name, kind.name, [(s.start_s, s.end_s, s.words) for s in merged])
    if found.start_s is None:
        return dataclasses.replace(found, start_s=merged[0].start_s, end_s=merged[0].end_s, sections=tuple(merged))
    return dataclasses.replace(found, sections=tuple(merged))


def _uncovered(start_s: float, stop_s: float, sections: Sequence[Section]) -> list[tuple[float, float]]:
    """The parts of ``start_s`` to ``stop_s`` no section covers, in time order."""
    parts: list[tuple[float, float]] = []
    at_s = start_s
    for section in sorted(sections, key=lambda item: item.start_s):
        end_s = math.inf if section.end_s is None else section.end_s
        if end_s <= at_s or section.start_s >= stop_s:
            continue
        if section.start_s > at_s:
            parts.append((at_s, section.start_s))
        at_s = max(at_s, end_s)
    if at_s < stop_s:
        parts.append((at_s, stop_s))
    return parts


def _joined(sections: Sequence[Section], added: Sequence[Section]) -> list[Section]:
    """``sections`` (time order) with each added part joined to a section less than ``SCENE_MIN_S`` from it: a shorter
    gap is a cut or a blank between cards, not a scene (no two frame-checked credits sections of the truth sets are
    closer than 12 s; Turning Red, Bound by Honor and Incantation were split at 4-9 s gaps Plex covers)."""
    joined: list[Section] = []
    holds_added: list[bool] = []  # a section joined to an added part goes on joining what touches it
    for section in sections:
        before = joined[-1] if joined else None
        if (
            before is not None
            and before.end_s is not None
            and section.start_s - before.end_s < SCENE_MIN_S
            and (holds_added[-1] or section in added)
        ):
            words = tuple(dict.fromkeys((*before.words, *section.words)))[:SECTION_WORDS]
            joined[-1] = Section(before.start_s, section.end_s, words)
            holds_added[-1] = True
        else:
            joined.append(section)
            holds_added.append(section in added)
    return joined


def _last_card_end_s(
    end_s: float | None,
    picks: Sequence[float],
    step_s: float,
    read: Callable[[float], list[str]],
) -> float | None:
    """A proven part's end: the server's (``end_s``), or a step after its last card when a pick after it reads as story
    (a server's stretch of text runs on over an epilogue the cards came before). A title or a dedication after the last
    card is the credits' own. Called only for a part that ends before the file does."""
    cards_at = [i for i, at_s in enumerate(picks) if _is_card(read(at_s))]
    if not cards_at or not any(_is_story(read(at_s)) for at_s in picks[cards_at[-1] + 1 :]):
        return end_s
    return picks[cards_at[-1]] + step_s


def _is_story(lines: list[str]) -> bool:
    return cards.card_kind(lines) is cards.CardKind.PROSE or cards.is_sentence(lines)


def _starts_section(lines: list[str]) -> bool:
    """Whether a card can start a server's section: a credit card holding a role, a billing card, characters beside
    their actors, or a roll of names (Society of the Snow's cast, character and actor read as one line). A few names, a
    title or a dedication ("EN MEMORIA DE", however many names it lists) come before credits as often as on them."""
    is_role_card = cards.card_kind(lines) is cards.CardKind.CREDIT and credit_words.has_role(lines)
    is_roll = cards.is_roll(lines) and not credit_words.is_dedication(lines)
    return is_role_card or is_roll or cards.is_billing(lines) or credit_words.is_cast_list(lines)


def _title_card(
    start_s: float,
    end_s: float | None,
    picks: Sequence[float],
    step_s: float,
    read: Callable[[float], list[str]],
    titles: frozenset[str],
) -> Section | None:
    """The film's own title card in a part of a server's section (:func:`credit_words.shows_title`), from where it
    shows (:func:`_first_card_s`) to the part's end (``end_s``, None for the file's), or to a step past the last pick
    showing it when a pick after that reads as story (an epilogue after the title). None when no pick shows it."""
    shows_title = functools.partial(credit_words.shows_title, keys=titles)
    shown = [i for i, at_s in enumerate(picks) if shows_title(read(at_s))]
    if not shown:
        return None
    card_s = _first_card_s(start_s, picks, read, shows_title)
    if any(_is_story(read(at_s)) for at_s in picks[shown[-1] + 1 :]):
        end_s = picks[shown[-1]] + step_s
    return Section(card_s, end_s, tuple(read(picks[shown[0]]))[:SECTION_WORDS])


def _cast_cards(picks: Sequence[float], read: Callable[[float], list[str]]) -> int:
    """How many different cards among ``picks`` list characters beside their actors (:func:`credit_words.is_cast_list`):
    one card read at two moments counts once."""
    return len({frozenset(lines) for at_s in picks if credit_words.is_cast_list(lines := read(at_s))})


# Words of the ending's legal text ("This motion picture was created by ... for purposes of copyright law", "All Rights
# Reserved"): a card holding two of them is credits however its sentences read. One alone is a story's word too.
LEGAL_MARKERS = ("copyright", "rights reserved", "motion picture", "for purposes of", "©")


def _is_card(lines: list[str]) -> bool:
    return (
        cards.card_kind(lines) is cards.CardKind.CREDIT
        or cards.is_billing(lines)
        or sum(marker in " ".join(lines).lower() for marker in LEGAL_MARKERS) >= 2
    )


def _first_card_s(
    start_s: float,
    picks: Sequence[float],
    read: Callable[[float], list[str]],
    starts: Callable[[list[str]], bool],
) -> float:
    """Where a proven server section's first credit card shows: a server starts a section at its first text, which may
    be a title card, a dedication or the story's last caption. Between the server's start and the first pick holding a
    card that can start one (:func:`_starts_section`), the frame halfway is read ``SERVER_START_HALVINGS`` times, keeping the earlier half while
    it holds one."""
    first = next((i for i, at_s in enumerate(picks) if starts(read(at_s))), len(picks) - 1)
    before_s, card_s = (start_s if first == 0 else picks[first - 1]), picks[first]
    for _ in range(SERVER_START_HALVINGS):
        middle_s = (before_s + card_s) / 2
        if starts(read(middle_s)):
            card_s = middle_s
        else:
            before_s = middle_s
    return card_s


def _read_at_online_start(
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
    with the same rule J, refine and card steps, from ``ONLINE_READ_BEFORE_S`` before it (the story a run needs) to
    ``ONLINE_READ_AFTER_S`` after it (enough of the roll for a run). The answer counts only when it starts within the
    decision's own agreement tolerance of the online start, so the decision reads it with the online answer it was
    found at: the frames have to hold a roll there, the online answer says where to look. The 640x360 reading after an
    answer's end (:func:`_the_roll`) isn't done: a later roll in the window is no start near the online one. An end is
    only kept with a scene read after it inside the window (:func:`_read_credits`).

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
    read = functools.partial(_read_credits, path, duration_ms=duration_ms, tail_start=window_start_s, decode=decode,
                             thinning=thinning, earliest_start_s=online_start_s - tolerance_s, show=show,
                             sample_fps=ONLINE_READ_FPS, window_end_s=window_end_s)  # fmt: skip
    try:
        found = _the_roll(path, read, after_end=False)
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


def _the_roll(path: str, read: Callable[..., CreditsTextResult], *, after_end: bool = True) -> CreditsTextResult:
    """:func:`find_credits`' two readings, 320x180 and then 640x360, and which one's answer is kept. Without
    ``after_end`` a 320x180 answer is kept as it is, its end or not (the 640x360 reading looks for a roll after it)."""
    seen: list[rule_j.Row] = []
    found = read(scale=1, seen=(), decoded=seen)
    # An answer from a short run at the file's end still has the larger reading look: it may be a card after a roll the
    # 320x180 reading missed (an anime's next-episode card, say), which the 640x360 reading finds.
    short = found.start_s is not None and rule_j.short_end_run_only(found.key_rows)
    if not found.key_rows or (found.start_s is not None and not short and (found.end_s is None or not after_end)):
        return found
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
    return larger


def _read_credits(
    path: str,
    *,
    duration_ms: int,
    tail_start: float,
    decode: dict[str, Any],
    thinning: frames.KeyframeThinning,
    earliest_start_s: float | None,
    show: Callable[[str], None],
    scale: int,
    seen: Sequence[rule_j.Row],
    decoded: list[rule_j.Row] | None,
    sample_fps: int | None = None,
    window_end_s: float | None = None,
    from_s: float | None = None,
    rows_before: Sequence[rule_j.Row] = (),
) -> CreditsTextResult:
    """One reading of the ending at ``scale`` times 320x180: the tail and the steps before it, rule J, and the refine
    windows of its answer, every decode at that scale (:func:`find_credits` has the rest). With ``from_s``, only the
    keyframes from there to the end are read, after ``rows_before`` (another reading's keyframes before it).

    In the larger reading every row -- keyframes and 1 fps alike -- is read without the boxes taller than small text
    makes that the 320x180 reading didn't box in the same keyframe (:func:`_small_text`), right as it is decoded: they
    are not text. ``seen`` is every keyframe row the 320x180 reading decoded, when this is the larger one. The text it
    boxed is left out wherever rule J finds the runs or reads a frame's own text (:func:`_not_seen`), the join before
    the tail included -- except, after ``from_s``, on a keyframe that also holds text only the larger frame boxes,
    which is read whole; the overlays and ``rule_j.text_all_through`` read the rows as decoded, as they do at 320x180.
    The larger reading's roll starts on dense text (``rule_j.start_on_dense_text``). ``decoded``, when given, collects
    every keyframe row this reading decodes, joined or not.

    With ``sample_fps`` (:func:`_read_at_online_start`) the "keyframe" rows are every frame at that rate instead, none
    of them past ``window_end_s``, and an end is looked for only when more than 30 s of those rows follow the roll.
    """
    decode = {**decode, "scale": scale}
    cancel_check = decode["cancel_check"]
    freeze: Freeze = decode["pause_check"]
    seen_boxes = {row[0]: rule_j.boxes_of(row) for row in seen}
    # After a 320x180 answer's end, a keyframe holding text only the larger frame boxes is read whole: a roll that
    # reading half boxed (as blocks, a frame short of a 15 s run) is that text too (I Survived a Serial Killer S01E04:
    # left out, the roll kept too few boxes for a run and story captions stayed the answer, 92 s early). A keyframe
    # whose text it boxed all of -- an epilogue card on black after the answer's end -- still has none, or the 24 s
    # join glues the card onto the roll (Accused (2020) S04E05, S07E02: 25.5 and 17.5 s early read whole). A tail
    # without an answer keeps the rule it was measured with: read whole there too, no wrong answer is fixed and five
    # move, one from no answer to 20 s before its chapter.
    read_whole = from_s is not None

    def decode_rows(*, keyframes_only: bool, **window: Any) -> list[rule_j.Row]:
        rows = frames.decode_rows(path, **decode, keyframes_only=keyframes_only, **window)
        if scale == 1:
            return rows
        # 1 fps frames aren't matched to the 320x180 keyframes: one landing on a keyframe's time would keep a tall box
        # its neighbours drop.
        return _small_text(rows, seen_boxes if keyframes_only else {})

    def keyframes(start_s: float, length_s: float | None, timeout_s: float | None = None) -> list[rule_j.Row]:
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
        # others than the 320x180 reading did, and none of their text would be matched to it (_not_seen, _small_text):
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
    overlays = rule_j.overlay_boxes(key_rows)

    def new_text(rows: Sequence[rule_j.Row]) -> list[rule_j.Row]:
        return _not_seen(rows, seen_boxes, read_whole=read_whole)

    def own_text(rows: Sequence[rule_j.Row]) -> list[rule_j.Row]:
        return rule_j.without_overlays(new_text(rows), overlays)

    rule_rows = own_text(key_rows)
    # At 640x360 a keyframe blank in new_text may hold text the 320x180 reading boxed: no black to read there.
    black_reads = scale == 1
    coarse = rule_j.coarse_start(new_text(key_rows), without=rule_rows, black_reads=black_reads)
    # Everything that reads the *runs* rather than one run's frames reads the rows the runs were found on:
    # opens_on_the_run and joined_before both find the runs again, and they have to find the run coarse came from. The tail's overlays carry over to the
    # joined rows and are not gathered again from them: a roll that began before the tail is exactly the shape that
    # must not be read as its own overlay. A real bug excludes itself from the tail's own overlays on this branch --
    # opens_on_the_run only says yes when every row before the run *in decode order* is dark, and a dark row a bug is
    # boxed on is a credit frame, which dark frames then merge into the run. What is left is a shape nothing measured
    # has: four or more keyframes emitted after the whole chosen run yet timestamped before its earliest frame, since
    # overlay_boxes takes its story by time while that check reads decode order (the reordering measured on the 80 is
    # 10-21 s, and this branch's story is under 30 s all told).
    if coarse is not None and tail_start > 0 and rule_j.opens_on_the_run(new_text(key_rows), coarse):
        deadline = freeze.clock() + LOOK_BACK_TIMEOUT_S
        # The first step reads what it always has, even where the whole of it lies before the earliest start the
        # decision keeps (a movie on Automatic): narrowed to that bound, or to 30 s before it, it turns stored answers
        # into none -- ones the decision refuses anyway, but answers that were found.
        before_start = max(0.0, tail_start - rule_j.READ_BEFORE_TAIL_S)
        before_rows = keyframes(before_start, tail_start - before_start)
        joins = (
            rule_j.joined_before(new_text(before_rows), new_text(key_rows), overlays=overlays, black_reads=black_reads)
            is not None
        )
        joined = rule_j.rows_before(before_rows, key_rows) if joins else None
        while joined is not None:
            key_rows = joined
            rule_rows = own_text(key_rows)
            coarse = rule_j.coarse_start(new_text(key_rows), without=rule_rows, black_reads=black_reads)
            # Stopping with too little story before the run leaves it to text_all_through, which answers nothing.
            if coarse is None or not rule_j.too_little_story(key_rows, coarse):
                break
            next_start = _next_step_start(before_start, earliest_start_s)
            if next_start is None:
                break
            read_from, before_start = before_start, next_start
            before_rows = _step_rows(keyframes, before_start, read_from, deadline, cancel_check, os.path.basename(path),
                                     now=freeze.clock)  # fmt: skip
            # The run crossed the tail's edge at the first step, so a later step is kept whatever it holds: more of the
            # roll moves the start back, and story is what the start needs before it.
            joined = rule_j.rows_before(before_rows, key_rows)
    run_rows = tuple(new_text(key_rows)) if scale > 1 else ()
    if coarse is not None and scale > 1:
        shown = rule_j.without_overlays(key_rows, overlays)
        coarse = rule_j.start_on_dense_text(rule_rows, coarse, run_rows, shown, dense_boxes=DENSE_BOXES)
    if coarse is None or rule_j.text_all_through(key_rows, coarse) or _captions(key_rows, rule_rows, coarse, overlays):
        return CreditsTextResult(None, None, tuple(key_rows), (), (), overlays, scale, run_rows)
    show(REFINING_PHASE)
    # max() can't bind while text_all_through holds an answered run 30 s past its first row; it keeps -ss non-negative.
    fine_start = max(0.0, coarse.pts_s - rule_j.REFINE_BEFORE_S)
    fine_length = coarse.pts_s + rule_j.REFINE_AFTER_S - fine_start
    fine_rows = decode_rows(start_s=fine_start, length_s=fine_length, keyframes_only=False, fps=1)
    own_fine = rule_j.without_overlays(fine_rows, overlays)
    start_s = rule_j.refine_start(rule_rows, coarse, own_fine)
    if fine_start > 0 and rule_j.refine_reaches_floor(rule_rows, coarse, own_fine):
        # The walk over the roll's own frames ran to the window's first second: read once more, one 24 s join further
        # back, the most rule J's coarse start can sit after the roll's first frame (rule_j.refine_reaches_floor).
        more_start = max(0.0, fine_start - rule_j.RULE_J.gap_s)
        first_s = min(row[0] for row in fine_rows)
        more = decode_rows(start_s=more_start, length_s=fine_start - more_start, keyframes_only=False, fps=1)
        fine_rows = [*(row for row in more if row[0] < first_s), *fine_rows]
        start_s = rule_j.refine_start(
            rule_rows, coarse, rule_j.without_overlays(fine_rows, overlays), before_s=coarse.pts_s - more_start
        )
    duration_s = duration_ms / 1000.0 if window_end_s is not None else picture_end_s(key_rows, duration_ms / 1000.0)
    last_keyframe = rule_j.coarse_end_s(rule_rows, coarse)
    # A reading that stops at ``window_end_s`` saw a scene after the roll only when one fits before it: past it the
    # roll may go on to the end of the file.
    if not rule_j.keeps_a_scene_after(last_keyframe, duration_s if window_end_s is None else window_end_s):
        return CreditsTextResult(start_s, None, tuple(key_rows), tuple(fine_rows), (), overlays, scale, run_rows)
    show(REFINING_END_PHASE)
    # From where the end's walk starts to where the latest credit keyframe's walk may reach: credits_end decides
    # whether there is an end from the latest one, then where it is from end_keyframe_s (the same keyframe unless the
    # end steps back over scene text; then at most 24 s earlier, the join's reach).
    end_start = max(0.0, rule_j.end_keyframe_s(rule_rows, coarse) - rule_j.REFINE_END_BEFORE_S)  # as fine_start
    end_length = last_keyframe + rule_j.REFINE_END_AFTER_S - end_start
    end_rows = decode_rows(start_s=end_start, length_s=end_length, keyframes_only=False, fps=1)
    end_s = rule_j.credits_end(rule_rows, coarse, rule_j.without_overlays(end_rows, overlays), duration_s)
    return CreditsTextResult(
        start_s, end_s, tuple(key_rows), tuple(fine_rows), tuple(end_rows), overlays, scale, run_rows
    )


def _past_prose(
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
    the tall boxes 320x180 didn't box (:func:`_small_text`: small credit cards count, dark footage doesn't), and each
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
    shown = rule_j.without_overlays(sorted([*found.fine_rows, *found.key_rows], key=lambda row: row[0]), found.overlays)
    text_at_start = next((row for row in shown if row[0] >= start and rule_j.boxes_of(row)), None)
    if text_at_start is None or text_at_start[2] >= rule_j.RULE_J.dark:
        return found
    name = os.path.basename(path)
    reading = _reading_args(decode)

    def one_fps(start_s: float, end_s: float, scale: int = 1) -> list[rule_j.Row]:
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
    near = rule_j.without_overlays(one_fps(start, window_end(cards.FIRST_CARD_WINDOW_S)), found.overlays)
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
        seen = {row[0]: rule_j.boxes_of(row) for row in one_fps(first.last_s, end_s)}
        larger = rule_j.without_overlays(_small_text(one_fps(first.last_s, end_s, RETRY_SCALE), seen), found.overlays)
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


def _reading_args(decode: dict[str, Any]) -> dict[str, Any]:
    """The arguments of a decode that :func:`frames.read_text_at` takes too."""
    keys = ("ffmpeg", "gpu", "gpu_device_path", "cancel_check", "start_time_s", "download_format", "pause_check",
            "ffmpeg_threads", "progress_callback")  # fmt: skip
    return {key: decode[key] for key in keys}


def _dense_rows(
    path: str, from_s: float, to_s: float, decode: dict[str, Any], *, scale: int = 1, timeout_s: float | None = None
) -> tuple[rule_j.Row, ...]:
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
        text, :func:`_small_text`); none when the window is shorter than one frame.
    """
    if to_s - from_s < 1.0 / SECTION_FPS:
        return ()
    limit: dict[str, Any] = {} if timeout_s is None else {"timeout_s": timeout_s}
    rows = frames.decode_rows(path, **decode, start_s=from_s, length_s=to_s - from_s, keyframes_only=False,
                              skip_non_ref=True, fps=SECTION_FPS, scale=scale, **limit)  # fmt: skip
    return tuple(rows if scale == 1 else _small_text(rows, {}))


@dataclass(frozen=True)
class _Proof:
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


def _read_picks(times: Sequence[float], reads: int = SECTION_READS) -> list[float]:
    """``reads`` of a stretch's text frame times spread from its first to its last (the first, middle and last for
    ``SECTION_READS``), each once."""
    if len(times) <= reads:
        return list(times)
    last = len(times) - 1
    return sorted({times[round(last * k / (reads - 1))] for k in range(reads)})


def _prove(times: Sequence[float], read: Callable[[float], list[str]], reads: int = SECTION_READS) -> _Proof:
    """Read a stretch's frames in time order until it is proven a credits section, or every pick is read.

    A role word or two name lines are not proof (a documentary's lower third holds both): a stretch is proven by one
    card with a role line over a name line, or by ``SECTION_CREDIT_CARDS`` different cards holding a role. Cards of
    names alone prove nothing: signs, tickers and scoreboards read as names.
    """
    first_credit: float | None = None
    roles: list[str] = []
    names: list[str] = []
    role_cards: set[frozenset[str]] = set()
    billed: list[tuple[float, frozenset[str]]] = []
    first_billing: float | None = None
    cjk_line: str | None = None
    proven = False
    for at_s in _read_picks(times, reads):
        lines = read(at_s)
        # A film's own billing (cast names, "COLUMBIA PICTURES") holds no role: two such cards naming different
        # people prove the stretch. One sign read at two moments names the same thing both times.
        if cards.is_billing(lines):
            billing = credit_words.billed_words(lines)
            earlier = next((seen_s for seen_s, seen in billed if billing.isdisjoint(seen)), None)
            billed.append((at_s, billing))
            names.extend(name for name in credit_words.billed_names(lines) if name not in names)
            if earlier is not None:
                first_billing = earlier
                proven = True
        if cards.card_kind(lines) is not cards.CardKind.CREDIT:
            if proven:
                break
            continue
        # A section starts at a card holding a role: two name lines alone are as often a sign ("ADVENT CALENDARS",
        # "PREVIOUSLY USED").
        if first_credit is None and credit_words.has_role(lines):
            first_credit = at_s
        cjk_line = cjk_line or next((line for line in lines if credit_words.is_cjk(line)), None)
        roles.extend(role for role in credit_words.roles_in(lines) if role not in roles)
        names.extend(name for name in credit_words.names_in(lines) if name not in names)
        # Two cards, not two looks at one: a card on screen for 40 s reads the same lines every time.
        if credit_words.has_role(lines):
            role_cards.add(frozenset(lines))
        if proven or credit_words.role_then_name(lines) or len(role_cards) >= SECTION_CREDIT_CARDS:
            proven = True
            break
    words = [*roles, *names][:SECTION_WORDS]
    if cjk_line is not None and not any(credit_words.is_cjk(word) for word in words):
        words = [*words[: SECTION_WORDS - 1], cjk_line]
    return _Proof(first_credit, proven, tuple(words), first_billing)


def _bills_people(readings: Sequence[list[str]]) -> bool:
    """Whether frames without a role word are a cast list still: ``SECTION_CREDIT_CARDS`` cards of characters beside
    their actors, or ``SECTION_NAME_CARDS`` cards of names alone with no name in common. A caption naming someone, or a
    scoreboard, shows the same names each time."""
    if len({frozenset(lines) for lines in readings if credit_words.is_cast_list(lines)}) >= SECTION_CREDIT_CARDS:
        return True
    billed: list[set[str]] = []
    for lines in readings:
        names = set(credit_words.names_in(lines))
        only_names = len(names) >= cards.SECTION_NAME_LINES and 2 * len(names) > len(lines)
        a_person = any(not credit_words.is_everyday(word) for name in names for word in name.split())
        if only_names and a_person and all(names.isdisjoint(seen) for seen in billed):
            billed.append(names)
    return len(billed) >= SECTION_NAME_CARDS


def _prove_roll(times: Sequence[float], read: Callable[[float], list[str]]) -> tuple[_Proof, bool, bool]:
    """The stretch holding an episode's roll read at ``SECTION_ROLL_READS`` frames: what proves it, whether it is text
    of the story instead (signs, captions, a scoreboard): nothing proves it, and everyday words are read on at least
    ``SIGNS_SHARE`` of the frames; and whether it is in doubt: that many read everyday words or nothing at all. Lights
    and patterns taken for text read nothing, and so do credits in a script the reader can't read."""
    seen: dict[float, list[str]] = {}

    def read_once(at_s: float) -> list[str]:
        if at_s not in seen:
            seen[at_s] = read(at_s)
        return seen[at_s]

    proof = _prove(times, read_once, SECTION_ROLL_READS)
    if proof.proven or _bills_people(list(seen.values())):
        return dataclasses.replace(proof, proven=True), False, False
    everyday = sum(credit_words.has_everyday_word(lines) for lines in seen.values())
    unread = sum(not lines for lines in seen.values())
    enough = SIGNS_SHARE * len(seen)
    return proof, everyday > 0 and everyday >= enough, everyday + unread >= enough


def _sections(
    path: str,
    found: CreditsTextResult,
    *,
    decode: dict[str, Any],
    read_text: Callable[[np.ndarray], list[list[str]]],
    show: Callable[[str], None],
    tail_start_s: float,
    earliest_start_s: float | None,
    picture_end: float | None = None,
    is_episode: bool = False,
) -> CreditsTextResult:
    """The answer with every credits section of the ending: the roll's, and the others the words prove.

    The frames before the roll are read at ``SECTION_FPS`` (:func:`_dense_rows`), from the first keyframe with text
    (or the tail's start when none had any) to the roll's start, at most ``SECTION_DENSE_MAX_S`` of it, and joined with
    the rows already read. Every decode is at the size the answer was read at (``found.scale``). Stretches of
    text, split by scenes of ``SCENE_MIN_S`` (``rule_j.stretches``), are each read for words (:func:`_prove`), at most
    ``SECTION_MAX_STRETCHES`` of them, the ones nearest the roll's. A stretch is a section when the words prove it
    (:func:`_prove`). The stretch holding the roll is a section whatever it reads, so nothing the roll found is lost,
    except in an episode's story: text of its own (:func:`_prove_roll`), text that proves nothing when the reader can
    read the show's language (:func:`_all_in_latin_letters`), and a stretch in doubt with proven credits after it. The
    last section the words prove then stands in for it.
    Its start moves earlier only to an earlier credit card of the same stretch, and never over prose the start was moved
    past.

    A section starts at its first credit card, refined at 1 fps back over the cards of the same stretch
    (``rule_j.refine_start``). It ends where the roll ends when the roll's end lies in it, else at its last text frame
    (``rule_j.credits_end``: refined at 1 fps, None when it runs to the file's end).

    Args:
        path: The media file.
        found: The answer, with a start.
        decode: :func:`find_credits`' decode arguments.
        read_text: The words on luma planes.
        show: Shows the step on the worker row.
        tail_start_s: Where the tail starts.
        earliest_start_s: The earliest credits start the decision keeps (nothing before it is read); None for none.
        picture_end: Where the file's picture ends (:func:`picture_end_s`); None for the file's end.
        is_episode: The file is a TV episode.

    The dense decode and every later read and refine share ``SECTIONS_TIMEOUT_S``.

    Returns:
        ``found`` with ``sections``, and ``start_s`` and ``end_s`` those of the section holding the roll.

    Raises:
        frames.DecodeTimeoutError: ``SECTIONS_TIMEOUT_S`` ran out, or one decode ran past what was left of it.
        FrameDecodeError, TextDetUnavailableError, ...: what the decodes and card reads raise; :func:`find_credits`
            decides which of them keep the roll's answer.
    """
    roll_start = cast(float, found.start_s)
    floor_s = earliest_start_s if earliest_start_s is not None else 0.0
    name = os.path.basename(path)
    duration_s = decode["duration_s"] if picture_end is None else picture_end
    scale = found.scale
    # Every read here is of a frame that was decoded, so a GPU giving none there is the GPU's failure and is raised.
    reader = _StepReader(path, decode=decode, read_text=read_text, show=show, phase=READING_SECTIONS_PHASE,
                         step="finding the credits sections", limit_s=SECTIONS_TIMEOUT_S)  # fmt: skip
    read, time_left = reader.read, reader.time_left
    show(READING_SECTIONS_PHASE)

    def shown(rows: Sequence[rule_j.Row]) -> list[rule_j.Row]:
        return [row for row in rule_j.without_overlays(rows, found.overlays) if row[0] >= floor_s]

    key = shown(found.key_rows)
    first_text = min((row[0] for row in key if row[1] > 0 and row[0] < roll_start), default=None)
    from_s = max(floor_s, tail_start_s if first_text is None else first_text, roll_start - SECTION_DENSE_MAX_S)
    dense = shown(_dense_rows(path, from_s, roll_start, decode, scale=scale, timeout_s=time_left()))
    rows = sorted([*dense, *shown(found.fine_rows), *key, *shown(found.end_rows)], key=lambda row: row[0])

    def one_fps(start_s: float, end_s: float) -> list[rule_j.Row]:
        rows = frames.decode_rows(path, **decode, start_s=start_s, length_s=end_s - start_s, keyframes_only=False,
                                  fps=1, scale=scale, timeout_s=time_left())  # fmt: skip
        return shown(rows if scale == 1 else _small_text(rows, {}))

    def prove_roll(times: Sequence[float]) -> tuple[_Proof, bool, bool]:
        proof, is_story, in_doubt = _prove_roll(times, read)
        # Credits in a script the reader can't read prove nothing and stay, but only a show in such a script has any. A
        # roll to the file's end can be names on both sides of a scene, so it goes only with proven credits after it.
        if not (proof.proven or is_story) and _all_in_latin_letters(path, decode, timeout_s=time_left()):
            is_story, in_doubt = found.end_s is not None, True
        return proof, is_story, in_doubt

    sections: list[Section] = []
    holds_roll = False
    story_text = False
    doubtful: Section | None = None
    # A roll from only a short run at the file's end (``rule_j.short_end_run_only``) is kept only where its words prove
    # it (:func:`_prove`): a short card at the end (a "next time" card, a sign) leaves the same run.
    short = rule_j.short_end_run_only(found.key_rows)
    spans = rule_j.stretches(rows, scene_min_s=SCENE_MIN_S)
    for k in _nearest_the_roll(rows, spans, roll_start):
        first, last = spans[k]
        next_first_s = rows[spans[k + 1][0]][0] if k + 1 < len(spans) else math.inf
        has_roll = rows[first][0] - ROLL_LEAD_S <= roll_start <= rows[last][0]
        # The names over the episode's last scene can end the stretch that a roll read from its story began.
        roll_end_s = rows[last][0] if found.end_s is None else min(rows[last][0], found.end_s)
        times = [row[0] for row in rows[first : last + 1] if row[1] > 0]
        proof = _prove(times, read)
        in_doubt = False
        if has_roll and short and not proof.proven:
            has_roll = False
        elif has_roll and is_episode and not proof.proven and rule_j.keeps_a_scene_after(roll_end_s, duration_s):
            in_roll, story_text, in_doubt = prove_roll([at_s for at_s in times if at_s <= roll_end_s] or times)
            # The added reads tell whether the roll stays, never where it starts: captions of people with their jobs
            # ("Director of Beer") read as credits, and would pull the story between them into the section.
            proof = dataclasses.replace(in_roll, first_credit_s=proof.first_credit_s)
            has_roll = not story_text
        if not (proof.proven or has_roll):
            continue
        start_s = roll_start
        card_s = proof.first_credit_s if proof.first_credit_s is not None or has_roll else proof.first_billing_s
        # A roll's start moves earlier only to an earlier credit card of its stretch, never back over the prose the
        # start was moved past (``prose_start_s``). A card within ``ROLL_LEAD_S`` of the roll is the roll's own first
        # card, whose start the roll's refine already found.
        if not has_roll or (card_s is not None and card_s < roll_start - ROLL_LEAD_S and found.prose_start_s is None):
            start_s = _section_start(rows, first, last, cast(float, card_s), one_fps)
            # The walk back steps over any text close enough; an epilogue card just before the credits is no card of
            # theirs, so a walk that lands on a sentence starts at the credit card instead.
            if start_s < cast(float, card_s) - rule_j.REFINE_GAP_S and cards.is_sentence(read(start_s)):
                start_s = cast(float, card_s)
            start_s = min(start_s, roll_start) if has_roll else start_s
        holds_roll = holds_roll or has_roll
        end_s = _section_end(rows, first, last, next_first_s, found, duration_s, one_fps)
        sections.append(Section(start_s, end_s, proof.words))
        doubtful = sections[-1] if in_doubt else doubtful
    if doubtful is not None and any(s.words and s.start_s > doubtful.start_s for s in sections):
        # Credits the reader can read follow after a scene, so a stretch it can't read is no credits in another script.
        sections.remove(doubtful)
        holds_roll, story_text = False, True
    roll_words: tuple[str, ...] = ()
    if not (holds_roll or short or story_text) and is_episode and found.end_s is not None:
        if rule_j.keeps_a_scene_after(found.end_s, duration_s):
            # No stretch holds the roll, so its own seconds are read.
            proof, story_text, _ = prove_roll([float(s) for s in range(math.ceil(roll_start), int(found.end_s) + 1)])
            roll_words = proof.words
    no_roll = not holds_roll and (short or story_text)
    if no_roll:
        logger.debug("{}: the text at {:.1f} s reads as no credits", name, roll_start)
        if not sections:
            return dataclasses.replace(found, start_s=None, end_s=None, sections=())
    elif not holds_roll:
        sections.append(Section(roll_start, found.end_s, roll_words))
    sections = _bridged(_kept(sections), read, name)
    if not sections:
        return dataclasses.replace(found, start_s=None, end_s=None, sections=())
    roll = next((s for s in sections if s.start_s <= roll_start < (math.inf if s.end_s is None else s.end_s)), None)
    if roll is None and no_roll:
        roll = sections[-1]
    if roll is None:
        return found
    if roll is sections[-1] and not story_text and _ends_before(roll.end_s, found.end_s):
        # A scene after the roll's stretch splits the credits only where a later stretch is proven a section; with
        # none, the roll runs as far as the roll's own answer did (credits in a script the words don't cover).
        roll = dataclasses.replace(roll, end_s=found.end_s)
        sections[-1] = roll
    logger.debug("{}: credits sections {}", name, [(s.start_s, s.end_s, s.words) for s in sections])
    return dataclasses.replace(found, start_s=roll.start_s, end_s=roll.end_s, sections=tuple(sections))


def _bridged(sections: list[Section], read: Callable[[float], list[str]], name: str) -> list[Section]:
    """``sections`` (time order, from :func:`_kept`) with each pair joined when the frames between them read as more
    credits: every read shows text and most of them are credit cards (:func:`_is_card`). Pairs that touch (within
    ``JOIN_GAP_S``) join unread. The reads are ``BRIDGE_STEP_S`` apart and evenly spread, so a scene of that length
    always falls on one; a gap needing more than ``BRIDGE_MAX_READS`` stays. The sections' time limit running out stops
    the joining and keeps what is joined so far.
    """
    joined: list[Section] = []
    for i, section in enumerate(sections):
        before = joined[-1] if joined else None
        try:
            bridges = before is not None and before.end_s is not None and _bridges(before.end_s, section.start_s, read)
        except frames.DecodeTimeoutError as exc:
            logger.warning("Kept the credits sections of {} without joining the rest: {}", name, exc)
            return [*joined, *sections[i:]]
        if bridges and before is not None:
            words = tuple(dict.fromkeys((*before.words, *section.words)))[:SECTION_WORDS]
            joined[-1] = Section(before.start_s, section.end_s, words)
        else:
            joined.append(section)
    return joined


def _extended(
    sections: list[Section], read: Callable[[float], list[str]], *, picture_end: float, name: str
) -> list[Section]:
    """``sections`` with each one that ends before the next (or the picture's end) going on while the frames after it
    read as credit cards (:func:`_is_card`), read every ``BRIDGE_STEP_S`` at most ``BRIDGE_MAX_READS`` times: the
    320x180 decode that ended it misses small credits in a corner over clips (a roll beside bloopers runs on for
    minutes). It ends at its last card read; one read to the picture's end makes it run to the file's end. The first
    read that is no card (a scene after the credits) leaves the end where it was. The sections' time limit running out
    keeps what is extended so far.
    """
    out = list(sections)
    for i, section in enumerate(out):
        if section.end_s is None:
            continue
        until_s = out[i + 1].start_s if i + 1 < len(out) else picture_end
        end_s: float | None = section.end_s
        try:
            for k in range(1, BRIDGE_MAX_READS + 1):
                at_s = section.end_s + BRIDGE_STEP_S * k
                if at_s >= until_s:
                    if i + 1 == len(out) and end_s is not None and not rule_j.keeps_a_scene_after(end_s, picture_end):
                        end_s = None
                    break
                if not _is_card(read(at_s)):
                    break
                end_s = at_s
        except frames.DecodeTimeoutError as exc:
            logger.warning("Kept the credits sections of {} without reading on past them: {}", name, exc)
        if end_s != section.end_s:
            out[i] = dataclasses.replace(section, end_s=end_s)
    return out


def _bridges(end_s: float, start_s: float, read: Callable[[float], list[str]]) -> bool:
    """Whether the frames from one section's end to the next one's start read as more credits (:func:`_bridged`)."""
    gap_s = start_s - end_s
    if gap_s <= JOIN_GAP_S:
        return True
    reads = math.ceil(gap_s / BRIDGE_STEP_S)
    if reads > BRIDGE_MAX_READS:
        return False
    step_s = gap_s / (reads + 1)
    cards_read = 0
    for k in range(1, reads + 1):
        lines = read(end_s + step_s * k)
        if not lines:
            return False
        cards_read += _is_card(lines)
    return cards_read > reads / 2


def _ends_before(end_s: float | None, other_s: float | None) -> bool:
    """Whether an end (None: the file's end) comes before another."""
    return end_s is not None and (other_s is None or end_s < other_s)


def _nearest_the_roll(rows: Sequence[rule_j.Row], spans: Sequence[tuple[int, int]], roll_start: float) -> list[int]:
    """The indices of the ``SECTION_MAX_STRETCHES`` stretches nearest the one holding the roll, in time order (the
    earlier stretch first on a tie)."""
    holding = next(
        (k for k, (first, last) in enumerate(spans) if rows[first][0] - ROLL_LEAD_S <= roll_start <= rows[last][0]),
        sum(1 for first, _ in spans if rows[first][0] < roll_start),
    )
    nearest = sorted(range(len(spans)), key=lambda k: (abs(k - holding), k))[:SECTION_MAX_STRETCHES]
    return sorted(nearest)


def _kept(sections: Sequence[Section]) -> list[Section]:
    """The sections in time order, none starting before the one before it ends and none empty; nothing follows a
    section that runs to the end of the file."""
    kept: list[Section] = []
    for section in sorted(sections, key=lambda item: item.start_s):
        previous_end = kept[-1].end_s if kept else 0.0
        if previous_end is None:
            break
        start_s = max(section.start_s, previous_end)
        if section.end_s is not None and section.end_s <= start_s:
            continue
        kept.append(dataclasses.replace(section, start_s=start_s))
    return kept


# Most 20 s walks back one section's start takes over its own stretch (5 minutes of cards).
SECTION_START_WALKS = 15


def _section_start(
    rows: Sequence[rule_j.Row],
    first: int,
    last: int,
    card_s: float,
    one_fps: Callable[[float, float], list[rule_j.Row]],
) -> float:
    """A section's start: its first credit card at ``card_s``, walked back at 1 fps over the cards of the same stretch
    (``rule_j.refine_start``), not before the stretch's first frame less one step of that walk.

    One walk reads ``rule_j.REFINE_BEFORE_S``; a walk that reaches its window's start walks on from there, so a
    stretch whose first role card is read minutes into it (names fading in and out on black before the crew's cards)
    starts where its cards do."""
    floor_s = rows[first][0] - rule_j.REFINE_GAP_S
    at_s = card_s
    start_s: float | None = None
    for _ in range(SECTION_START_WALKS):
        index = min(range(first, last + 1), key=lambda i: abs(rows[i][0] - at_s))
        coarse = rule_j.Coarse(index, last, rows[index][0])
        window_s = max(0.0, coarse.pts_s - rule_j.REFINE_BEFORE_S)
        fine = one_fps(window_s, coarse.pts_s + rule_j.REFINE_AFTER_S)
        walked_s = max(rule_j.refine_start(rows, coarse, fine), floor_s)
        if start_s is not None and walked_s >= start_s:
            break
        start_s = walked_s
        if walked_s > window_s + rule_j.REFINE_GAP_S or walked_s <= floor_s:
            break
        at_s = walked_s
    return cast(float, start_s)


def picture_end_s(rows: Sequence[rule_j.Row], duration_s: float) -> float:
    """Where the file's picture ends, for whether a scene follows the credits: its last decoded frame when the frames
    stop more than ``rule_j.KEEP_AFTER_CREDITS_S`` before the file does, else the file's end.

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
    return last_s if last_s is not None and rule_j.keeps_a_scene_after(last_s, duration_s) else duration_s


def _section_end(
    rows: Sequence[rule_j.Row],
    first: int,
    last: int,
    next_first_s: float,
    found: CreditsTextResult,
    duration_s: float,
    one_fps: Callable[[float, float], list[rule_j.Row]],
) -> float | None:
    """A section's end: the roll's end when it lies in the stretch (from its first frame to the next stretch's); else the stretch's last text frame, refined at 1 fps
    (``rule_j.credits_end``), or None when the file ends within ``rule_j.KEEP_AFTER_CREDITS_S`` of it."""
    last_s = rows[last][0]
    if found.end_s is not None and rows[first][0] <= found.end_s < next_first_s:
        return found.end_s
    if not rule_j.keeps_a_scene_after(last_s, duration_s):
        return None
    coarse = rule_j.Coarse(first, last, rows[first][0])
    fine = one_fps(
        max(0.0, rule_j.end_keyframe_s(rows, coarse) - rule_j.REFINE_END_BEFORE_S), last_s + rule_j.REFINE_END_AFTER_S
    )
    return rule_j.credits_end(rows, coarse, fine, duration_s)


def _captions(
    key_rows: Sequence[rule_j.Row],
    rule_rows: Sequence[rule_j.Row],
    coarse: rule_j.Coarse,
    overlays: Sequence[rule_j.Box],
) -> bool:
    """Whether the run is a captioned story's own captions (``rule_j.captions_all_through``, version 9).

    The story's share is counted on the rows as decoded, as ``rule_j.text_all_through`` counts it. The text-free lit
    keyframes inside the run are read on the rows as decoded without the overlays -- at 640x360 with the text the
    320x180 reading boxed still in them, so a keyframe only that reading boxed text on is no story -- up to the run's
    latest credit keyframe, found on the rows rule J read.

    Args:
        key_rows: The keyframe rows as decoded (joined with the steps before the tail when those were read).
        rule_rows: The rows rule J read (``coarse`` indexes them).
        coarse: The coarse start.
        overlays: The tail's overlays.

    Returns:
        True when there should be no answer.
    """
    shown = rule_j.without_overlays(key_rows, overlays)
    return rule_j.captions_all_through(key_rows, shown, coarse, rule_j.coarse_end_s(rule_rows, coarse))


def _small_text(rows: Sequence[rule_j.Row], seen_boxes: dict[float, tuple[rule_j.Box, ...]]) -> list[rule_j.Row]:
    """The larger reading's rows without the boxes taller than ``SMALL_TEXT_MAX_HEIGHT_PX`` that the 320x180 reading
    didn't box, each recounted.

    That reading is for text too small to box at 320x180, and such text makes boxes at most that tall. A taller box the
    640x360 frame gives is either text the 320x180 reading boxes too -- kept: a logo or a title boxed at every size is
    text, and the overlays and ``rule_j.text_all_through`` have to see it, as they do at 320x180 -- or no text at all:
    the model boxes dark footage at 640x360. A tall box is the 320x180 reading's when it lies
    ``rule_j.OVERLAY_CONTAINMENT`` or more inside one of that frame's boxes there, the test :func:`_not_seen` uses. A
    row that never recorded its boxes keeps its count (``rule_j.boxes_of``).

    Args:
        rows: Rows decoded at ``RETRY_SCALE``, boxes in 320x180 pixels.
        seen_boxes: Each 320x180 keyframe row's boxes by its time; empty for rows no 320x180 keyframe matches.

    Returns:
        Rows of the same length, order and times.
    """
    out = []
    for row in rows:
        if len(row) <= 3:
            out.append(row)
            continue
        tall = tuple(box for box in row[3] if box[3] - box[1] + 1 > SMALL_TEXT_MAX_HEIGHT_PX)
        unseen = set(rule_j.without_overlays([(row[0], len(tall), row[2], tall)], seen_boxes.get(row[0], ()))[0][3])
        kept = tuple(box for box in row[3] if box not in unseen)
        out.append((row[0], len(kept), row[2], kept))
    return out


def _not_seen(
    rows: Sequence[rule_j.Row], seen_boxes: dict[float, tuple[rule_j.Box, ...]], *, read_whole: bool = False
) -> list[rule_j.Row]:
    """The larger reading's keyframe rows without the text the 320x180 reading already boxed in the same frame.

    That text was read at 320x180 and rule J found no roll in it; the larger reading is for text too small to box
    there, so it finds its runs and reads a frame's own text without it. Read again, a card the smaller frame already
    showed -- an epilogue card on black, story captions, burnt-in subtitles -- is a credit frame the 24 s join glues
    onto the roll only the larger frame shows (Accused (2020): 4 of the 14 files with no answer at 320x180 started
    13-34 s early on such cards). A box goes when it lies ``rule_j.OVERLAY_CONTAINMENT`` or more inside one of that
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
        unseen = rule_j.without_overlays([row], seen_boxes.get(row[0], ()))[0]
        out.append(row if read_whole and unseen[1] > 0 else unseen)
    return out


def _next_step_start(read_from_s: float, earliest_start_s: float | None) -> float | None:
    """Where the step after the first that ends at ``read_from_s`` starts, or None when no such step is read.

    A step is ``rule_j.READ_BEFORE_TAIL_S`` long and reads no further back than the ``rule_j.STORY_BEFORE_RUN_S`` of
    story a start at ``earliest_start_s`` needs before it: any start further back is one the decision refuses. Nor is
    it ever shorter than that 30 s: a remainder under it is read with the step before it (up to 150 s long), and one
    left over after the first step is not read. What that saves is a decode of its own -- an ffmpeg start, a seek and
    a hardware decoder brought up -- for a sliver that holds a keyframe or two at most, and often none: a keyframe pass
    over a window without one gives the first keyframe after it (exit 0, on the GPU and the CPU alike), which is the
    first row already read, so :func:`rule_j.rows_before` drops it.
    None (no bound given) reads no step after the first.
    """
    if earliest_start_s is None:
        return None
    floor_s = earliest_start_s - rule_j.STORY_BEFORE_RUN_S
    if read_from_s - floor_s < rule_j.STORY_BEFORE_RUN_S:
        return None
    start_s = read_from_s - rule_j.READ_BEFORE_TAIL_S
    return start_s if start_s - floor_s >= rule_j.STORY_BEFORE_RUN_S else floor_s


def _step_rows(
    keyframes: Callable[[float, float, float], list[rule_j.Row]],
    start_s: float,
    end_s: float,
    deadline: float,
    cancel_check: Callable[[], bool] | None,
    name: str,
    *,
    now: Callable[[], float],
) -> list[rule_j.Row]:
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


def _timed_out_lately(rec: FileRecord, ctx: PipelineContext) -> bool:
    """Whether this exact file timed out decoding its credit text less than ``TIMEOUT_RETRY`` ago (never on a forced
    run)."""
    if ctx.force:
        return False
    failed_at = ctx.store.credits_text_timed_out_at(FileIdentity(rec.canonical_path, rec.size, rec.mtime_ns))
    return failed_at is not None and ctx.now() - failed_at < TIMEOUT_RETRY


def _gives_up(rec: FileRecord, ctx: PipelineContext) -> str | None:
    """Why the detector won't decode this file now (its duration is unknown, it timed out lately, or it was found cut
    short as it is now), or None.

    Read once per run of the file (``ctx.run_memo``), so the check stage's hand-off and the detector itself can't
    disagree: the day after a timeout could otherwise end between the two reads and put a full decode on the checking
    thread.
    """
    memo = ctx.run_memo(rec.canonical_path)
    if _GIVES_UP not in memo:
        if not rec.duration_ms:
            memo[_GIVES_UP] = "the file's duration is unknown"
        elif _timed_out_lately(rec, ctx):
            memo[_GIVES_UP] = "reading the file timed out less than a day ago; a forced re-detect tries now"
        else:
            memo[_GIVES_UP] = _cut_short_before(rec, ctx)
    return memo[_GIVES_UP]


def _cut_short_before(rec: FileRecord, ctx: PipelineContext) -> str | None:
    """The recorded reason (``CUT_SHORT``) when an earlier run found this file as it is now cut short, else None; a
    forced run reads it again.

    A reason measured against another length than the file's now doesn't hold: older builds took a subtitle track's
    length as the file's (#434), and the intact files they found cut short are read again once.
    """
    if ctx.force:
        return None
    failure = ctx.store.get_detector_failure(rec.id, Source.CREDITS_TEXT)
    return failure if readable_end_from_reason(failure, cast(int, rec.duration_ms)) is not None else None


def cut_short_reason(readable_s: float, duration_ms: int) -> str:
    """The failure kept for a file cut short: ``CUT_SHORT`` with how much of it can be read."""
    return f"{CUT_SHORT} ({clock(int(readable_s * 1000))} of {clock(duration_ms)} readable)"


def readable_end_from_reason(reason: str | None, duration_ms: int) -> int | None:
    """Where the file's video ends, in ms to the second, from a kept ``CUT_SHORT`` reason; None for any other reason
    (or none), and for one measured against another length than ``duration_ms`` (it doesn't hold for the file now).

    This parses the text ``cut_short_reason`` writes; the round-trip tests guard the two staying in step.
    """
    prefix = f"{CUT_SHORT} ("
    suffix = f" of {clock(duration_ms)} readable)"
    if not reason or not reason.startswith(prefix) or not reason.endswith(suffix):
        return None
    parts = reason[len(prefix) : -len(suffix)].split(":")
    if not 2 <= len(parts) <= 3 or not all(part.isdigit() for part in parts):
        return None
    seconds = 0
    for part in parts:
        seconds = seconds * 60 + int(part)
    return seconds * 1000


def _cut_short(
    rec: FileRecord, ctx: PipelineContext, ffmpeg: str, cancel_check: Callable[[], bool] | None
) -> str | None:
    """Why a file whose tail gave no frame on the CPU has none there: ``CUT_SHORT`` with how much of it can be read,
    when its video stops ``media_length.CUT_SHORT_MIN_S`` or more before its stated length; None when it doesn't, or that can't be
    told (its tail is then "nothing found", as a VP9 tail whose container flags no keyframe always was)."""
    duration_ms = cast(int, rec.duration_ms)
    tail_start = frames.tail_start_s(duration_ms, tail_s=_tail_s(rec, ctx))
    readable_s = frames.readable_video_s(rec.canonical_path, ffmpeg, from_s=tail_start, cancel_check=cancel_check)
    if readable_s is None or not is_cut_short(readable_s, duration_ms / 1000.0):
        return None
    return cut_short_reason(readable_s, duration_ms)


def _gpu_missed(name: str, fallback_callback: Callable[[str], None] | None) -> None:
    """Show that the GPU read no frames where the CPU did: a GPU fallback, on the worker's row and in the log."""
    reason = f"The GPU read no frames in the end of {name}, but the CPU did; its credits were read on the CPU"
    logger.warning(reason)
    if fallback_callback is not None:
        fallback_callback(reason)


def check_gave_up_signature(rec: FileRecord, ctx: PipelineContext) -> str:
    """The failure recorded when a read that only checks a decided file timed out or stalled: it holds for the version
    the file is read at now (:func:`credits_text_failed_here`)."""
    return f"{CHECK_GAVE_UP}{credits_answer_version(rec, ctx)}"


def credits_text_failed_here(rec: FileRecord, ctx: PipelineContext) -> bool:
    """Whether reading this file's credit text failed as the file is now: a decode error (``detector_failures``,
    dropped when the file's identity changes) or a timeout (``credits_text_timeouts``, keyed by the identity).

    A check read that gave up (:func:`check_gave_up_signature`) is the whole answer while its version is the file's
    version, whatever the timeouts say a day on; at another version it says nothing, and the file is read again.

    A credits chapter that rule 3 holds for credit text then decides as it did before rule 3: the file
    would otherwise wait for an answer that may never come. Text detection being unavailable says
    nothing about the file and isn't recorded.

    Args:
        rec: The file.
        ctx: The job's context.

    Returns:
        True when a failure is recorded for this identity.
    """
    failure = ctx.store.get_detector_failure(rec.id, Source.CREDITS_TEXT)
    if failure is not None and failure.startswith(CHECK_GAVE_UP):
        return failure == check_gave_up_signature(rec, ctx)
    if failure is not None:
        return True
    return ctx.store.credits_text_timed_out_at(FileIdentity(rec.canonical_path, rec.size, rec.mtime_ns)) is not None


def credits_text_needs_worker(rec: FileRecord, ctx: PipelineContext) -> bool:
    """Whether reading a file's credit text needs a worker: only when it is going to be decoded.

    A file with no known duration, one that timed out lately, or one found cut short as it is now makes
    :func:`detect_credits_text` give up at once, so that happens on the checking thread instead of holding a worker
    (one by default) every run.

    Args:
        rec: The file.
        ctx: The job's context.

    Returns:
        True when the detector will decode the file.
    """
    return _gives_up(rec, ctx) is None


def detect_credits_text(
    rec: FileRecord,
    *,
    ctx: PipelineContext,
    gpu: str | None = None,
    gpu_device_path: str | None = None,
    phase_callback: Callable[[str], None] | None = None,
    cancel_check: Callable[[], bool] | None = None,
    pause_check: Callable[[], bool] | None = None,
    ffmpeg_threads: int | None = None,
    fallback_callback: Callable[[str], None] | None = None,
    gpu_worker: bool = False,
    progress_callback: WorkerProgress | None = None,
) -> DetectorAnswer:
    """The local detector: a credits candidate from the file's on-screen credit roll.

    A job paused on its own doesn't block the worker here: one file's decode is bounded, and the job pauses
    between files. Everything paused (``pause_check``) freezes the running decode where it is, as previews' FFmpeg.

    The file is decoded on the worker's GPU, whatever its codec, with the worker's own ``ffmpeg_threads``. Text
    detection runs on the worker's GPU as its own self-test decides.

    A GPU decode that exits cleanly without a frame (``frames.GpuReadNothingError``) isn't taken as the GPU's failure:
    the same file is read again here on the CPU, as the worker's CPU rerun would read it. Frames there make it a GPU
    fallback (on the worker's row, and a warning); none there either, with the file's video stopping before its tail,
    is a file cut short (``CUT_SHORT``), recorded and not read again until it or its stated length changes. A CPU
    worker's reading, or a
    CPU rerun's, that finds no frame of the tail is measured the same way.

    Args:
        rec: The file (its identity matches the disk: the pipeline just checked).
        ctx: The job's context (``config.ffmpeg_path``, ``store``, ``now``, ``force``).
        gpu: The worker's GPU type, None on a CPU worker.
        gpu_device_path: The worker's device.
        phase_callback: Worker row step text.
        cancel_check: True once the job is cancelled.
        pause_check: True while everything is paused (:func:`find_credits`); None never pauses.
        ffmpeg_threads: The GPU worker's own ``ffmpeg_threads``; None on a CPU worker and for the CPU rerun.
        fallback_callback: Shows on the worker's row that text detection was read on the CPU although the worker has
            a GPU (``TextDetectorPool.detect_boxes``'s ``on_cpu``), or that the GPU read no frames where the CPU did. A
            GPU decode that failed otherwise reruns the whole file on the CPU through the worker instead, which shows
            that on its row itself.
        gpu_worker: Whether a GPU worker runs the file. On its CPU rerun (``gpu`` None) text detection gets a CPU
            helper of its own instead of one of the CPU workers' (``TextDetectorPool.detect_boxes``).
        progress_callback: The worker row's progress callback (:func:`find_credits`).

    Returns:
        One candidate per credits section (the one holding the roll flagged ``credit_roll``; its end None when it
        runs to the end of the file), or none when the tail holds no credit roll ("nothing found"); either way based
        on :data:`LOOK_BACK_BASIS`.

    Raises:
        CodecNotSupportedError: The GPU decode failed (not by reading no frames); the worker reruns the file on the
            CPU.
        DetectorUnavailableError: No answer this time (duration unknown, decode failed, timed out now or in the last
            day, the file cut short now or before, cancelled, text detection failed); no answer is stored (a decode
            error or a file cut short is recorded as the file's detector failure). A failure of the 640x360 reading
            alone that doesn't raise (:func:`find_credits`: not on the GPU, a cancel, the app stopping, or a timeout
            of a tail without an answer) is not one: that stores the 320x180 answer or "nothing found". Nor is a card
            at the start that can't be read (the same failures): that stores the start the roll gave.
    """
    from ...nodes import remote_ops
    from ...nodes.executor import current_placement
    from ...processing.generator import FALLBACK_CODEC, CodecNotSupportedError
    from ..pipeline import DetectorAnswer, DetectorUnavailableError

    reason = _gives_up(rec, ctx)
    if reason is not None:
        # A file cut short was counted failed on the run that found it; a redo only repeats the stored reason.
        raise DetectorUnavailableError(reason, this_file=not reason.startswith(CUT_SHORT))
    # The process's one pool: never closed here, since closing it ends it for every later file.
    pool = get_textdet_pool()
    name = os.path.basename(rec.canonical_path)
    ffmpeg = getattr(ctx.config, "ffmpeg_path", None) or "ffmpeg"
    online_starts_ms = online_credits_starts_ms(rec, ctx)
    server_sections_ms = server_credits_sections_ms(rec, ctx)

    def read(device: str | None, device_path: str | None, threads: int | None) -> CreditsTextResult:
        common: dict[str, Any] = {
            "duration_ms": cast(int, rec.duration_ms),
            "is_episode": rec.season_key is not None,
            "tail_s": _tail_s(rec, ctx),
            "ffmpeg": ffmpeg,
            "gpu": device,
            "gpu_device_path": device_path,
            "cancel_check": cancel_check,
            "phase": phase_callback,
            "earliest_start_s": _earliest_start_s(rec, ctx),
            "pause_check": pause_check,
            "ffmpeg_threads": threads,
            "progress_callback": progress_callback,
        }
        if rec.original_title:
            common["original_title"] = rec.original_title
        if online_starts_ms:
            common["online_starts_s"] = [start_ms / 1000.0 for start_ms in online_starts_ms]
        if server_sections_ms:
            common["server_sections_s"] = [
                (start_ms / 1000.0, None if end_ms is None else end_ms / 1000.0)
                for start_ms, end_ms in server_sections_ms
            ]
        text_worker = gpu_worker or gpu is not None
        if current_placement() is not None:
            # A remote worker reads on its node, with the node's own text detection; its CPU notes come back here.
            return remote_ops.find_credits(
                rec.canonical_path, gpu_worker=text_worker, on_cpu=fallback_callback, **common
            )
        return find_credits(
            rec.canonical_path,
            detect_boxes=lambda planes: pool.detect_boxes(
                planes,
                gpu=device,
                gpu_device_path=device_path,
                gpu_worker=text_worker,
                on_cpu=fallback_callback,
                cancel_check=cancel_check,
            ),
            read_text=lambda planes: pool.read_text(
                planes,
                gpu=device,
                gpu_device_path=device_path,
                gpu_worker=text_worker,
                on_cpu=fallback_callback,
                cancel_check=cancel_check,
            ),
            **common,
        )

    try:
        try:
            result = read(gpu, gpu_device_path, ffmpeg_threads)
        except frames.GpuReadNothingError as exc:
            # A GPU that silently misses frames and a file cut short look the same here: the CPU (the worker model's
            # fallback, as a failed decode's rerun) reads the file again, and only frames there make it the GPU's miss.
            logger.info("{}: {}; checking on CPU", name, exc)
            if phase_callback is not None:
                phase_callback(CPU_RECHECK_PHASE)
            result = read(None, None, None)
            if result.key_rows:
                _gpu_missed(name, fallback_callback)
        if not result.key_rows:
            cut_short = _cut_short(rec, ctx, ffmpeg, cancel_check)
            if cut_short is not None:
                # Kept for this file as it is (a new identity drops it): not read again, and rule 3 stops waiting.
                ctx.store.set_detector_failure(rec.id, Source.CREDITS_TEXT, cut_short)
                logger.warning("Credit text can't be read for {}: {}", name, cut_short)
                raise DetectorUnavailableError(cut_short, this_file=True)
    except frames.GpuDecodeError as exc:
        # The kind tells the worker whether another GPU is worth a try: a read error or a stall isn't this GPU's doing.
        raise CodecNotSupportedError(str(exc), kind=exc.fallback_kind or FALLBACK_CODEC) from exc
    except (frames.DecodeCancelledError, TextDetCancelledError) as exc:
        raise DetectorUnavailableError("cancelled") from exc
    except frames.DecodeTimeoutError as exc:
        now = ctx.now()
        identity = FileIdentity(rec.canonical_path, rec.size, rec.mtime_ns)
        ctx.store.record_credits_text_timeout(identity, now, forget_before=now - TIMEOUT_RETRY)
        raise DetectorUnavailableError(str(exc), this_file=True, timed_out=True) from exc
    except frames.ReadStalledError as exc:
        raise DetectorUnavailableError(str(exc), this_file=True, timed_out=True) from exc
    except frames.FrameDecodeError as exc:
        # Kept for this file as it is (a new identity drops it): rule 3 stops waiting for an answer it may never get.
        if not is_shutting_down():  # a stop kills ffmpeg with the app: nothing about the file
            ctx.store.set_detector_failure(rec.id, Source.CREDITS_TEXT, str(exc) or type(exc).__name__)
        raise DetectorUnavailableError(str(exc), this_file=True) from exc
    except TextDetUnavailableError as exc:
        raise DetectorUnavailableError(str(exc), this_file=True) from exc
    if result.start_s is None:
        logger.debug("No credit roll in the end of {}", os.path.basename(rec.canonical_path))
        checked = () if result.server_sections_unread else server_sections_ms
        chapter_ms = None if result.story_end_s is None else credits_chapter_hint_ms(rec, ctx)
        story = _chapter_over_story(result, chapter_ms, cast(int, rec.duration_ms))
        return DetectorAnswer(story, _nothing_found_basis(online_starts_ms, checked, chapter_ms if story else None))
    chapter_ms = credits_chapter_hint_ms(rec, ctx)
    story = _chapter_over_story(result, chapter_ms, cast(int, rec.duration_ms))
    chapter_label = "" if chapter_ms is None or story else chapter_origin(result, chapter_ms)
    return DetectorAnswer((*_section_candidates(result, chapter_label), *story), _basis(chapter_ms))


def _section_candidates(result: CreditsTextResult, chapter_label: str) -> tuple[Candidate, ...]:
    """One credits candidate per section, in time order; one for the roll alone when no section was read.

    A candidate's ``origin`` is the words that proved its section (``", ".join(section.words)``, for the job log).
    The section holding the roll carries the credits chapter label instead when the file has a credits chapter
    (``decide.read_chapter_hint`` reads it back whole), so it is the only candidate the chapter rules read. It is
    also flagged ``credit_roll``: its origin may hold a label or no words, so the flag is how ``decide`` finds the roll.

    Args:
        result: The answer, found (``start_s`` not None).
        chapter_label: :func:`chapter_origin`'s label, or empty without a credits chapter.

    Returns:
        The candidates.
    """
    sections = result.sections or (Section(cast(float, result.start_s), result.end_s),)
    candidates = []
    for section in sections:
        holds_roll = section.start_s == result.start_s
        origin = chapter_label if holds_roll and chapter_label else ", ".join(section.words)
        end_ms = None if section.end_s is None else int(round(section.end_s * 1000))
        candidates.append(
            Candidate(
                MarkerType.CREDITS,
                int(round(section.start_s * 1000)),
                end_ms,
                Source.CREDITS_TEXT,
                origin=origin,
                credit_roll=holds_roll,
            )
        )
    return tuple(candidates)


def chapter_origin(result: CreditsTextResult, chapter_ms: int) -> str:
    """The label an answer read against a credits chapter carries (``decide.chapter_hint``): whether the frames keep
    the chapter or move it, and where to when that isn't the answer's own start (``rule_j.chapter_moves_to``).

    Args:
        result: The answer, found (``start_s`` not None).
        chapter_ms: The start of the credits chapter the rules decide from.

    Returns:
        The label.

    Raises:
        ValueError: The answer found nothing: there is no start to read the chapter against.
    """
    start_s = result.start_s
    if start_s is None:
        raise ValueError("a credits chapter is only read against a found start")
    for passed_s in (result.prose_start_s, result.scene_start_s):
        # The chapter sits on what the start moved past, or agrees with where it begins: prose cards (A Beautiful
        # Imperfection: chapter and rule J both on the epilogue) whose words show it off the roll, or a scene still
        # playing under the first names. So it moves too.
        if passed_s is not None and passed_s - rule_j.CHAPTER_AGREES_S <= chapter_ms / 1000.0 < start_s:
            return chapter_hint(chapter_ms, moves=True)
    rows = rule_j.without_overlays(result.key_rows, result.overlays)
    moved_s = rule_j.chapter_moves_to(rows, start_s, chapter_ms / 1000.0)
    if moved_s is None:
        return chapter_hint(chapter_ms, moves=False)
    if result.scene_start_s is not None and result.scene_start_s - rule_j.CHAPTER_AGREES_S <= moved_s < start_s:
        # The first text after a chapter before the scene is the names over it.
        moved_s = start_s
    to_ms = int(round(moved_s * 1000))
    return chapter_hint(chapter_ms, moves=True, to_ms=None if to_ms == int(round(start_s * 1000)) else to_ms)


def _chapter_over_story(result: CreditsTextResult, chapter_ms: int | None, duration_ms: int) -> tuple[Candidate, ...]:
    """What tells the rules that a credits chapter sits on story, when the reader left out the credits there because
    people talk behind them until they end (:func:`_without_scenes`); empty when it doesn't."""
    if chapter_ms is None or result.story_start_s is None or result.story_end_s is None:
        return ()
    if not result.story_start_s - rule_j.CHAPTER_AGREES_S <= chapter_ms / 1000.0 < result.story_end_s:
        return ()
    return (chapter_over_story(chapter_ms, duration_ms),)


def _nothing_found_basis(
    online_starts_ms: Sequence[int],
    server_sections_ms: Sequence[tuple[int, int | None]] = (),
    story_chapter_ms: int | None = None,
) -> str:
    """What a "nothing found" is based on (``detector_runs``): the look-back, the online credits starts the frames were
    read at again (:func:`_read_at_online_start`) and the servers' credits sections checked
    (:func:`_proven_server_sections`), so a file the online sources or a server give a start for later, or another
    one, is read again (:func:`credits_text_due`). Also the credits chapter found on story."""
    basis = LOOK_BACK_BASIS
    if online_starts_ms:
        basis += f"; online credits start at {', '.join(f'{ms} ms' for ms in online_starts_ms)}"
    if server_sections_ms:
        sections = ", ".join(
            f"{start_ms}-{'' if end_ms is None else end_ms} ms" for start_ms, end_ms in server_sections_ms
        )
        basis += f"; server credits sections at {sections}"
    if story_chapter_ms is not None:
        basis += f"; credits chapter at {story_chapter_ms} ms"
    return basis


def _basis(chapter_ms: int | None) -> str:
    """What an answer is based on (``detector_runs``): the look-back, and the credits chapter it was read against."""
    return LOOK_BACK_BASIS if chapter_ms is None else f"{LOOK_BACK_BASIS}; credits chapter at {chapter_ms} ms"


def _credits_limits_ms(rec: FileRecord, ctx: PipelineContext) -> tuple[int, int]:
    """``decide.credits_limits_ms`` for a file, with the user's windows."""
    return credits_limits_ms(
        is_episode=rec.season_key is not None,
        tv_window_s=ctx.settings.credits_tv_s,
        movie_window_s=ctx.settings.credits_movie_s,
    )


def credits_chapter_hint_ms(rec: FileRecord, ctx: PipelineContext) -> int | None:
    """The start of the credits chapter the decision rules would decide this file's credits from, when chapters are
    among the sources turned on: the detector reads the frames against it (``rule_j.chapter_moves_to``).

    Args:
        rec: The file.
        ctx: The job's context.

    Returns:
        The chapter's start in ms, or None (no sane credits chapter, or chapters are off).
    """
    if not rec.duration_ms or not ctx.settings.source_enabled(Source.CHAPTERS.value):
        return None
    window_ms, movie_cap_ms = _credits_limits_ms(rec, ctx)
    return credits_chapter_start_ms(
        ctx.store.get_evidence(rec.id),
        duration_ms=rec.duration_ms,
        is_movie=rec.is_movie,
        credits_window_ms=window_ms,
        movie_credits_max_from_end_ms=movie_cap_ms,
    )


def server_credits_sections_ms(rec: FileRecord, ctx: PipelineContext) -> tuple[tuple[int, int | None], ...]:
    """The servers' own credits sections for the reader to check (:func:`_proven_server_sections`), in start order.

    Every server credits marker turned on and made for this file (a stale one, made for an earlier file at this path, is
    left out), starting inside the file; an end at or past the file's end is None.

    Args:
        rec: The file.
        ctx: The job's context.

    Returns:
        ``(start_ms, end_ms)`` pairs, each once; empty for none or a file of unknown length.
    """
    if not rec.duration_ms:
        return ()
    sections = {
        (c.start_ms, None if c.end_ms is None or c.end_ms >= rec.duration_ms else c.end_ms)
        for c in ctx.store.get_evidence(rec.id)
        if c.type is MarkerType.CREDITS
        and c.source in SERVER_SOURCES
        and not c.stale
        and ctx.settings.source_enabled(Source.SERVER_MARKERS.value)  # an importer plugin's copies follow it
        and 0 <= c.start_ms < rec.duration_ms
    }
    return tuple(sorted(sections, key=lambda section: section[0]))


def online_credits_starts_ms(rec: FileRecord, ctx: PipelineContext) -> tuple[int, ...]:
    """Where the online sources turned on put an episode's credits start, for reading its frames there when its tail
    gave no roll (:func:`_read_at_online_start`), in the order to read them.

    Their middle answer, when all of them agree within the decision's tolerance. When every one of them may be timed on
    another release (``decide.timed_on_any_release``) and the file is 25 fps or film rate, that start on the file's own
    clock follows it (``speed.online_time_scale``, by the frame rate stored when the file was probed): the decision
    reads such an answer either way (``decide._on_file_clock``), and the two lie 4.3 % apart, over 50 s on a
    22-minute episode. Empty for a movie, a file of unknown length, no online answer, online answers that disagree (a
    guess between them could read a roll that is neither's); a start the decision refuses is left out: before the
    tail, or on an episode under 15 minutes before its second half.

    Args:
        rec: The file.
        ctx: The job's context.

    Returns:
        Milliseconds; empty for none.
    """
    if rec.season_key is None or not rec.duration_ms:
        return ()
    scale = online_time_scale(ctx.store.get_frame_rate(rec.id)[1])
    # A start past the end of the file can still be one on the file's clock: credits timed on the longer film-rate
    # release can start after a 25 fps file ends.
    agreeing = [
        c
        for c in ctx.store.get_evidence(rec.id)
        if c.type is MarkerType.CREDITS
        and c.source in ONLINE_SOURCES
        and ctx.settings.source_enabled(c.source.value)
        and 0 < c.start_ms
        and (c.start_ms < rec.duration_ms or (scale is not None and timed_on_any_release(c)))
    ]
    starts = sorted(c.start_ms for c in agreeing)
    if not starts or starts[-1] - starts[0] > CREDITS_START_TOLERANCE_MS:
        return ()
    start_ms = starts[len(starts) // 2]
    candidates = [start_ms]
    if scale is not None and all(timed_on_any_release(c) for c in agreeing):
        candidates.append(int(round(start_ms * scale)))
    tail_s = _tail_s(rec, ctx)
    # Inside the tail (the frames are read there) and no earlier than the decision keeps even when credit text and an
    # online start agree (``decide``'s ``credits_scan_window_ms``; the second half of an episode under 15 minutes).
    earliest_ms = max(
        frames.tail_start_s(rec.duration_ms, tail_s=tail_s) * 1000,
        earliest_credits_start_ms(
            rec.duration_ms, is_movie=False, credits_window_ms=int(tail_s * 1000), movie_credits_max_from_end_ms=0
        ),
    )
    return tuple(ms for ms in candidates if earliest_ms <= ms < rec.duration_ms)


def tail_length_s(
    *, is_episode: bool, duration_ms: int | None = None, tv_s: int | None = None, movie_s: int | None = None
) -> float:
    """How much of the end is read: the user's window for the file's kind, else :func:`frames.tail_length_s`'s default
    or the last ``TAIL_FRACTION`` of the file when that is longer.

    Args:
        is_episode: The file is a TV episode (a file of unknown kind is not).
        duration_ms: The file's duration, None when unknown (the default length then).
        tv_s: The user's window for episodes, None for Automatic.
        movie_s: The user's window for movies and files of unknown kind, None for Automatic.

    Returns:
        Seconds.
    """
    chosen = tv_s if is_episode else movie_s
    if chosen is not None:
        return float(chosen)
    default_s = frames.tail_length_s(is_episode=is_episode)
    if duration_ms is None:
        return default_s
    return max(default_s, duration_ms / 1000.0 * TAIL_FRACTION)


def _tail_s(rec: FileRecord, ctx: PipelineContext) -> float:
    """The tail length for a file (:func:`tail_length_s`). A file whose path names no episode (``season_key`` None) is a
    movie, as it is everywhere else."""
    return tail_length_s(
        is_episode=rec.season_key is not None,
        duration_ms=rec.duration_ms,
        tv_s=ctx.settings.credits_tv_s,
        movie_s=ctx.settings.credits_movie_s,
    )


def _earliest_start_s(rec: FileRecord, ctx: PipelineContext) -> float:
    """The earliest credits start the decision keeps for a file, from the same numbers the pipeline decides it with."""
    window_ms, movie_cap_ms = _credits_limits_ms(rec, ctx)
    earliest_ms = earliest_credits_start_ms(
        cast(int, rec.duration_ms),
        is_movie=rec.is_movie,
        credits_window_ms=window_ms,
        movie_credits_max_from_end_ms=movie_cap_ms,
    )
    return earliest_ms / 1000.0


def credits_answer_version(rec: FileRecord, ctx: PipelineContext) -> int:
    """The version a file's credit text answer is stored under, which depends on the window it was read from.

    Args:
        rec: The file.
        ctx: The job's context.

    Returns:
        :data:`CREDITS_TEXT_VERSION` when the user has no window for the file's kind, else that with the window added.
    """
    chosen = ctx.settings.credits_tv_s if rec.season_key is not None else ctx.settings.credits_movie_s
    return CREDITS_TEXT_VERSION if chosen is None else CREDITS_TEXT_VERSION + chosen * _WINDOW_VERSION_STEP


def credits_text_due(rec: FileRecord, ctx: PipelineContext) -> bool:
    """Whether a stored answer of this version is asked again anyway: a found start not read against the credits
    chapter the rules would decide from now (:func:`credits_chapter_hint_ms`; with chapters off or no such chapter, a
    found start is never asked again), a "nothing found" not yet read at the credits starts the online sources give the
    episode now (:func:`online_credits_starts_ms`; read there once per start, whenever it arrives), a "nothing found"
    that didn't check the servers' credits sections the file has now (:func:`server_credits_sections_ms`; once per set
    of sections), or a "nothing found" read when the look-back stopped after one step, on a file where a step after the
    first can be read now.

    A found start is otherwise the same answer: it had story before it within the one step, so the steps after it are
    never read. For "nothing found" nothing else can differ: where no step of 30 s or more fits between the first step
    and 30 s before the earliest start the decision keeps (:func:`_next_step_start`) -- every movie on Automatic, whose
    first step is all before its 900 s cap -- nothing more is read now. A file of unknown kind (no season, not a movie)
    reads the movie tail but has no cap, so it can be asked. Asked once: the answer it stores is based on
    :data:`LOOK_BACK_BASIS`.

    Args:
        rec: The file.
        ctx: The job's context.

    Returns:
        True when the detector should read the file again.
    """
    if not rec.duration_ms:
        return False
    run = ctx.store.get_detector_run(rec.id, Source.CREDITS_TEXT)
    stored = [row for row in ctx.store.evidence_rows(rec.id) if row.source is Source.CREDITS_TEXT]
    found = any(not row.found_nothing for row in stored)
    if found and run is not None and run.startswith(LOOK_BACK_BASIS):
        # Read again only against a chapter it wasn't read against: the chapter never changes the start, and a label
        # for a chapter the rules don't choose now moves nothing (``decide._text_moves_chapter`` matches its start).
        chapter_ms = credits_chapter_hint_ms(rec, ctx)
        return chapter_ms is not None and run != _basis(chapter_ms)
    if not stored or found:
        return False
    online_starts_ms = online_credits_starts_ms(rec, ctx)
    server_sections_ms = server_credits_sections_ms(rec, ctx)
    on_story = any(row.type is not None for row in stored)  # the answer that the file's credits chapter is story
    chapter_ms = credits_chapter_hint_ms(rec, ctx) if on_story else None
    if (online_starts_ms or server_sections_ms or chapter_ms is not None) and run != _nothing_found_basis(
        online_starts_ms, server_sections_ms, chapter_ms
    ):
        return True
    if run is not None and run.startswith(LOOK_BACK_BASIS):
        return False
    tail_start = frames.tail_start_s(rec.duration_ms, tail_s=_tail_s(rec, ctx))
    first_step_s = max(0.0, tail_start - rule_j.READ_BEFORE_TAIL_S)
    return tail_start > 0 and _next_step_start(first_step_s, _earliest_start_s(rec, ctx)) is not None


def credits_text_spec() -> LocalDetectorSpec:
    """The detector as the pipeline registers it: credits only, on a worker whenever it decodes, answers kept per file
    identity. It reads every file whose credits aren't locked, whoever decided them (``reads_every_answer``): only the
    file's own frames give its sections and first card, and a release's "Credits" chapter is often off the first card.
    A check read of a decided file that times out or stalls is not asked again at this version (``check_gave_up``).

    Returns:
        Its spec.
    """
    from ..pipeline import LocalDetectorSpec

    return LocalDetectorSpec(
        source=Source.CREDITS_TEXT,
        types=frozenset({MarkerType.CREDITS}),
        detect=detect_credits_text,
        version=CREDITS_TEXT_VERSION,
        version_of=credits_answer_version,
        version_step=_WINDOW_VERSION_STEP,
        due=credits_text_due,
        needs_worker=credits_text_needs_worker,
        failed_here=credits_text_failed_here,
        checks_chapters=True,
        reads_every_answer=True,
        check_gave_up=check_gave_up_signature,
    )
