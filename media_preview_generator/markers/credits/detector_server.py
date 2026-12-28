"""The servers' credits sections the answer doesn't cover, read and kept when their words prove them."""

from __future__ import annotations

import dataclasses
import functools
import math
import os
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, Any

import numpy as np
from loguru import logger

from . import cards, credit_words, frames
from .detector_reads import (
    FILES_OWN_FAILURES,
    SERVER_SECTION,
    CreditsTextResult,
    ReadKind,
    Section,
    StepReader,
    section_holding,
)
from .detector_rows import is_card
from .detector_scene import is_name_roll
from .detector_sections import JOIN_GAP_S, SCENE_MIN_S, SECTION_CREDIT_CARDS, SECTION_WORDS, ordered_sections, prove

if TYPE_CHECKING:
    pass


# A server's credits section the reader's sections don't cover is read at this many frames, spread across it, and kept
# when their words prove it (:func:`_proven_server_sections`); every read shares one time limit. The count, and the
# shortest part below, are cost limits with no recorded measurement.
SERVER_SECTION_READS = 5
# A part of a server's section shorter than this isn't read: a fade's tail beside one of the answer's sections.
SERVER_PART_MIN_S = 5.0
# A proven server section starts at its first credit card: the frames between the server's start and the first card
# read are halved this many times to find it.
SERVER_START_HALVINGS = 3
SERVER_SECTIONS_TIMEOUT_S = 60.0


def with_server_sections(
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
    found = found.through(kind.recorded_as)
    try:
        return _proven_server_sections(path, found, server_sections_s, decode=decode, read_text=read_text, show=show,
                                       earliest_start_s=earliest_start_s, titles=titles, edges_s=edges_s,
                                       timeout_s=timeout_s, kind=kind)  # fmt: skip
    except FILES_OWN_FAILURES:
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
    :func:`prove` proves it, or two of its cards list characters beside their actors (:func:`_cast_cards`): from its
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
        edges_s: Where each episode but the last of a file holding several ends (:func:`decide_model.part_edges_ms`): a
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
    reader = StepReader(path, decode=decode, read_text=read_text, show=show, phase=kind.phase,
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
                proof = prove(picks, read, reads)
                goes_on = any(s.end_s is not None and abs(s.end_s - piece_s) <= JOIN_GAP_S for s in sections)
                # A part going on from the answer's section needs only to look like its cards (a cast list of names
                # beside characters holds no role); one standing alone needs the words' proof, or two cards of
                # characters beside their actors.
                if kind.needs_role and proof.first_credit_s is None:
                    continue
                if not (
                    proof.proven
                    or _cast_cards(picks, read) >= SECTION_CREDIT_CARDS
                    or (goes_on and sum(is_card(read(at_s)) for at_s in picks) > len(picks) / 2)
                ):
                    # A part no card proves may still hold the film's own end title card ("I CAN ONLY IMAGINE 2"
                    # before an epilogue): kept from that card to a step past its last pick.
                    if title := _title_card(piece_s, piece_end_s, picks, step_s, read, titles):
                        added.append(title)
                    continue
                # A part going on from a section starts where it does only when its cards do (no scene in between).
                if goes_on:  # a continuation starts with its first card, names beside characters or not
                    card_s = piece_s if is_card(read(picks[0])) else _first_card_s(piece_s, picks, read, is_card)
                else:
                    card_s = _first_card_s(piece_s, picks, read, _starts_section)
                if kind.ends_at_last_card:
                    piece_end_s = [at_s for at_s in picks if is_card(read(at_s))][-1] + step_s
                elif piece_end_s is not None and not runs_into_answer:
                    piece_end_s = _last_card_end_s(piece_end_s, picks, step_s, read)
                added.append(Section(card_s, piece_end_s, proof.words))
    except frames.DecodeTimeoutError as exc:
        logger.warning("Checked only part of {} of {}: {}", kind.name, name, exc)
        if kind.flags_unread:
            found = dataclasses.replace(found, server_sections_unread=True)
    if not added:
        return found
    merged = _joined(ordered_sections([*sections, *added]), added)
    logger.debug("{}: credits sections with {} {}", name, kind.name, [(s.start_s, s.end_s, s.words) for s in merged])
    roll = merged[0] if found.start_s is None else section_holding(merged, found.start_s)
    if roll is None:
        return dataclasses.replace(found, sections=tuple(merged))
    return dataclasses.replace(found, start_s=roll.start_s, end_s=roll.end_s, sections=tuple(merged))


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
    cards_at = [i for i, at_s in enumerate(picks) if is_card(read(at_s))]
    if not cards_at or not any(cards.is_sentence(read(at_s)) for at_s in picks[cards_at[-1] + 1 :]):
        return end_s
    return picks[cards_at[-1]] + step_s


def _starts_section(lines: list[str]) -> bool:
    """Whether a card can start a server's section: a credit card holding a role, a billing card, characters beside
    their actors, or a roll of names (Society of the Snow's cast, character and actor read as one line). A few names, a
    title or a dedication ("EN MEMORIA DE", however many names it lists) come before credits as often as on them."""
    is_role_card = cards.card_kind(lines) is cards.CardKind.CREDIT and credit_words.has_role(lines)
    return is_role_card or is_name_roll(lines) or cards.is_billing(lines) or credit_words.is_cast_list(lines)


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
    if any(cards.is_sentence(read(at_s)) for at_s in picks[shown[-1] + 1 :]):
        end_s = picks[shown[-1]] + step_s
    return Section(card_s, end_s, tuple(read(picks[shown[0]]))[:SECTION_WORDS])


def _cast_cards(picks: Sequence[float], read: Callable[[float], list[str]]) -> int:
    """How many different cards among ``picks`` list characters beside their actors (:func:`credit_words.is_cast_list`):
    one card read at two moments counts once."""
    return len({frozenset(lines) for at_s in picks if credit_words.is_cast_list(lines := read(at_s))})


def _first_card_s(
    start_s: float,
    picks: Sequence[float],
    read: Callable[[float], list[str]],
    starts: Callable[[list[str]], bool],
) -> float:
    """Where a proven server section's first credit card shows: a server starts a section at its first text, which may
    be a title card, a dedication or the story's last caption. Between the server's start and the first pick holding a
    card that can start one (:func:`_starts_section`), the frame halfway is read ``SERVER_START_HALVINGS`` times,
    keeping the earlier half while it holds one."""
    first = next((i for i, at_s in enumerate(picks) if starts(read(at_s))), len(picks) - 1)
    before_s, card_s = (start_s if first == 0 else picks[first - 1]), picks[first]
    for _ in range(SERVER_START_HALVINGS):
        middle_s = (before_s + card_s) / 2
        if starts(read(middle_s)):
            card_s = middle_s
        else:
            before_s = middle_s
    return card_s
