"""What the other episodes' audio and intros say about one file's opening: where it may end, whether it plays later,
and whether a listed one is heard.
"""

from __future__ import annotations

import json
import math
import os
import zlib
from collections.abc import Collection, Iterable, Iterator, Sequence
from typing import TYPE_CHECKING, NamedTuple

import numpy as np

from ..decide import COPIED_OPENING_REASON, HEARD_OPENING_REASON, LISTING_MOVED_REASON
from ..decide_agreement import INTRO_END_TOLERANCE_MS, listing_shift_ms
from ..decide_model import (
    AFTER_A_SCENE_MS,
    fits_anywhere,
    is_short_opening,
    resolve_end_ms,
    starts_late,
    timed_on_any_release,
)
from ..decide_sources import (
    LISTED_PAST_OPENING_MS,
    MIN_SEASON_OPENINGS,
    PLAYS_LATER_REASON,
    SEASON_CONFIRMED_REASON,
    copied_opening,
    listed_opening_ends_ms,
    openings,
    vouched_opening_ends_ms,
)
from ..models import ONLINE_SOURCES, Candidate, MarkerType, Source
from ..speed import play_alike, playback_speed
from . import POINT_S, matcher
from .fingerprint import cached_stretches, points_of, window_s
from .matcher import Run
from .season_clock import heard_in
from .season_files import sample, season_and_episode
from .season_matching import MIN_FILE_START_LENGTH_S
from .season_members import (
    MIN_KNOWN_TITLES_S,
    SeasonView,
    cached_points,
    current_record,
    enabled_evidence,
    intro_decided_for,
    longest_in_step,
    season_cant_say,
    season_view,
    stored_run,
)
from .season_titles import SAME_OPENING_SHARE

if TYPE_CHECKING:
    from ..pipeline_context import PipelineContext
    from ..store_rows import FileRecord, StoredFingerprint

# How many other seasons are asked where a season's titles end, the nearest first: a show can have dozens, and its
# titles change over the years. :func:`opening_pieces` compares with them all: an old episode can be a later
# broadcast's, with its titles (Top Gear S09E03).
MAX_OTHER_SEASONS = 8
# Titles listed past what the opening's fingerprint covers are fingerprinted where they are listed
# (:func:`listed_spots`): this far either side, so their real edges are heard (Silo S03E10 plays 14 s past the listed
# end, Dr. STONE S01E06 starts 23 s before the listed start), and no more stretches than this of one file.
LISTED_SPOT_SLACK_S = 30
MAX_LISTED_SPOTS = 3
# What is read around listed titles or the season's other intros starts and ends on whole multiples of this
# (:func:`on_the_grid`), so that one which moves a little, or another found since, rarely makes it read again.
READ_GRID_S = 30.0
# How much of an opening's sound another episode must share for it to be heard there, and in how many episodes it must
# be missing to count as unheard (:func:`_opening_heard`). Of 147 short openings only the online databases gave, 145
# shared 5 s or more with another episode.
MIN_HEARD_RUN_S = 3.0
MIN_UNHEARD_IN = 3
# How close two episodes' online times are off by the same: people time them to the second, by eye.
SAME_SHIFT_MS = 2_000
# An opening IntroDB or TheIntroDB lists that season audio didn't find (:func:`listed_opening_heard`). People time a
# title sequence to the second, so one just under 20 s can be listed as 20 s or a little more.
MAX_LISTED_OPENING_MS = 25_000
# An episode's new season audio answer that moved less than this at both ends keeps the times stored with its last
# one. Every episode that joins the season matches the others again and moves their answers by a few milliseconds;
# each move was a new decision, sent to the servers again (2026-09-26: A Different World S04E07 was sent to the same
# Plex item 8 times in 4 hours, always showing 1:09–2:12; 142 such sends across 59 files). An answer is stored and
# decided as found otherwise, so a move of this much or more is published.
KEEP_STORED_TIMES_MS = 500


class SeasonOpenings(NamedTuple):
    """What the season says about a file's short opening (:func:`season_opening_ends`).

    Attributes:
        others: The ends of each other episode of the season group (:func:`season_group`) that has one, however many
            files the episode has (``DecisionContext.season_opening_ends_ms``).
        confirmed_before: This file's own, when other episodes confirmed it before and the season can't say now
            (:func:`season_cant_say`; ``DecisionContext.confirmed_opening_ends_ms``).
    """

    others: tuple[tuple[int, ...], ...] = ()
    confirmed_before: tuple[int, ...] = ()


def season_opening_ends(
    ctx: PipelineContext, rec: FileRecord, evidence: Iterable[Candidate], enabled: Collection[str]
) -> SeasonOpenings:
    """Where the openings of the season's other episodes end that are known to be titles: IntroDB or TheIntroDB lists
    them, or they show the show's name.

    Read only for a file whose season audio found an opening, the one answer they can confirm. An episode checked
    before its season's others were counts them the next time a job checks it. An opening they confirmed before stays
    confirmed while the season can't say (:func:`season_cant_say`).

    Args:
        ctx: The job's context.
        rec: The file.
        evidence: Its stored answers.
        enabled: The sources that count.

    Returns:
        The other episodes' ends, or only this file's own when they confirmed it before and can't be asked now.
    """
    own = season_and_episode(rec.canonical_path)
    if rec.season_key is None or own is None or not rec.duration_ms:
        return SeasonOpenings()
    found = [
        resolve_end_ms(c, rec.duration_ms)
        for c in openings(evidence, rec.duration_ms)
        if c.source is Source.SEASON_AUDIO
    ]
    if not found:
        return SeasonOpenings()
    ends: dict[tuple[int, int], tuple[int, ...]] = {}
    compared: set[tuple[int, int]] = set()
    for episode, duration_ms, answers in _season_answers(ctx, rec, enabled):
        if answers:
            compared.add(episode)
        if vouched := vouched_opening_ends_ms(answers, duration_ms):
            ends[episode] = (*ends.get(episode, ()), *vouched)
    before = intro_decided_for(ctx, rec, SEASON_CONFIRMED_REASON)
    if before is not None and season_cant_say(ctx, rec, len(compared)):
        # The marker's end can be another agreeing source's, so season audio's own still counts within their tolerance.
        agreed = tuple(end for end in found if abs(end - before.end_ms) <= INTRO_END_TOLERANCE_MS)
        return SeasonOpenings(confirmed_before=agreed)
    return SeasonOpenings(others=tuple(ends.values()))


def _season_answers(
    ctx: PipelineContext, rec: FileRecord, enabled: Collection[str]
) -> Iterator[tuple[tuple[int, int], int, list[Candidate]]]:
    """The episode, duration and stored intro answers (of the sources that count) of each file of the season group's
    other episodes (:func:`season_group`)."""
    own, group = season_and_episode(rec.canonical_path), set(season_view(ctx, rec.canonical_path).group().episodes)
    for folder in sorted({os.path.dirname(path) for path in group}):
        for path, duration_ms, answers in ctx.store.season_intro_answers(folder):
            episode = season_and_episode(path) if path in group else None
            if episode is not None and episode != own:
                yield episode, duration_ms, [c for c in answers if c.source.value in enabled]


def listing_shifts(
    ctx: PipelineContext, rec: FileRecord, evidence: Iterable[Candidate], enabled: Collection[str]
) -> dict[Source, int]:
    """How far off IntroDB's and TheIntroDB's times are in this season (``DecisionContext.listing_shifts_ms``).

    Read only for a file whose season audio and listing have the same titles at different times. An episode checked
    before its season's others were counts them the next time a job checks it. A listing moved before stays moved while
    season audio hears the titles at the same place and the season can't say (:func:`season_cant_say`).

    A channel's logo or a sponsor's card that every episode plays at one place comes as far before the listed titles in
    each. So an intro under ``MIN_FILE_START_LENGTH_S`` takes episodes that play it at another time than this one.

    Args:
        ctx: The job's context.
        rec: The file.
        evidence: Its stored answers.
        enabled: The sources that count.

    Returns:
        This file's own shift per source, where at least ``MIN_SEASON_OPENINGS`` other episodes have one within
        ``SAME_SHIFT_MS`` of it, or did before and can't be asked now.
    """
    if rec.season_key is None or season_and_episode(rec.canonical_path) is None or not rec.duration_ms:
        return {}
    heard, shifts = _shifts([c for c in evidence if c.source.value in enabled], rec.duration_ms)
    own = {source: shift for source, shift in shifts.items() if abs(shift) > SAME_SHIFT_MS}
    if heard is None or not own:
        return {}
    end_ms = resolve_end_ms(heard, rec.duration_ms)
    can_be_a_logo = end_ms - heard.start_ms < MIN_FILE_START_LENGTH_S * 1000
    alike: dict[Source, set[tuple[int, int]]] = {source: set() for source in own}
    compared: set[tuple[int, int]] = set()
    for episode, duration_ms, answers in _season_answers(ctx, rec, enabled):
        theirs, shifts = _shifts(answers, duration_ms)
        if theirs is None:
            continue
        compared.add(episode)
        if can_be_a_logo and abs(theirs.start_ms - heard.start_ms) <= SAME_SHIFT_MS:
            continue
        for source, shift in shifts.items():
            if source in own and abs(shift - own[source]) <= SAME_SHIFT_MS:
                alike[source].add(episode)
    moved = {source: own[source] for source, episodes in alike.items() if len(episodes) >= MIN_SEASON_OPENINGS}
    before = intro_decided_for(ctx, rec, LISTING_MOVED_REASON)
    if (
        not moved
        and before is not None
        and max(abs(heard.start_ms - before.start_ms), abs(end_ms - before.end_ms)) <= INTRO_END_TOLERANCE_MS
        and season_cant_say(ctx, rec, len(compared))
    ):
        return own
    return moved


def _shifts(answers: Iterable[Candidate], duration_ms: int) -> tuple[Candidate | None, dict[Source, int]]:
    """A file's intro as season audio hears it, and how much later that is than each online source timed on any release
    lists it."""
    intros = [c for c in answers if c.type is MarkerType.INTRO]
    heard = next((c for c in intros if c.source is Source.SEASON_AUDIO), None)
    if heard is None:
        return None, {}
    listed = {c.source: listing_shift_ms(c, heard, duration_ms) for c in intros if timed_on_any_release(c)}
    return heard, {source: shift for source, shift in listed.items() if shift is not None}


def copied_opening_unheard(
    ctx: PipelineContext, rec: FileRecord, evidence: Iterable[Candidate], enabled: Collection[str]
) -> bool:
    """Whether no other episode of the season has the sound of an opening only copied online times give
    (``DecisionContext.copied_opening_unheard``): the episode opens on a scene.

    While that can't be told, what the last decision found stands: the other episodes can be deleted since, or be on a
    disk that can't be read now. A forced run keeps nothing.

    Args:
        ctx: The job's context.
        rec: The file.
        evidence: Its stored answers.
        enabled: The sources that count.

    Returns:
        True when the opening isn't heard in the season (:func:`_opening_heard`).
    """
    span = copied_opening([c for c in evidence if c.source.value in enabled], rec.duration_ms or 0)
    if span is None or rec.season_key is None:
        return False
    heard = _opening_heard(ctx, rec, span)
    if heard is None and not ctx.force:
        before = ctx.store.get_decisions(rec.id).get(MarkerType.INTRO)
        return before is not None and before.reason == COPIED_OPENING_REASON
    return heard is False


def _opening_heard(ctx: PipelineContext, rec: FileRecord, span: tuple[int, int]) -> bool | None:
    """Whether another episode of the season shares ``MIN_HEARD_RUN_S`` of a file's opening, wherever in its intro
    window. None when none does but fewer than ``MIN_UNHEARD_IN`` can be compared, or a disk of the season can't be
    read."""
    shared = shared_runs(ctx, rec, span)
    if any(runs for _, runs in shared):
        return True
    compared = {episode for episode, _ in shared}
    return None if len(compared) < MIN_UNHEARD_IN or season_view(ctx, rec.canonical_path).unreadable else False


def _intro_listings(rec: FileRecord, evidence: Iterable[Candidate]) -> list[Candidate]:
    """The intros online sources list for a file and its own intro chapters after 35% of it, whose times pass every
    sanity check but the one of where they start (an earlier intro chapter is in the opening's fingerprint)."""
    d = rec.duration_ms or 0
    return [
        c
        for c in evidence
        if (c.source in ONLINE_SOURCES or (c.source is Source.CHAPTERS and starts_late(c.start_ms, d)))
        and fits_anywhere(c, d)
    ]


def late_listings(rec: FileRecord, evidence: Iterable[Candidate]) -> list[Candidate]:
    """The intros online sources and a file's own chapters list after 35% of it.

    Args:
        rec: The file.
        evidence: Its stored answers of the enabled sources.

    Returns:
        Those that pass every sanity check but the one of where they start.
    """
    return [c for c in _intro_listings(rec, evidence) if starts_late(c.start_ms, rec.duration_ms or 0)]


def listed_spots(ctx: PipelineContext, rec: FileRecord) -> tuple[tuple[float, float], ...]:
    """The stretches of an episode to fingerprint on their own, where intros are listed past what its opening's
    fingerprint covers: after 35% of the file, or past its first 15 minutes.

    Args:
        ctx: The job's context.
        rec: The episode.

    Returns:
        At most ``MAX_LISTED_SPOTS``, each as its start and length in seconds; empty when nothing is listed there.
    """
    if rec.season_key is None or not rec.duration_ms or season_and_episode(rec.canonical_path) is None:
        return ()
    covered_ms = window_s(rec.duration_ms) * 1000
    spans: list[list[float]] = []
    for c in _intro_listings(rec, enabled_evidence(ctx, rec)):
        end_ms = resolve_end_ms(c, rec.duration_ms)
        if end_ms <= covered_ms or end_ms - c.start_ms < MIN_KNOWN_TITLES_S * 1000:
            continue
        first, last = on_the_grid(c.start_ms / 1000 - LISTED_SPOT_SLACK_S, end_ms / 1000 + LISTED_SPOT_SLACK_S)
        spans.append([max(0.0, first), min(float(rec.duration_ms // 1000), last)])
    merged: list[list[float]] = []
    for first, last in sorted(spans):
        if merged and first <= merged[-1][1]:
            merged[-1][1] = max(merged[-1][1], last)
        else:
            merged.append([first, last])
    return tuple((first, last - first) for first, last in merged[:MAX_LISTED_SPOTS])


def on_the_grid(first_s: float, last_s: float) -> tuple[float, float]:
    """A stretch to read, widened to whole multiples of ``READ_GRID_S``."""
    return READ_GRID_S * math.floor(first_s / READ_GRID_S), READ_GRID_S * math.ceil(last_s / READ_GRID_S)


def listened_mark(ctx: PipelineContext, rec: FileRecord, view: SeasonView) -> str:
    """What is listened to for an episode's listed intros: its own stretches and those of its season group's other
    episodes (:func:`listed_spots`); "" when it has none of its own."""
    own = listed_spots(ctx, rec)
    if not own:
        return ""
    others = [
        [path, spots]
        for path in view.group().episodes
        if path != rec.canonical_path
        and (member := current_record(ctx, path)) is not None
        and (spots := listed_spots(ctx, member))
    ]
    return f"{zlib.crc32(json.dumps([own, others]).encode()):08x}"


def season_audio_listing_unheard(rec: FileRecord, ctx: PipelineContext) -> bool:
    """Whether an intro listed after 35% of the file isn't in what season audio's stored answer listened to
    (``LocalDetectorSpec.listing_unheard``).

    Args:
        rec: The episode.
        ctx: The job's context.

    Returns:
        True when the detector's answer was made without listening there.
    """
    if not late_listings(rec, enabled_evidence(ctx, rec)):
        return False
    view = season_view(ctx, rec.canonical_path)
    return not view.unreadable and stored_run(ctx, rec).listened != listened_mark(ctx, rec, view)


def stretch_over(ctx: PipelineContext, rec: FileRecord, span: tuple[int, int]) -> StoredFingerprint | None:
    """A stretch of the file fingerprinted on its own that covers a span (in ms), or None."""
    return next(
        (
            s
            for s in cached_stretches(ctx.store, rec)
            if s.start_s * 1000 <= span[0] and (s.start_s + s.length_s) * 1000 >= span[1]
        ),
        None,
    )


def _is_their_intro(ctx: PipelineContext, other: FileRecord, runs: Sequence[Run]) -> bool:
    """Whether another episode plays these runs where one of its stored answers, or the user, has its intro."""
    if not runs:
        return False
    alike = longest_in_step(runs)
    start_ms, end_ms = min(r.b_start_s for r in alike) * 1000, max(r.b_end_s for r in alike) * 1000
    intros = [
        (c.start_ms, resolve_end_ms(c, other.duration_ms or 0))
        for c in enabled_evidence(ctx, other)
        if c.type is MarkerType.INTRO
    ]
    intros += [(m.start_ms, m.end_ms) for m in ctx.store.get_locked(other.id).get(MarkerType.INTRO, ())]
    return any(min(end, end_ms) - max(start, start_ms) >= (end_ms - start_ms) / 2 for start, end in intros)


def shared_runs(
    ctx: PipelineContext,
    rec: FileRecord,
    span: tuple[int, int],
    paths: Sequence[str] | None = None,
    *,
    past_opening: bool = False,
    as_their_intro: bool = False,
) -> list[tuple[tuple[int, int], list[Run]]]:
    """What each of these files of other episodes (the season's when not given) shares with a stretch of this one, in
    both files' own seconds, but silence. Kept for the run in ``ctx.run_memo``: a file is decided after each source
    answers.

    Only files with a cached fingerprint that can play at this file's speed are compared; an episode with several files
    comes once for each. With ``past_opening`` the stretch lies past this file's opening fingerprint: the stretch of it
    fingerprinted there is compared, with the other files' openings and their own stretches, and each file counts with
    the one of them that shares the most. With ``as_their_intro`` a file that doesn't play it as its own intro
    (:func:`_is_their_intro`) shares nothing."""
    own, points = season_and_episode(rec.canonical_path), cached_points(ctx, rec)
    if own is None or points is None:
        return []
    stretch = stretch_over(ctx, rec, span) if past_opening else None
    base_s = 0.0
    if stretch is not None:
        base_s, points = stretch.start_s, points_of(stretch)
    start_s = span[0] / 1000
    sound = points[round((start_s - base_s) / POINT_S) : round((span[1] / 1000 - base_s) / POINT_S)]
    speed = playback_speed(ctx.store.get_frame_rate(rec.id)[1])

    def runs_with(path: str) -> tuple[FileRecord, list[Run]] | None:
        member = current_record(ctx, path)
        if member is None or not play_alike(playback_speed(ctx.store.get_frame_rate(member.id)[1]), speed):
            return None
        other = cached_points(ctx, member)
        if other is None:
            return None
        sounds = [(0.0, other)]
        if stretch is not None:
            sounds += [(s.start_s, points_of(s)) for s in cached_stretches(ctx.store, member)]
        # One per sound: the opening and a stretch can overlap, and the same sound mustn't count twice.
        return member, max(
            (runs_in(start, theirs) for start, theirs in sounds),
            key=lambda runs: sum(r.a_end_s - r.a_start_s for r in longest_in_step(runs)),
        )

    def runs_in(their_start_s: float, theirs: np.ndarray) -> list[Run]:
        runs = [r for r in matcher.pair_runs(sound, theirs, MIN_HEARD_RUN_S) if heard_in([r], sound, first=True)]
        return [
            Run(
                r.a_start_s + start_s,
                r.a_end_s + start_s,
                r.b_start_s + their_start_s,
                r.b_end_s + their_start_s,
            )
            for r in runs
        ]

    key = f"shared {span}" if stretch is None else f"shared past the opening {span}"
    # Each file's record stays beside its runs: its row can be moved or removed while the run lasts.
    memo: dict[str, tuple[FileRecord, list[Run]] | None] = ctx.run_memo(rec.canonical_path).setdefault(key, {})
    shared = []
    for path in season_view(ctx, rec.canonical_path).group().episodes if paths is None else paths:
        episode = season_and_episode(path)
        if episode is None or episode == own:
            continue
        if path not in memo:
            memo[path] = runs_with(path)
        if (compared := memo[path]) is not None:
            member, runs = compared
            counts = not as_their_intro or _is_their_intro(ctx, member, runs)
            shared.append((episode, runs if counts else []))
    return shared


def listed_opening_heard(
    ctx: PipelineContext, rec: FileRecord, evidence: Iterable[Candidate], enabled: Collection[str]
) -> Candidate | None:
    """The part of a file's IntroDB or TheIntroDB opening that the season's other episodes play too
    (``DecisionContext.heard_opening``), for a file season audio found no intro in.

    Season audio answers for a season on its own, so it wants half of it to share a stretch. With people listing the
    opening too, two episodes that share most of it are enough, wherever they play it: a release can open on a logo the
    others lack (Bob's Burgers S03E01: 6 s of Fox's), and titles can follow a scene. A listing copied from another
    episode over a scene shares nothing with any. An opening they confirmed before stays while the season can't say
    (:func:`season_cant_say`).

    Args:
        ctx: The job's context.
        rec: The file.
        evidence: Its stored answers.
        enabled: The sources that count.

    Returns:
        Season audio's answer for the opening, ending where the shared sound does; None when they don't play it.
    """
    answers = [c for c in evidence if c.source.value in enabled]
    ends = [end for end in listed_opening_ends_ms(answers, rec.duration_ms or 0) if end <= MAX_LISTED_OPENING_MS]
    if not ends or rec.season_key is None:
        return None
    before = intro_decided_for(ctx, rec, HEARD_OPENING_REASON)
    if before is not None and not any(
        -INTRO_END_TOLERANCE_MS <= end - before.end_ms <= LISTED_PAST_OPENING_MS for end in ends
    ):
        before = None
    heard: dict[tuple[int, int], float] = {}
    compared: set[tuple[int, int]] = set()
    for episode, runs in shared_runs(ctx, rec, (0, max(ends))):
        compared.add(episode)
        if sum(r.a_end_s - r.a_start_s for r in runs) >= SAME_OPENING_SHARE * max(ends) / 1000:
            heard[episode] = max(heard.get(episode, 0.0), *(r.a_end_s for r in runs))
    if len(heard) >= MIN_SEASON_OPENINGS:
        end_ms = round(float(np.median(list(heard.values()))) * 1000)
        if before is None or abs(end_ms - before.end_ms) >= KEEP_STORED_TIMES_MS:
            return Candidate(MarkerType.INTRO, 0, end_ms, Source.SEASON_AUDIO)
    elif before is None or not season_cant_say(ctx, rec, len(compared)):
        return None
    return Candidate(MarkerType.INTRO, before.start_ms, before.end_ms, Source.SEASON_AUDIO)


def _short_opening(rec: FileRecord, evidence: Iterable[Candidate], enabled: Collection[str]) -> tuple[int, int] | None:
    """Season audio's opening of a file that is too short to count on its own word."""
    duration_ms = rec.duration_ms or 0
    for c in openings(evidence, duration_ms):
        if c.source is Source.SEASON_AUDIO and c.source.value in enabled and is_short_opening(c, duration_ms):
            return c.start_ms, resolve_end_ms(c, duration_ms)
    return None


def opening_plays_later(
    ctx: PipelineContext, rec: FileRecord, evidence: Iterable[Candidate], enabled: Collection[str]
) -> bool:
    """Whether at least two other episodes of the show play season audio's short opening of this file after a scene of
    their own (``DecisionContext.opening_plays_later``). The other seasons are asked when the file's own doesn't tell:
    every episode of a season can open on the titles (Mayday's first two; most of the third play them after a scene).

    One isn't enough: a first episode can open on a promo or a recap, with the network's logo after it. An opening they
    confirmed before stays while the season can't say (:func:`season_cant_say`).

    Args:
        ctx: The job's context.
        rec: The file.
        evidence: Its stored answers.
        enabled: The sources that count.

    Returns:
        True when they do.
    """
    span = _short_opening(rec, evidence, enabled)
    if span is None or rec.season_key is None:
        return False
    least_s = SAME_OPENING_SHARE * (span[1] - span[0]) / 1000

    compared: set[tuple[int, int]] = set()

    def playing_it_later(paths: Sequence[str] | None = None) -> set[tuple[int, int]]:
        shared = shared_runs(ctx, rec, span, paths)
        compared.update(episode for episode, _runs in shared)
        return {
            episode
            for episode, runs in shared
            if any(
                r.b_start_s - r.a_start_s >= AFTER_A_SCENE_MS / 1000 and r.a_end_s - r.a_start_s >= least_s
                for r in runs
            )
        }

    later = playing_it_later()
    for files in season_view(ctx, rec.canonical_path).other_seasons()[:MAX_OTHER_SEASONS]:
        if len(later) >= MIN_SEASON_OPENINGS:
            break
        if playing_it_later(sample(files)):
            later |= playing_it_later(files)
    if len(later) >= MIN_SEASON_OPENINGS:
        return True
    before = intro_decided_for(ctx, rec, PLAYS_LATER_REASON)
    return (
        before is not None
        and abs(span[1] - before.end_ms) <= INTRO_END_TOLERANCE_MS
        and season_cant_say(ctx, rec, len(compared))
    )
