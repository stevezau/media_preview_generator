"""Scenes around the names: what plays behind them, and the title cards a section opens on."""

from __future__ import annotations

import dataclasses
import os
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, NamedTuple, cast

import numpy as np
from loguru import logger

from ...media.ffprobe import AudioStream, ProbeError, ProbeStalledError, audio_streams, ffprobe_path_for
from ...subprocesses.freeze import Freeze
from ...voice import analyze as voice_analyze
from ...voice.analyze import VoiceCancelled, VoiceError, VoiceNoDecoder
from ...voice.tracks import language_key
from ..changes import Step
from ..job_log import clock
from . import cards, credit_words, final_scene, frames, roll_rule
from .detector_ends import small_text
from .detector_reads import CreditsTextResult, Section

if TYPE_CHECKING:
    pass


# How far back a credits section's start looks for the cards that open it (:func:`from_cards_before`): 12 s, in steps
# short enough that a card of a couple of seconds can't fall between two reads.
TITLE_BEFORE_STEP_S = 1.5
TITLE_BEFORE_READS = 8
# How far past the credits start the end of a scene under the names is looked for, and the time limit of that step.
FINAL_SCENE_TIMEOUT_S = 120.0
CHECKING_SCENE_PHASE = "Checking whether a scene is still playing…"


def without_scenes(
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

    def time_left() -> float:
        left_s = deadline - freeze.clock()
        if left_s <= 0:
            raise frames.DecodeTimeoutError(f"checking for scenes of {name} ran past {FINAL_SCENE_TIMEOUT_S:g} s")
        return left_s

    kept: list[Section] = []
    roll_start_s = found.start_s
    scene_start_s: float | None = None
    story_spans: list[tuple[float, float]] = []
    checked: list[Step] = []
    for section in sections:
        end_s = picture_end if section.end_s is None else section.end_s
        try:
            scene = _scene_under(path, section.start_s, end_s, found, decode, show, time_left, checked)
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
            story_spans.append((section.start_s, end_s))
        if holds_roll:
            scene_start_s = section.start_s if stays else None
            roll_start_s = max(cast(float, found.start_s), start_s) if stays else None
    if checked:
        found = found.through(*checked)
    if len(kept) == len(sections) and all(new is old for new, old in zip(kept, sections, strict=True)):
        return found
    if not kept:
        roll_start_s = roll_end_s = None
    elif roll_start_s is None:
        roll_start_s, roll_end_s = kept[-1].start_s, kept[-1].end_s
    else:
        roll_end_s = found.end_s
    return dataclasses.replace(found, start_s=roll_start_s, end_s=roll_end_s, sections=tuple(kept),
                               scene_start_s=scene_start_s, story_spans=tuple(story_spans))  # fmt: skip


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
    checked: list[Step],
) -> _Scene | None:
    """The story the names from ``start_s`` to ``end_s`` are shown over, or None for none.

    The picture is read at 1 fps for where footage gives way to cards (``final_scene.scene_end``), or to names on a
    panel of their own beside it (``final_scene.panel_start``), then the sound up to there for people talking
    (``final_scene.is_spoken``). With little talk, the seconds before the names tell whether the scene playing there
    goes on (``final_scene.carries_on``) and the text whether the names are captions on it
    (``final_scene.shows_pages``), but only when credits are left after it: at the end of a file that also fits a
    documentary's closing montage. Credits that open on cards or a panel, and names over a backdrop or a montage with
    music, hold no scene.

    ``checked`` gets ``Step.SCENE`` once the names are over a picture: every rule from there on is that step's.
    """
    length_s = min(final_scene.LOOKED_AT_S, end_s - start_s)
    if length_s < final_scene.MIN_SCENE_S:
        return None
    show(CHECKING_SCENE_PHASE)

    def seconds(from_s: float, for_s: float) -> tuple[list[np.ndarray], list[final_scene.Look]]:
        planes: list[np.ndarray] = []
        looks: list[final_scene.Look] = []

        def see(shown: np.ndarray) -> list[tuple[roll_rule.Box, ...]]:
            planes.extend(frame[: frames.FRAME_H].copy() for frame in shown)
            looks.extend(final_scene.look(frame) for frame in shown)
            return [() for _ in shown]

        frames.decode_rows(path, **{**decode, "detect_boxes": see}, start_s=from_s, length_s=for_s,
                           keyframes_only=False, skip_non_ref=True, fps=1, with_colour=True,
                           timeout_s=time_left())  # fmt: skip
        return planes, looks

    # Most credits open on cards: a few seconds tell, and the rest isn't decoded. One more second tells whether the last
    # of them is a night scene or a fade.
    opening, _ = seconds(start_s, min(length_s, final_scene.OPENING_S + 1))
    if final_scene.opens_on_cards(final_scene.shows_cards(opening)):
        return None
    planes, looks = seconds(start_s, length_s)
    scene_s = final_scene.scene_end(final_scene.shows_cards(planes))
    if scene_s is None:
        return None
    checked.append(Step.SCENE)
    # At the size the credits were found at: the smaller one boxes no small names, and their panel or page is missed.
    rows = frames.decode_rows(path, **decode, start_s=start_s, length_s=float(scene_s), keyframes_only=False,
                              skip_non_ref=True, fps=1, scale=found.scale, timeout_s=time_left())  # fmt: skip
    rows = rows if found.scale == 1 else small_text(rows, {})
    names = [roll_rule.boxes_of(row) for row in roll_rule.without_overlays(rows, found.overlays)]
    panel_s = final_scene.panel_start(final_scene.on_panels(planes[:scene_s], names))
    if panel_s is not None:
        scene_s = panel_s
        if scene_s < final_scene.MIN_SCENE_S:
            return None
    if final_scene.is_spoken(_speech(path, start_s, scene_s, decode, timeout_s=time_left())):
        return _Scene(scene_s, spoken=True)
    if len(planes) - scene_s < final_scene.MIN_CREDITS_LEFT_S:
        return None
    before_s = min(start_s, float(final_scene.BEFORE_S))
    if before_s <= final_scene.BEFORE_GAP_S:
        return None
    _, before = seconds(start_s - before_s, before_s - final_scene.BEFORE_GAP_S)
    if not final_scene.carries_on(before, looks[:scene_s]):
        return None
    return None if final_scene.shows_pages(names[:scene_s]) else _Scene(scene_s, spoken=False)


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


def all_in_latin_letters(path: str, decode: dict[str, Any], *, timeout_s: float) -> bool:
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


def from_cards_before(
    sections: list[Section], read: Callable[[float], list[str]], titles: frozenset[str]
) -> list[Section]:
    """``sections`` with each (mid-credits and after-credits ones too) starting at the cards that open it when they show
    right before it, with only frames without words between: the file's own title card (Sons of Anarchy: its logo,
    black, then the cast) or a card that opens credits (:func:`_opens_credits`: "WRITTEN & DIRECTED BY", a cast
    heading). Read every ``TITLE_BEFORE_STEP_S`` back for ``TITLE_BEFORE_READS`` reads, after the section before it,
    stopping at a frame with other words; the earliest such frame is the start. The sections' time limit running out
    keeps the starts moved so far."""
    walked: list[Section] = []
    for i, section in enumerate(sections):
        floor_s = max((s.end_s for s in sections if s.end_s is not None and s.end_s <= section.start_s), default=0.0)
        lead_s = None
        try:
            for k in range(1, TITLE_BEFORE_READS + 1):
                at_s = section.start_s - TITLE_BEFORE_STEP_S * k
                if at_s <= floor_s:
                    break
                lines = read(at_s)
                if credit_words.shows_title_start(lines, titles) or _opens_credits(lines):
                    lead_s = at_s
                elif lines:
                    break
        except frames.DecodeTimeoutError:
            logger.debug("Stopped looking for opening cards: the time limit ran out")
            walked.append(section if lead_s is None else dataclasses.replace(section, start_s=lead_s))
            return [*walked, *sections[i + 1 :]]
        walked.append(section if lead_s is None else dataclasses.replace(section, start_s=lead_s))
    return walked


def _opens_credits(lines: list[str]) -> bool:
    """Whether a card is one credits open with: a role over a name, a role read as "... by" ("WRITTEN & DIRECTED BY MIKE
    MILLS", "WRITTEN BY" over a name too faint to read), a staff card in Japanese, Chinese or Korean
    (:func:`credit_words.cjk_staff_card`), billing, characters beside their actors, or a roll of names. A role word
    alone ("DIRECTOR") is a door's sign as often."""
    if cards.is_sentence(lines):
        return False
    roles = credit_words.roles_in(lines)
    return (
        credit_words.role_then_name(lines)
        or any(role.endswith(" by") for role in roles)
        or credit_words.cjk_staff_card(lines)
        or cards.is_billing(lines)
        or credit_words.is_cast_list(lines)
        or is_name_roll(lines)
    )


def is_name_roll(lines: list[str]) -> bool:
    """A roll of names that is no dedication: the names under one are no credits, however many it lists."""
    return cards.is_roll(lines) and not credit_words.is_dedication(lines)
