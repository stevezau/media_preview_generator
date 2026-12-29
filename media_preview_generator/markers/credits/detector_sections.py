"""Every credits section of an ending: which stretches of text the words prove, and where each starts and ends."""

from __future__ import annotations

import dataclasses
import math
import os
from collections.abc import Callable, Sequence
from typing import TYPE_CHECKING, Any, cast

import numpy as np
from loguru import logger

from . import cards, credit_words, frames, roll_rule
from .detector_ends import section_end, small_text
from .detector_reads import (
    FILES_OWN_FAILURES,
    SECTION_READS,
    CreditsTextResult,
    Section,
    StepReader,
    read_picks,
    section_holding,
)
from .detector_rows import Proof, dense_rows, is_card
from .detector_scene import all_in_latin_letters, from_cards_before

if TYPE_CHECKING:
    pass


# A scene (lit frames without text) of this many seconds splits one credits section from the next (a mid-credits
# scene); a shorter one is a cut inside the same cards. Tuned on the development files; no two frame-checked credits
# sections of the truth sets are closer than this.
SCENE_MIN_S = 12.0
# An episode's roll no word proves in SECTION_READS frames, with a scene after it, is read this many times: the first,
# middle and last frame of real credits are often a legal line or a logo, while signs, captions and a scoreboard in
# the story prove nothing however often they are read.
SECTION_ROLL_READS = 10
# ... and is story when everyday words are read on at least this share of them. Credits in a script the reader can't
# read show next to none, and stay. Neither this share nor the card counts below have a recorded measurement.
SIGNS_SHARE = 0.5
# ... unless this many of them are cards of names, each naming other people: a cast list without a role on it.
SECTION_NAME_CARDS = 3
# A stretch without one card of a role over a name is still a section when this many different credit cards were read.
SECTION_CREDIT_CARDS = 2
# The dense read never reaches back further than this before the roll: a roll with a long film's tail before it would
# otherwise decode the whole tail at ``SECTION_FPS``.
SECTION_DENSE_MAX_S = 600.0
# The whole sections step (the dense decode, every card read and every refine) shares this one time limit, left out of
# the clock while paused like the look-back's. When it runs out the roll's answer stands without its sections.
SECTIONS_TIMEOUT_S = 240.0
# At most this many stretches are read for words, the ones nearest the roll's: a cost limit.
SECTION_MAX_STRETCHES = 6
# Words kept per section for the job log.
SECTION_WORDS = 3
# The roll's start may sit this much after its stretch's first text frame (the fade in before it). A convention.
ROLL_LEAD_S = 5.0
# The frames between two sections are read every this many seconds, at most BRIDGE_MAX_READS of them (gaps longer than
# that stay): the 320x180 decode that split them misses small or faint credits (a roll beside bloopers, names over a
# textured background), which the larger read sees. A mid-credits scene shows no text on a read, so it stays a gap.
# The most reads is a cost limit.
BRIDGE_STEP_S = SCENE_MIN_S  # no longer than it, or a scene that splits two sections falls between reads
BRIDGE_MAX_READS = 24
# A part of a server's section starting this close to the end of one of the answer's sections goes on from it: it joins
# it when most of its frames read as credit cards, proven or not.
JOIN_GAP_S = 1.0
READING_SECTIONS_PHASE = "Finding the credits sections…"


def read_on_sections(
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
    takes in the cards that open it right before it (:func:`from_cards_before`). The reads share
    ``SECTIONS_TIMEOUT_S``: when it runs out, what was read is kept and nothing more is started. Any other read that
    fails the way the sections' reading may keeps ``found`` as it was. A GPU that
    gives no frame at a read (past the last frame) reads no text there."""
    if not found.sections:
        return found
    name = os.path.basename(path)
    read = StepReader(path, decode=decode, read_text=read_text, show=show, phase=READING_SECTIONS_PHASE,
                       step="reading on past the credits sections", limit_s=SECTIONS_TIMEOUT_S).read  # fmt: skip

    try:
        sections = from_cards_before(_extended(list(found.sections), read, picture_end=picture_end, name=name),
                                      read, titles)  # fmt: skip
    except FILES_OWN_FAILURES:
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


def prove(times: Sequence[float], read: Callable[[float], list[str]], reads: int = SECTION_READS) -> Proof:
    """Read a stretch's frames in time order until it is proven a credits section, or every pick is read.

    A role word or two name lines are not proof (a documentary's lower third holds both): a stretch is proven by one
    card with a role line over a name line, by ``SECTION_CREDIT_CARDS`` different cards holding a role, or by two
    billing cards naming different people. Other cards of names alone prove nothing: signs, tickers and scoreboards
    read as names.
    """
    first_credit: float | None = None
    roles: list[str] = []
    names: list[str] = []
    role_cards: set[frozenset[str]] = set()
    billed: list[tuple[float, frozenset[str]]] = []
    first_billing: float | None = None
    cjk_line: str | None = None
    proven = False
    for at_s in read_picks(times, reads):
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
    return Proof(first_credit, proven, tuple(words), first_billing)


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


def _prove_roll(times: Sequence[float], read: Callable[[float], list[str]]) -> tuple[Proof, bool, bool]:
    """The stretch holding an episode's roll read at ``SECTION_ROLL_READS`` frames: what proves it, whether it is text
    of the story instead (signs, captions, a scoreboard): nothing proves it, and everyday words are read on at least
    ``SIGNS_SHARE`` of the frames; and whether it is in doubt: that many read everyday words or nothing at all. Lights
    and patterns taken for text read nothing, and so do credits in a script the reader can't read."""
    seen: dict[float, list[str]] = {}

    def read_once(at_s: float) -> list[str]:
        if at_s not in seen:
            seen[at_s] = read(at_s)
        return seen[at_s]

    proof = prove(times, read_once, SECTION_ROLL_READS)
    if proof.proven or _bills_people(list(seen.values())):
        return dataclasses.replace(proof, proven=True), False, False
    everyday = sum(credit_words.has_everyday_word(lines) for lines in seen.values())
    unread = sum(not lines for lines in seen.values())
    enough = SIGNS_SHARE * len(seen)
    return proof, everyday > 0 and everyday >= enough, everyday + unread >= enough


def find_sections(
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

    The frames before the roll are read at ``SECTION_FPS`` (:func:`dense_rows`), from the first keyframe with text
    (or the tail's start when none had any) to the roll's start, at most ``SECTION_DENSE_MAX_S`` of it, and joined with
    the rows already read. Every decode is at the size the answer was read at (``found.scale``). Stretches of
    text, split by scenes of ``SCENE_MIN_S`` (``roll_rule.stretches``), are each read for words (:func:`prove`), at most
    ``SECTION_MAX_STRETCHES`` of them, the ones nearest the roll's. A stretch is a section when the words prove it
    (:func:`prove`). The stretch holding the roll is a section whatever it reads, so nothing the roll found is lost,
    except a short run at the file's end (``roll_rule.short_end_run_only``) whose words don't prove it, and in an
    episode's story: text of its own (:func:`_prove_roll`), text that proves nothing when the reader can
    read the show's language (:func:`all_in_latin_letters`), and a stretch in doubt with proven credits after it. The
    last section the words prove then stands in for it.
    Its start moves earlier only to an earlier credit card of the same stretch, and never over prose the start was moved
    past.

    A section starts at its first credit card, refined at 1 fps back over the cards of the same stretch
    (``roll_rule.refine_start``). It ends where the roll ends when the roll's end lies in it, else at its last text
    frame (``roll_rule.credits_end``: refined at 1 fps, None when it runs to the file's end).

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

    The dense decode and every later read and refine share ``SECTIONS_TIMEOUT_S``. When it runs out nothing more is
    read, the sections already proven stay and so does the roll; with none proven yet, the timeout is raised.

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
    # Every read here is at a frame that was decoded, so a GPU giving none there failed and the read raises. Not at the
    # last one: with under half a second of picture left, FFmpeg gives no frame on any device.
    last_frame_s = max((row[0] for row in (*found.key_rows, *found.fine_rows, *found.end_rows)), default=math.inf)
    reader = StepReader(path, decode=decode, read_text=read_text, show=show, phase=READING_SECTIONS_PHASE,
                         step="finding the credits sections", limit_s=SECTIONS_TIMEOUT_S,
                         blank_from_s=last_frame_s - 1.0)  # fmt: skip
    read, time_left = reader.read, reader.time_left
    show(READING_SECTIONS_PHASE)

    def shown(rows: Sequence[roll_rule.Row]) -> list[roll_rule.Row]:
        return [row for row in roll_rule.without_overlays(rows, found.overlays) if row[0] >= floor_s]

    key = shown(found.key_rows)
    first_text = min((row[0] for row in key if row[1] > 0 and row[0] < roll_start), default=None)
    from_s = max(floor_s, tail_start_s if first_text is None else first_text, roll_start - SECTION_DENSE_MAX_S)
    dense = shown(dense_rows(path, from_s, roll_start, decode, scale=scale, timeout_s=time_left()))
    rows = sorted([*dense, *shown(found.fine_rows), *key, *shown(found.end_rows)], key=lambda row: row[0])

    def one_fps(start_s: float, end_s: float) -> list[roll_rule.Row]:
        rows = frames.decode_rows(path, **decode, start_s=start_s, length_s=end_s - start_s, keyframes_only=False,
                                  fps=1, scale=scale, timeout_s=time_left())  # fmt: skip
        return shown(rows if scale == 1 else small_text(rows, {}))

    def prove_roll(times: Sequence[float]) -> tuple[Proof, bool, bool]:
        proof, is_story, in_doubt = _prove_roll(times, read)
        # Credits in a script the reader can't read prove nothing and stay, but only a show in such a script has any. A
        # roll to the file's end can be names on both sides of a scene, so it goes only with proven credits after it.
        if not (proof.proven or is_story) and all_in_latin_letters(path, decode, timeout_s=time_left()):
            is_story, in_doubt = found.end_s is not None, True
        return proof, is_story, in_doubt

    sections: list[Section] = []
    holds_roll = False
    story_text = False
    doubtful: Section | None = None
    # A roll from only a short run at the file's end (``roll_rule.short_end_run_only``) is kept only where its words
    # prove it (:func:`prove`): a short card at the end (a "next time" card, a sign) leaves the same run.
    short = roll_rule.short_end_run_only(found.key_rows)
    spans = roll_rule.stretches(rows, scene_min_s=SCENE_MIN_S)
    timed_out = False

    def read_stretch(k: int) -> None:
        nonlocal holds_roll, story_text, doubtful
        first, last = spans[k]
        next_first_s = rows[spans[k + 1][0]][0] if k + 1 < len(spans) else math.inf
        has_roll = rows[first][0] - ROLL_LEAD_S <= roll_start <= rows[last][0]
        # The names over the episode's last scene can end the stretch that a roll read from its story began.
        roll_end_s = rows[last][0] if found.end_s is None else min(rows[last][0], found.end_s)
        times = [row[0] for row in rows[first : last + 1] if row[1] > 0]
        proof = prove(times, read)
        in_doubt = False
        if has_roll and short and not proof.proven:
            has_roll = False
        elif has_roll and is_episode and not proof.proven and roll_rule.keeps_a_scene_after(roll_end_s, duration_s):
            in_roll, story_text, in_doubt = prove_roll([at_s for at_s in times if at_s <= roll_end_s] or times)
            # The added reads tell whether the roll stays, never where it starts: captions of people with their jobs
            # ("Director of Beer") read as credits, and would pull the story between them into the section.
            proof = dataclasses.replace(in_roll, first_credit_s=proof.first_credit_s)
            has_roll = not story_text
        if not (proof.proven or has_roll):
            return
        start_s = roll_start
        card_s = proof.first_credit_s if proof.first_credit_s is not None or has_roll else proof.first_billing_s
        # A roll's start moves earlier only to an earlier credit card of its stretch, never back over the prose the
        # start was moved past (``prose_start_s``). A card within ``ROLL_LEAD_S`` of the roll is the roll's own first
        # card, whose start the roll's refine already found.
        if not has_roll or (card_s is not None and card_s < roll_start - ROLL_LEAD_S and found.prose_start_s is None):
            start_s = _section_start(rows, first, last, cast(float, card_s), one_fps)
            # The walk back steps over any text close enough; an epilogue card just before the credits is no card of
            # theirs, so a walk that lands on a sentence starts at the credit card instead.
            if start_s < cast(float, card_s) - roll_rule.REFINE_GAP_S and cards.is_sentence(read(start_s)):
                start_s = cast(float, card_s)
            start_s = min(start_s, roll_start) if has_roll else start_s
        holds_roll = holds_roll or has_roll
        end_s = section_end(rows, first, last, next_first_s, found, duration_s, one_fps)
        if end_s is not None and end_s <= start_s:
            # Only dark cards and three-box frames end a roll, so a stretch opening on a dark card and going on as one
            # or two lines over the picture would end on that card, before the section starts, and be dropped.
            end_s = rows[last][0]
        sections.append(Section(start_s, end_s, proof.words))
        doubtful = sections[-1] if in_doubt else doubtful

    for k in _nearest_the_roll(rows, spans, roll_start):
        try:
            read_stretch(k)
        except frames.DecodeTimeoutError as exc:
            if not sections:
                raise
            logger.warning("Kept the credits sections of {} found before time ran out: {}", name, exc)
            timed_out = True
            break
    if doubtful is not None and any(s.words and s.start_s > doubtful.start_s for s in sections):
        # Credits the reader can read follow after a scene, so a stretch it can't read is no credits in another script.
        sections.remove(doubtful)
        holds_roll, story_text = False, True
    roll_words: tuple[str, ...] = ()
    if not (holds_roll or short or story_text or timed_out) and is_episode and found.end_s is not None:
        if roll_rule.keeps_a_scene_after(found.end_s, duration_s):
            # No stretch holds the roll, so its own seconds are read.
            proof, story_text, _ = prove_roll([float(s) for s in range(math.ceil(roll_start), int(found.end_s) + 1)])
            roll_words = proof.words
    # Running out of time proves nothing: only what was read can take the roll away.
    no_roll = not holds_roll and (story_text or (short and not timed_out))
    if no_roll:
        logger.debug("{}: the text at {:.1f} s reads as no credits", name, roll_start)
        if not sections:
            return dataclasses.replace(found, start_s=None, end_s=None, sections=())
    elif not holds_roll:
        sections.append(Section(roll_start, found.end_s, roll_words))
    sections = _bridged(ordered_sections(sections), read, name)
    if not sections:
        return dataclasses.replace(found, start_s=None, end_s=None, sections=())
    roll = section_holding(sections, roll_start)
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
    """``sections`` (time order, from :func:`ordered_sections`) with each pair joined when the frames between them
    read as more credits: every read shows text and most of them are credit cards (:func:`is_card`). Pairs that touch
    (within ``JOIN_GAP_S``) join unread. The reads are ``BRIDGE_STEP_S`` apart and evenly spread, so a scene of that
    length always falls on one; a gap needing more than ``BRIDGE_MAX_READS`` stays. The
    sections' time limit running out stops the joining and keeps what is joined so far.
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
    read as credit cards (:func:`is_card`), read every ``BRIDGE_STEP_S`` at most ``BRIDGE_MAX_READS`` times: the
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
                    if (
                        i + 1 == len(out)
                        and end_s is not None
                        and not roll_rule.keeps_a_scene_after(end_s, picture_end)
                    ):
                        end_s = None
                    break
                if not is_card(read(at_s)):
                    break
                end_s = at_s
        except frames.DecodeTimeoutError as exc:
            logger.warning("Kept the credits sections of {} as far as they were read: {}", name, exc)
            out[i] = dataclasses.replace(section, end_s=end_s)
            break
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
        cards_read += is_card(lines)
    return cards_read > reads / 2


def _ends_before(end_s: float | None, other_s: float | None) -> bool:
    """Whether an end (None: the file's end) comes before another."""
    return end_s is not None and (other_s is None or end_s < other_s)


def _nearest_the_roll(rows: Sequence[roll_rule.Row], spans: Sequence[tuple[int, int]], roll_start: float) -> list[int]:
    """The indices of the ``SECTION_MAX_STRETCHES`` stretches nearest the one holding the roll, in time order (the
    earlier stretch first on a tie)."""
    holding = next(
        (k for k, (first, last) in enumerate(spans) if rows[first][0] - ROLL_LEAD_S <= roll_start <= rows[last][0]),
        sum(1 for first, _ in spans if rows[first][0] < roll_start),
    )
    nearest = sorted(range(len(spans)), key=lambda k: (abs(k - holding), k))[:SECTION_MAX_STRETCHES]
    return sorted(nearest)


def ordered_sections(sections: Sequence[Section]) -> list[Section]:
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
    rows: Sequence[roll_rule.Row],
    first: int,
    last: int,
    card_s: float,
    one_fps: Callable[[float, float], list[roll_rule.Row]],
) -> float:
    """A section's start: its first credit card at ``card_s``, walked back at 1 fps over the cards of the same stretch
    (``roll_rule.refine_start``), not before the stretch's first frame less one step of that walk.

    One walk reads ``roll_rule.REFINE_BEFORE_S``; a walk that reaches its window's start walks on from there, so a
    stretch whose first role card is read minutes into it (names fading in and out on black before the crew's cards)
    starts where its cards do."""
    floor_s = rows[first][0] - roll_rule.REFINE_GAP_S
    at_s = card_s
    start_s: float | None = None
    for _ in range(SECTION_START_WALKS):
        index = min(range(first, last + 1), key=lambda i: abs(rows[i][0] - at_s))
        coarse = roll_rule.Coarse(index, last, rows[index][0])
        window_s = max(0.0, coarse.pts_s - roll_rule.REFINE_BEFORE_S)
        fine = one_fps(window_s, coarse.pts_s + roll_rule.REFINE_AFTER_S)
        walked_s = max(roll_rule.refine_start(rows, coarse, fine), floor_s)
        if start_s is not None and walked_s >= start_s:
            break
        start_s = walked_s
        if walked_s > window_s + roll_rule.REFINE_GAP_S or walked_s <= floor_s:
            break
        at_s = walked_s
    return cast(float, start_s)
