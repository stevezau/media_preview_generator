"""Titles told apart from what other episodes and seasons already have as their intro, by sound and by pictures."""

from __future__ import annotations

import itertools
import os
from collections.abc import Iterable, Sequence
from typing import TYPE_CHECKING, NamedTuple

import numpy as np

from ..credits.credit_words import title_keys
from ..decide import (
    KNOWN_PICTURES_REASON,
    KNOWN_TITLES_REASON,
    LATE_INTRO_NOTE,
    LISTED_CHAPTER_REASON,
    LISTED_TITLES_REASON,
)
from ..decide_agreement import INTRO_END_TOLERANCE_MS
from ..decide_sources import MIN_SEASON_OPENINGS
from ..models import Candidate, Marker, MarkerType, Source
from ..speed import play_alike, playback_speed
from . import POINT_S, matcher, season_files, title_pictures
from .matcher import IntroSegment, Run
from .season_files import season_and_episode
from .season_matching import FILE_START_S, mostly_silence, opens_like_a_logo, told_like_a_logo
from .season_members import (
    MIN_KNOWN_TITLES_S,
    cached_points,
    current_record,
    intro_decided_for,
    intro_pictures,
    intros_known,
    longest_in_step,
    season_cant_say,
    season_intros,
    stored_pictures,
)
from .season_openings import KEEP_STORED_TIMES_MS, MIN_HEARD_RUN_S
from .season_titles import LATER_TITLES_WITHIN_S, PIECE_END_TOLERANCE_S

if TYPE_CHECKING:
    from ..pipeline_context import PipelineContext
    from ..store_rows import FileRecord

# How much of another episode's intro must be heard for it to tell this one's titles (:func:`known_titles`): a presenter
# can talk over the rest (Top Gear S13E03). Less is enough to within ``THEIR_END_TOLERANCE_S`` of their end where online
# sources list titles that end there (:func:`ending_as_known_titles`), and in a file that opens inside them
# (:func:`_opens_inside`), when it is this share of what the file plays until then. Of 516 titles cut to their last
# 12-19 s that finds 410 with the right end, half of theirs alone 68; of 5,071 files without an intro it gave four one,
# none of them wrong. A fifth of it also took a scene before an anime's title card.
KNOWN_TITLES_SHARE = 0.5
THEIR_END_TOLERANCE_S = 2.0
OPENS_INSIDE_SHARE = 0.25
# And in a file that plays them without the clips others have in their middle (:func:`_without_their_middle`): how soon
# their end must follow what it plays of them before.
STRAIGHT_ON_S = 2.0
# The ``fingerprints`` window of an episode's pictures where its titles can be.
OPENING_PICTURES = "pictures"
# How much another episode's titles may differ in length from a listing and still be those listed
# (:func:`ending_as_known_titles`): a listed time is some seconds off at either end.
LISTED_LENGTH_TOLERANCE_MS = 5_000


def known_titles(ctx: PipelineContext, rec: FileRecord) -> Candidate | None:
    """The titles of an episode no other rule finds an intro in, as at least two other episodes of the show have them as
    theirs: this one plays the same sound in its first 10 minutes. Where only those episodes have their titles listed,
    in chapters, or at a place their season shares, nothing in this file tells them.

    An intro told this way before stays while they can't say (:func:`season_cant_say`), or one of them still has it.
    It goes when theirs were corrected. A forced run only counts what they tell now.

    Args:
        ctx: The job's context.
        rec: The file.

    Returns:
        Season audio's answer: from where two of them start to share its sound, to where the most of them end alike.
        None when they don't, or the file has no fingerprint yet.
    """
    if rec.season_key is None or season_and_episode(rec.canonical_path) is None:
        return None
    compared, heard = known_titles_heard(ctx, rec)[:2]
    return _told_by_others(ctx, rec, KNOWN_TITLES_REASON, where_two_agree(heard), compared, heard)


def _told_by_others(
    ctx: PipelineContext,
    rec: FileRecord,
    reason: str,
    told: tuple[int, int] | None,
    compared: int,
    found: Sequence[tuple[float, float]],
) -> Candidate | None:
    """What other episodes tell of an episode's titles now, or told before (:func:`known_titles` says when that stays).

    Args:
        ctx: The job's context.
        rec: The file.
        reason: What the decision of an intro told this way starts with.
        told: The titles they tell now, in ms.
        compared: How many of them were compared.
        found: Where each of them has its titles in this file, in seconds.
    """
    before = intro_decided_for(ctx, rec, reason)
    if told is not None:
        start_ms, end_ms = told
        moved = before is None or max(abs(start_ms - before.start_ms), abs(end_ms - before.end_ms))
        if before is None or moved >= KEEP_STORED_TIMES_MS:
            return Candidate(MarkerType.INTRO, start_ms, end_ms, Source.SEASON_AUDIO, shows_name=True)
    elif before is None or (
        not season_cant_say(ctx, rec, compared)
        and all(abs(end_s * 1000 - before.end_ms) > INTRO_END_TOLERANCE_MS for _start_s, end_s in found)
    ):
        return None
    return Candidate(MarkerType.INTRO, before.start_ms, before.end_ms, Source.SEASON_AUDIO, shows_name=True)


class _Pictured(NamedTuple):
    """The season's other intros compared with an episode's pictures: how many were, and where it shows each."""

    compared: int
    shown: list[title_pictures.Shown]

    def told(self) -> tuple[int, int] | None:
        """The titles, in ms: where two of them agree, or the one it shows nearly all of. None when none tells."""
        if (agreed := where_two_agree([at[:2] for at in self.shown])) is not None:
            return agreed
        alone = [
            at
            for at in self.shown
            if at.share >= title_pictures.ALONE_SHARE and at.shown_s >= title_pictures.ALONE_SHOWN_S
        ]
        best = max(alone, key=lambda at: at.shown_s, default=None)
        return None if best is None else (round(best.start_s * 1000), round(best.end_s * 1000))


def compared_by_pictures(
    ctx: PipelineContext, rec: FileRecord, intros: Iterable[tuple[str, Marker]] | None = None
) -> _Pictured:
    """Where an episode shows the pictures of the season's other intros, as far as both were read."""
    if (own := stored_pictures(ctx, rec, OPENING_PICTURES)) is None:
        return _Pictured(0, [])
    compared, shown = 0, []
    for path, intro in season_intros(ctx, rec) if intros is None else intros:
        other = current_record(ctx, path)
        if other is None or (pictures := intro_pictures(ctx, other, intro)) is None:
            continue
        compared += 1
        if (at := title_pictures.titles_shown(own[2], pictures)) is not None:
            at = at._replace(start_s=at.start_s + own[0], end_s=at.end_s + own[0])
            if not opens_like_a_logo(at.start_s, at.end_s) and at.end_s - at.start_s >= MIN_KNOWN_TITLES_S:
                shown.append(at)
    return _Pictured(compared, shown)


def pictured_titles(ctx: PipelineContext, rec: FileRecord) -> Candidate | None:
    """The titles of an episode as :func:`known_titles`, told by their pictures: a presenter talks over their sound, or
    this file has other music. They stay as those do.

    Args:
        ctx: The job's context.
        rec: The file.

    Returns:
        Season audio's answer; None when they tell none, or the pictures weren't read yet.
    """
    memo = ctx.run_memo(rec.canonical_path)
    if "pictured titles" not in memo:
        memo["pictured titles"] = compared_by_pictures(ctx, rec)
    pictured: _Pictured = memo["pictured titles"]
    shown = [at[:2] for at in pictured.shown]
    return _told_by_others(ctx, rec, KNOWN_PICTURES_REASON, pictured.told(), pictured.compared, shown)


def show_names(ctx: PipelineContext) -> set[str]:
    """The names of the library's shows (``credit_words.title_keys``), those of deleted ones too."""
    return {name for folder in ctx.store.season_keys() for name in title_keys(os.path.join(folder, "-"))}


def where_two_agree(
    heard: Sequence[tuple[float, float]], at_least: int = MIN_SEASON_OPENINGS
) -> tuple[int, int] | None:
    """Titles heard in other episodes, in ms: from where two of them start to share their sound, to where the most of
    them end alike. None when no two (``at_least``) do."""
    alike = max(
        ([span for span in heard if abs(span[1] - end_s) <= PIECE_END_TOLERANCE_S] for _start_s, end_s in heard),
        key=len,
        default=[],
    )
    if len(alike) < at_least:
        return None
    start_s, end_s = sorted(alike)[MIN_SEASON_OPENINGS - 1][0], float(np.median([end_s for _start_s, end_s in alike]))
    return round(start_s * 1000), round(end_s * 1000)


def _without_promo(heard: list[tuple[float, float]], only_part_of: int) -> list[tuple[float, float]]:
    """``heard`` without a short opening that is only the smaller part of more episodes' intros (``only_part_of``) than
    have it as theirs: a channel's promo that people took for the intro of a few episodes opens the longer ones of the
    others (The Simpsons)."""
    told = where_two_agree(heard)
    if told is None or not told_like_a_logo(told):
        return heard
    others = [span for span in heard if abs(span[1] - told[1] / 1000) > PIECE_END_TOLERANCE_S]
    return others if len(heard) - len(others) < only_part_of else heard


def decided_listed(ctx: PipelineContext, rec: FileRecord, *, late: bool) -> Marker | None:
    """The file's stored intro that the other episodes' sound of a listing decided, when it is one after 35% of the file
    (``late``) or before it (otherwise)."""
    before = intro_decided_for(ctx, rec, LISTED_TITLES_REASON, LISTED_CHAPTER_REASON)
    if before is None or (LATE_INTRO_NOTE in ctx.store.get_decisions(rec.id)[MarkerType.INTRO].reason) != late:
        return None
    return before


class _KnownTitles(NamedTuple):
    """How many other episodes' intros an episode was compared with, where it plays each it has, and for those it only
    plays the end of, where that ends here and how long the whole is."""

    compared: int
    heard: list[tuple[float, float]]
    ends: list[tuple[float, float]]


def known_titles_heard(ctx: PipelineContext, rec: FileRecord) -> _KnownTitles:
    """:func:`_compared_with_known_titles`, once per run of the file."""
    memo = ctx.run_memo(rec.canonical_path)
    if "known titles" not in memo:
        memo["known titles"] = _compared_with_known_titles(ctx, rec)
    return memo["known titles"]


def _compared_with_known_titles(ctx: PipelineContext, rec: FileRecord) -> _KnownTitles:
    own = cached_points(ctx, rec)
    if own is None:
        return _KnownTitles(0, [], [])
    own, speed = own[: round(LATER_TITLES_WITHIN_S / POINT_S)], playback_speed(ctx.store.get_frame_rate(rec.id)[1])

    def sound_of(other: FileRecord, intro: Marker) -> np.ndarray | None:
        points = cached_points(ctx, other)
        if points is None:
            return None
        titles = points[round(intro.start_ms / 1000 / POINT_S) : round(intro.end_ms / 1000 / POINT_S)]
        return titles if len(titles) * POINT_S >= MIN_KNOWN_TITLES_S else None

    same_speed: list[tuple[tuple[int, int], FileRecord, Marker]] = []
    unsure: list[tuple[tuple[int, int], FileRecord, Marker]] = []
    for episode, path, intro in intros_known(ctx, rec):
        if (other := current_record(ctx, path)) is not None:
            theirs = playback_speed(ctx.store.get_frame_rate(other.id)[1])
            if play_alike(theirs, speed):
                (same_speed if theirs == speed else unsure).append((episode, other, intro))
    known: dict[tuple[int, int], np.ndarray] = {}
    # As many of each: a 59.94 fps file only matches others at 59.94 where the rest play at 25 (Peppa Pig), and a 29.97
    # fps one the film-rate episodes nearest it (Pokémon).
    for at_speed in (same_speed, unsure):
        enough = len(known) + season_files.MAX_GROUP_EPISODES
        for episode, other, intro in at_speed:
            if len(known) == enough:
                break
            if episode not in known and (titles := sound_of(other, intro)) is not None:
                known[episode] = titles
    if len(known) < MIN_SEASON_OPENINGS:
        return _KnownTitles(len(known), [], [])
    heard: list[tuple[float, float]] = []
    told_by_part: list[tuple[float, float]] = []
    ends: list[tuple[float, float]] = []
    only_part_of = 0
    for titles in known.values():
        shared, titles_s = matcher.pair_runs(own, titles, MIN_HEARD_RUN_S), len(titles) * POINT_S
        runs = longest_in_step(shared)
        if not runs:
            continue
        heard_s = sum(run.a_end_s - run.a_start_s for run in runs)
        to_their_end = titles_s - max(run.b_end_s for run in runs) <= THEIR_END_TOLERANCE_S
        if to_their_end:
            ends.append((max(run.a_end_s for run in runs), titles_s))
        if heard_s < MIN_KNOWN_TITLES_S:
            continue
        start_s, end_s = min(run.a_start_s for run in runs), max(run.a_end_s for run in runs)
        if heard_s >= KNOWN_TITLES_SHARE * titles_s:
            found = heard
        elif to_their_end and _opens_inside(runs, titles_s):
            found, start_s = told_by_part, 0.0
        else:
            only_part_of += 1
            if (straight := _without_their_middle(shared, titles_s)) is None:
                continue
            found, (start_s, end_s) = told_by_part, straight
        if not mostly_silence(own, IntroSegment(start_s, end_s, 0)):
            found.append((start_s, end_s))
    heard = _without_promo(heard, only_part_of)
    # Some episodes' intros hold a recap before the titles (Warrior): a file opens inside those too.
    return _KnownTitles(len(known), heard if where_two_agree(heard) else [*heard, *told_by_part], ends)


def _opens_inside(runs: Sequence[Run], titles_s: float) -> bool:
    """Whether a file opens inside titles of this length: what it shares with them isn't their start, as a logo or a
    channel's promo is, and ends sooner than they are long."""
    end_s, heard_s = max(run.a_end_s for run in runs), sum(run.a_end_s - run.a_start_s for run in runs)
    return (
        min(run.b_start_s for run in runs) >= FILE_START_S
        and end_s <= titles_s + THEIR_END_TOLERANCE_S
        and heard_s >= OPENS_INSIDE_SHARE * end_s
    )


def _without_their_middle(shared: Sequence[Run], titles_s: float) -> tuple[float, float] | None:
    """Where a file plays titles of this length straight through that elsewhere have clips from the episode in their
    middle (Top Gear): a stretch of theirs, and right after it the one they end with. None when it doesn't, as with a
    logo or a promo, which is their start only."""
    for first, last in itertools.permutations(shared, 2):
        gap_s, theirs_s = last.a_start_s - first.a_end_s, last.b_start_s - first.b_end_s
        to_their_end = titles_s - last.b_end_s <= THEIR_END_TOLERANCE_S
        if to_their_end and 0 <= gap_s <= STRAIGHT_ON_S and theirs_s > gap_s + 1:
            return first.a_start_s, last.a_end_s
    return None


def ending_as_known_titles(ends: Sequence[tuple[float, float]], listed: tuple[int, int]) -> tuple[int, int] | None:
    """Titles listed online, in ms, when at least two other episodes' are as long and end where the listing does:
    another song played over them otherwise (Pokémon S19E49). None when no two do."""
    start_ms, end_ms = listed
    near = [
        at_s
        for at_s, titles_s in ends
        if abs(at_s * 1000 - end_ms) <= INTRO_END_TOLERANCE_MS
        and abs(titles_s * 1000 - (end_ms - start_ms)) <= LISTED_LENGTH_TOLERANCE_MS
    ]
    alike = max(([at for at in near if abs(at - end) <= PIECE_END_TOLERANCE_S] for end in near), key=len, default=[])
    return (start_ms, round(float(np.median(alike)) * 1000)) if len(alike) >= MIN_SEASON_OPENINGS else None
