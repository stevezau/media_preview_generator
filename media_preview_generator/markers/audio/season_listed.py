"""Titles that online listings place: heard in other episodes, read from frames, or looked for in other seasons."""

from __future__ import annotations

import functools
import json
import os
import zlib
from collections.abc import Callable, Iterable, Iterator, Mapping
from typing import TYPE_CHECKING, Any, NamedTuple, cast

import numpy as np

from ..decide import LATE_NAME_REASON
from ..decide_agreement import INTRO_END_TOLERANCE_MS
from ..decide_model import (
    AFTER_A_SCENE_MS,
    MAX_INTRO_MS,
    is_short_opening,
    resolve_end_ms,
    starts_late,
    timed_on_any_release,
)
from ..decide_sources import LISTED_PAST_OPENING_MS, listed_opening_ends_ms
from ..models import ONLINE_SOURCES, SEASON_AUDIO_SOURCES, Candidate, MarkerType, Source
from . import season_files, title_pictures, title_text
from .fingerprint import window_s
from .matcher import IntroSegment, Run
from .season_clock import in_own_time
from .season_files import sample, season_and_episode
from .season_known import (
    KNOWN_TITLES_SHARE,
    OPENING_PICTURES,
    decided_listed,
    ending_as_known_titles,
    known_titles,
    known_titles_heard,
    where_two_agree,
)
from .season_matching import MIN_FILE_START_LENGTH_S, told_like_a_logo
from .season_members import (
    MIN_KNOWN_TITLES_S,
    OTHER_SEASONS,
    SeasonView,
    cached_points,
    current_record,
    enabled_evidence,
    intro_decided_for,
    longest_in_step,
    may_be_a_first_part,
    of_one_file_each,
    other_episodes,
    season_cant_say,
    season_intros,
    season_view,
    stored_run,
)
from .season_openings import (
    LISTED_SPOT_SLACK_S,
    MAX_LISTED_SPOTS,
    MAX_OTHER_SEASONS,
    MIN_HEARD_RUN_S,
    late_listings,
    shared_runs,
    stretch_over,
)
from .season_pairs import Matching
from .season_titles import (
    MAX_NAMED_START_S,
    PIECE_NAME_BEFORE_S,
    SEASON_END_TOLERANCE_S,
    opening_pieces,
    season_titles,
    titles_after_a_scene,
    titles_by_name,
    titles_end_s,
    titles_ending_as_the_seasons,
    turned_down_opening,
)

if TYPE_CHECKING:
    from ..pipeline_context import PipelineContext
    from ..store_rows import FileRecord

# One other season alone could share a logo or an introduction with this one. A convention.
MIN_OTHER_SEASONS = 2
# How far past an opening's end its frames are read: far enough for every rule, so that most openings are read once.
NAME_READ_FURTHER_S = SEASON_END_TOLERANCE_S - title_text.PAST_END_S
# How far the sound around titles listed online is compared (:func:`listed_titles`): people time them by hand, and
# IntroDB's and TheIntroDB's times can come from another release.
LISTED_TITLES_SLACK_MS = 5000
# Titles heard to within this of the edge of what was compared may go on past it.
AT_THE_EDGE_MS = 2_000
# A listing that shares no more than this with the titles season audio heard is of another part of the file
# (:func:`contradicting_listing`): listed times are some seconds off at either end.
ELSEWHERE_MAX_OVERLAP_MS = 5_000
# How many other episodes must play titles that start there when they aren't known as those episodes' own intro
# (:func:`listed_titles`): a scene's music comes back in one or two (Tell Me Lies S01E04).
MIN_HEARD_PAST_OPENING = 3
# How much around a title card listed online is skipped with it (:func:`titles_listed`): it fades in and out, and a
# credit can follow the name.
CARD_FADES_IN_S = 2.0
CARD_FADES_OUT_S = 3.0
# What follows ``OTHER_SEASONS`` in the signature of an answer the other seasons completed.
COMPLETED = "completed"


def late_titles_named(
    ctx: PipelineContext, rec: FileRecord, evidence: Iterable[Candidate], *, only_decided: bool = False
) -> Candidate | None:
    """The card with the show's name that season audio read where an intro is listed after 35% of the file: it finds
    nothing else there. With ``only_decided``, for a job without season audio, only when the stored intro is by it."""
    if only_decided and intro_decided_for(ctx, rec, LATE_NAME_REASON) is None:
        return None
    return next(
        (
            c
            for c in evidence
            if c.source is Source.SEASON_AUDIO and c.shows_name and starts_late(c.start_ms, rec.duration_ms or 0)
        ),
        None,
    )


def late_titles_decided(ctx: PipelineContext, rec: FileRecord) -> Candidate | None:
    """Season audio's answer as the file's stored intro after 35% of it has it, for a job without season audio."""
    before = decided_listed(ctx, rec, late=True)
    if before is None:
        return None
    return Candidate(MarkerType.INTRO, before.start_ms, before.end_ms, Source.SEASON_AUDIO, shows_name=True)


def _where_heard(
    shared: Iterable[tuple[tuple[int, int], list[Run]]], span: tuple[int, int], at_least_s: float | None = None
) -> list[tuple[float, float]]:
    """Where each other episode that shares at least half of a listing (in ms), or ``at_least_s`` of it, plays it here,
    in seconds."""
    if at_least_s is None:
        at_least_s = max(MIN_KNOWN_TITLES_S, KNOWN_TITLES_SHARE * (span[1] - span[0]) / 1000)
    heard: dict[tuple[int, int], tuple[float, float]] = {}
    for episode, runs in shared:
        alike = longest_in_step(runs)
        inside_s = sum(max(0.0, min(r.a_end_s, span[1] / 1000) - max(r.a_start_s, span[0] / 1000)) for r in alike)
        if inside_s >= at_least_s:
            heard[episode] = min(r.a_start_s for r in alike), max(r.a_end_s for r in alike)
    return list(heard.values())


def _where_most_agree(
    shared: Iterable[tuple[tuple[int, int], list[Run]]], span: tuple[int, int], season: int
) -> tuple[int, int] | None:
    """A short title sound in a listing (in ms), as most of the season's other episodes play it, at least
    ``MIN_HEARD_PAST_OPENING`` of them: a title card of 5 s (The League S06E12), or one in a listing that holds the
    scene before it too (Scorpion S04E09). None when they don't, or for a listing at the file's start, where logos
    play."""
    if span[0] < AFTER_A_SCENE_MS:
        return None
    of_the_season = [(episode, runs) for episode, runs in shared if episode[0] == season]
    most = len({episode for episode, _runs in of_the_season}) // 2 + 1
    heard = _where_heard(of_the_season, span, MIN_HEARD_RUN_S)
    return where_two_agree(heard, max(MIN_HEARD_PAST_OPENING, most))


def listed_titles(
    ctx: PipelineContext, rec: FileRecord, evidence: Iterable[Candidate], *, late: bool = False
) -> Candidate | None:
    """The titles only online sources list in an episode no other rule finds an intro in, as at least two other episodes
    of the show play them too, wherever they do.

    Season audio names one stretch that half of a season shares, and that can be a logo at the start, with the titles
    after the first scene (The Last Dance). With people listing the titles, two episodes that share half of them are
    enough. At the start of the file they must be ``MIN_FILE_START_LENGTH_S`` long: people list logos and warnings
    there.

    Titles confirmed so before stay while the season can't say (:func:`season_cant_say`).

    Titles listed past what the opening's fingerprint covers are compared where they are listed (:func:`listed_spots`),
    wider around the listing. Half of what is listed must still be shared; where it starts past the opening's
    fingerprint, by ``MIN_HEARD_PAST_OPENING`` other episodes or by two that play it as their own intro
    (:func:`_is_their_intro`). Less of it is enough where most of the season plays the same (:func:`_where_most_agree`).

    Args:
        ctx: The job's context.
        rec: The file.
        evidence: Its stored answers of the enabled sources.
        late: Ask for the titles listed after 35% of the file, by online sources or its own intro chapter
            (``decide.late_intro``), instead of the earlier ones.

    Returns:
        Season audio's answer for the part they share; None when they share none.
    """
    own = season_and_episode(rec.canonical_path)
    if rec.season_key is None or own is None:
        return None
    d = rec.duration_ms or 0
    if late:
        online = late_listings(rec, evidence)
    else:
        online = [c for c in _listed_online(rec, evidence) if not starts_late(c.start_ms, d)]
    if not online:
        return None
    before, view = decided_listed(ctx, rec, late=late), season_view(ctx, rec.canonical_path)
    others = [path for files in view.other_seasons()[:MAX_OTHER_SEASONS] for path in sample(files)]
    for listed in online:
        span = listed.start_ms, resolve_end_ms(listed, d)
        around = max(0, span[0] - LISTED_TITLES_SLACK_MS), span[1] + LISTED_TITLES_SLACK_MS
        wider = (
            max(0, span[0] - LISTED_SPOT_SLACK_S * 1000),
            min(span[1] + LISTED_SPOT_SLACK_S * 1000, d // 1000 * 1000),
        )
        past_opening = d > 0 and span[1] > window_s(d) * 1000 and stretch_over(ctx, rec, wider) is not None
        if past_opening:
            around = wider
        paths = [*view.group().episodes, *others]
        shared = shared_runs(ctx, rec, around, paths, past_opening=past_opening)
        heard = _where_heard(shared, span)
        if span[0] < window_s(d) * 1000:
            told = where_two_agree(heard)
        elif (told := where_two_agree(heard, MIN_HEARD_PAST_OPENING)) is None and heard:
            as_intro = shared_runs(ctx, rec, around, paths, past_opening=past_opening, as_their_intro=True)
            told = where_two_agree(_where_heard(as_intro, span))
        if told is None:
            told = ending_as_known_titles(known_titles_heard(ctx, rec).ends, span)
        if told is None and (late or known_titles(ctx, rec) is None):  # those are an intro before 35% of the file
            told = _where_most_agree(shared, span, own[0])
            # What runs to the edge of what was compared goes on: the listing is timed on another release (Pokémon).
            at_the_edge = told is not None and min(told[0] - around[0], around[1] - told[1]) < AT_THE_EDGE_MS
            if at_the_edge and around != wider:
                told = _where_most_agree(shared_runs(ctx, rec, wider, paths), span, own[0]) or told
        if told is None and before is not None and season_cant_say(ctx, rec, len({episode for episode, _ in shared})):
            told = before.start_ms, before.end_ms
        if told is not None and not told_like_a_logo(told):
            return Candidate(MarkerType.INTRO, *told, Source.SEASON_AUDIO, shows_name=True)
    return None


def _whole_opening(
    ctx: PipelineContext,
    rec: FileRecord,
    view: SeasonView,
    points: np.ndarray,
    opening: IntroSegment,
    *,
    turned_down: bool = False,
) -> tuple[IntroSegment | None, str]:
    """The answer for an opening too short to count on its own: the whole titles once two other seasons agree on where
    they end (:func:`titles_end_s`), until then the opening.

    An answer they completed before stands while the other seasons can't say (:func:`season_cant_say`), unless a
    re-detect is forced.

    Args:
        ctx: The job's context.
        rec: The episode.
        view: Its season.
        points: Its fingerprint as it plays.
        opening: What season audio found, in the episode's own seconds.
        turned_down: Whether it is a :func:`turned_down_opening`, no answer by itself.

    Returns:
        The segment to answer with, if any, and what its signature says of the other seasons
        (:func:`with_other_seasons`).
    """
    # Before the files are read: one fingerprinted since makes this due.
    signature = looked_for_with(ctx, rec, view)
    ends: list[float] = []
    compared = 0
    for files in view.other_seasons()[:MAX_OTHER_SEASONS]:
        others = [p for p in (cached_points(ctx, current_record(ctx, path)) for path in sample(files)) if p is not None]
        compared += bool(others)
        found = [
            end
            for end in (titles_end_s(points, opening, other, after_clips=turned_down) for other in others)
            if end is not None
        ]
        if not found:
            continue
        ends.append(float(np.median(found)))
        agreeing = [end for end in ends if abs(end - ends[-1]) * 1000 <= INTRO_END_TOLERANCE_MS]
        end_s = float(np.median(agreeing))
        if len(agreeing) >= MIN_OTHER_SEASONS and end_s - opening.start_s >= MIN_FILE_START_LENGTH_S:
            return opening._replace(end_s=end_s), COMPLETED
    if not ctx.force and season_cant_say(ctx, rec, compared, MIN_OTHER_SEASONS) and _completed_before(ctx, rec):
        for row in ctx.store.evidence_rows(rec.id):
            if row.source is Source.SEASON_AUDIO and row.end_ms is not None and row.end_ms > opening.end_s * 1000:
                return opening._replace(end_s=row.end_ms / 1000), COMPLETED
    return None if turned_down else opening, signature


class ToRead(NamedTuple):
    """Frames that can tell an episode's titles by the show's name: from and to where in the file, and the titles by
    when they show it."""

    start_s: float
    end_s: float
    titles: Callable[[title_text.NameShown], IntroSegment | None]
    listed: bool = False  # titles only a listing gives: what the name tells is the title card
    late: bool = False  # listed after 35% of the file: a card there says nothing about the opening


def _listed_online(rec: FileRecord, evidence: Iterable[Candidate]) -> list[Candidate]:
    """The intros online sources list for a file, but ones too long to be one."""
    return [
        c
        for c in evidence
        if c.type is MarkerType.INTRO
        and c.source in ONLINE_SOURCES
        and 0 < resolve_end_ms(c, rec.duration_ms or 0) - c.start_ms <= MAX_INTRO_MS
    ]


def listed_now(ctx: PipelineContext, rec: FileRecord) -> list[Candidate]:
    """:func:`_listed_online` of the file's stored answers, by the enabled sources."""
    return _listed_online(rec, enabled_evidence(ctx, rec))


def _listed_to_read(ctx: PipelineContext, rec: FileRecord, *, late: bool) -> list[Candidate]:
    """The listings whose frames can show the show's name: the online ones before 35% of the file, or (``late``) the
    ones after it (:func:`late_listings`), its own chapters first and each time once."""
    if not late:
        return [c for c in listed_now(ctx, rec) if not starts_late(c.start_ms, rec.duration_ms or 0)]
    found: dict[tuple[int, int | None], Candidate] = {}
    listings = late_listings(rec, enabled_evidence(ctx, rec))
    for c in sorted(listings, key=lambda c: c.source is not Source.CHAPTERS):
        found.setdefault((c.start_ms, c.end_ms), c)
    return list(found.values())


def completed_opening(
    ctx: PipelineContext,
    rec: FileRecord,
    view: SeasonView,
    matching: Matching | None,
    points: np.ndarray,
    segment: IntroSegment | None,
) -> tuple[IntroSegment | None, str | None]:
    """What the season's own match becomes with the show's other seasons (:func:`_whole_opening`): they complete a short
    opening, or one the season turned down (:func:`turned_down_opening`). Reads stored fingerprints only, so
    ``season_audio_needs_worker`` asks it too.

    Args:
        ctx: The job's context.
        rec: The episode.
        view: Its season.
        matching: What it was matched with.
        points: Its fingerprint as it plays.
        segment: What the season's episodes agree on, in the episode's own seconds.

    Returns:
        The segment to answer with, if any, and what its signature says of the other seasons; None when they weren't
        asked.
    """
    if matching is None or matching.source is not Source.SEASON_AUDIO:
        return segment, None
    opening = segment
    if opening is None:
        turned_down = turned_down_opening(rec.canonical_path, matching.files, matching.points)
        factor = matching.clock.factors.get(rec.canonical_path)
        opening = None if turned_down is None else in_own_time(turned_down, factor)
    if opening is None or not may_be_a_first_part(opening):
        return segment, None
    return _whole_opening(ctx, rec, view, points, opening, turned_down=segment is None)


def looked_for_with(ctx: PipelineContext, rec: FileRecord, view: SeasonView) -> str:
    """What an answer that found no titles was looked for with, besides the season: the show's other seasons, the times
    listed online, and the season's other intros and openings, whose pictures are compared. It is due again when one of
    them changes (:func:`with_other_seasons`)."""
    listed = sorted(
        (c.start_ms, resolve_end_ms(c, rec.duration_ms or 0))
        for late in (False, True)
        for c in _listed_to_read(ctx, rec, late=late)
    )
    looked_for: list[Any] = [listed] if listed else []
    if intros := season_intros(ctx, rec):
        looked_for.append([[path, intro.start_ms, intro.end_ms] for path, intro in sorted(intros, key=lambda i: i[0])])
        looked_for.append([path for path in pictured_openings(ctx, rec) if path != rec.canonical_path])
    signature = view.other_seasons_signature()
    return f"{signature}-{zlib.crc32(json.dumps(looked_for).encode()):08x}" if looked_for else signature


def pictured_openings(ctx: PipelineContext, rec: FileRecord) -> list[str]:
    """The season's files whose pictures were read because nothing else gave them an intro."""
    folders = dict.fromkeys(os.path.dirname(video.path) for video in season_view(ctx, rec.canonical_path).videos)
    return [
        path
        for folder in folders
        for path in ctx.store.fingerprinted_files(folder, OPENING_PICTURES, title_pictures.VERSION)
    ]


def titles_listed(
    listed: IntroSegment, shown: title_text.NameShown, *, recaps: bool = True, alone: bool = False
) -> IntroSegment | None:
    """The title card in the titles an online source lists: the show's name over a scene, or with music of its own in
    each episode, which no other episode can tell. Listed times can be some seconds off, and hold the scene before the
    card or after it (Love Story, The King of Queens), so the card tells its own.

    Args:
        listed: The titles as listed.
        shown: When their frames, and the ones just after them, show the name.
        recaps: Whether what is listed may hold a recap.
        alone: Only a card without other words tells (after 35% of the file, where a sign in a scene or the credits can
            hold the name).

    Returns:
        From just before the first frame with the name to just after the last, within what is listed but for the name
        itself; None when it isn't shown.
    """
    near = shown.between(listed.start_s - PIECE_NAME_BEFORE_S, listed.end_s + SEASON_END_TOLERANCE_S)
    times = [*near.alone, *(() if alone else near.beside_others)]
    if not times or (near.recap and not recaps):
        return None
    start_s = min(max(listed.start_s, min(times) - CARD_FADES_IN_S), min(times))
    if alone:  # not before 35% of the file, by which a late card is told from an opening
        start_s = max(start_s, listed.start_s)
    return listed._replace(start_s=start_s, end_s=max(min(listed.end_s, max(times) + CARD_FADES_OUT_S), max(times)))


def listed_longer(ctx: PipelineContext, rec: FileRecord, opening: IntroSegment, found: Candidate) -> ToRead | None:
    """The frames that tell where season audio's short opening ends when IntroDB or TheIntroDB list it to run on: over
    the episode's own title card, which the other episodes don't share (Black Mirror). One listed from the title card on
    counts too (A Real Bug's Life, after a channel's logo). None when they don't.

    Args:
        ctx: The job's context.
        rec: The episode.
        opening: The opening.
        found: Season audio's answer for it.
    """
    if found.source is not Source.SEASON_AUDIO or not is_short_opening(found, rec.duration_ms or 0):
        return None
    listed, end_ms = listed_now(ctx, rec), cast(int, found.end_ms)
    from_inside = [c for c in listed if timed_on_any_release(c) and c.start_ms < end_ms]
    ends = [
        *listed_opening_ends_ms(listed, rec.duration_ms or 0),
        *(resolve_end_ms(c, rec.duration_ms or 0) for c in from_inside),
    ]
    past = [end for end in ends if end_ms < end <= end_ms + LISTED_PAST_OPENING_MS]
    if not past:
        return None
    to_s = max(past) / 1000
    return ToRead(0.0, to_s, functools.partial(_with_cards_after, opening, to_s))


def contradicting_listing(
    ctx: PipelineContext, rec: FileRecord, heard: IntroSegment, found: Candidate
) -> ToRead | None:
    """The frames of the titles season audio heard, when online sources list the intro elsewhere: the show's name in
    them tells which is right. People also list the recap before the titles, or a scene (The Cook of Castamar, Resident
    Alien). None when none is, another answer agrees with what was heard, or it is a short opening, which needs its name
    shown anyway.

    Args:
        ctx: The job's context.
        rec: The episode.
        heard: The titles, in the episode's own seconds.
        found: Season audio's answer for them.
    """
    if found.source is not Source.SEASON_AUDIO or is_short_opening(found, rec.duration_ms or 0):
        return None
    duration_ms, end_ms = rec.duration_ms or 0, cast(int, found.end_ms)
    elsewhere = any(
        min(resolve_end_ms(c, duration_ms), end_ms) - max(c.start_ms, found.start_ms) <= ELSEWHERE_MAX_OVERLAP_MS
        for c in listed_now(ctx, rec)
    )
    agrees = any(
        abs(resolve_end_ms(c, duration_ms) - end_ms) <= INTRO_END_TOLERANCE_MS
        for c in enabled_evidence(ctx, rec)
        if c.type is MarkerType.INTRO and c.source not in SEASON_AUDIO_SOURCES
    )
    if agrees or not elsewhere:
        return None
    first_s = max(0.0, heard.start_s - PIECE_NAME_BEFORE_S)
    return ToRead(first_s, heard.end_s, functools.partial(_showing_the_name, heard))


def _showing_the_name(heard: IntroSegment, shown: title_text.NameShown) -> IntroSegment | None:
    """The titles, when the show's name is on screen in them or just after; names of the cast may stand beside it."""
    near = shown.between(heard.start_s - PIECE_NAME_BEFORE_S, heard.end_s + title_text.PAST_END_S)
    return heard if near.alone or near.beside_others else None


def contradicted_since(ctx: PipelineContext, rec: FileRecord) -> bool:
    """Whether the intro was listed elsewhere online only after this version of season audio answered, so that the
    frames of the titles it heard are still to be read (:func:`contradicting_listing`)."""
    if ctx.store.evidence_version(rec.id, Source.SEASON_AUDIO) != season_files.SEASON_AUDIO_ANSWER_VERSION:
        return False
    return any(
        found.shows_name is None and contradicting_listing(ctx, rec, _segment_of(found), found) is not None
        for found in ctx.store.get_evidence(rec.id)
        if found.source is Source.SEASON_AUDIO and found.type is MarkerType.INTRO and found.end_ms is not None
    )


def _segment_of(found: Candidate) -> IntroSegment:
    return IntroSegment(found.start_ms / 1000, cast(int, found.end_ms) / 1000, 0)


def _with_cards_after(opening: IntroSegment, to_s: float, shown: title_text.NameShown) -> IntroSegment:
    """An opening to the end of the last card after it, up to ``to_s``, that shows the show's or the episode's name."""
    after = shown.between(opening.end_s, to_s)
    last_s = max((*after.alone, *after.beside_others, *after.episode), default=0.0)
    return (
        opening._replace(end_s=max(opening.end_s, last_s + 1 / title_text.FPS)) if last_s > opening.end_s else opening
    )


def frames_to_read(
    ctx: PipelineContext, rec: FileRecord, view: SeasonView, points: Mapping[str, np.ndarray], *, heard: bool = False
) -> tuple[Iterator[ToRead], str]:
    """Where the show's name can tell an episode's titles, in the order to look: :func:`opening_pieces`,
    :func:`season_titles`, each of :func:`titles_after_a_scene`, and the ones online sources list that no other
    episode tells (:func:`listed_titles`, :func:`known_titles`: those need no frames). The episode is compared with
    those of its show, one file for each: its season's and every fingerprinted one of the other seasons. Few may share
    them: a presenter talks over each episode's titles anew.

    Args:
        ctx: The job's context.
        rec: The episode.
        view: Its season.
        points: The season's fingerprints as they play, the episode's included.
        heard: Whether season audio heard titles elsewhere, that don't show the name (:func:`contradicting_listing`): a
            listing with a "Previously on" card is of the recap then, which can end with the name (Cupertino).

    Returns:
        The frames, each found when it is asked for, and what the answer's signature says of the other seasons
        (:func:`with_other_seasons`).
    """
    target = rec.canonical_path
    # Before the files are read: one fingerprinted since makes this due.
    signature = looked_for_with(ctx, rec, view)
    memo, compared = ctx.run_memo(target), (signature, tuple((path, len(found)) for path, found in points.items()))
    own = points[target]

    def once(name: str, find: Callable[[], Any]) -> Any:
        if name not in memo or memo[name][0] != compared:
            memo[name] = compared, find()
        return memo[name][1]

    def first_frame_s(start_s: float) -> float:
        return 0.0 if start_s < MAX_NAMED_START_S else start_s - PIECE_NAME_BEFORE_S

    def frames() -> Iterator[ToRead]:
        show = functools.cache(lambda: other_episodes(ctx, view, target, points))
        if pieces := once("pieces", lambda: opening_pieces(own, show())):
            yield ToRead(0.0, pieces[0].end_s + NAME_READ_FURTHER_S, functools.partial(titles_by_name, pieces))
        siblings = of_one_file_each(target, points)
        if titles := once("season titles", lambda: season_titles(own, siblings, show()[len(siblings) :])):
            last_s = max(end_s for ends in titles.ends_s for end_s in ends) + NAME_READ_FURTHER_S
            yield ToRead(first_frame_s(titles.start_s), last_s, functools.partial(titles_ending_as_the_seasons, titles))
        for piece in once("later titles", lambda: titles_after_a_scene(own, show())):
            yield ToRead(first_frame_s(piece.start_s), piece.end_s, functools.partial(titles_by_name, [piece]))
        for late in (False, True):
            listings = _listed_to_read(ctx, rec, late=late)
            if not listings or listed_titles(ctx, rec, listings, late=late):
                continue
            if not late and known_titles(ctx, rec):
                continue
            for listed in listings[:MAX_LISTED_SPOTS]:
                titles = IntroSegment(listed.start_ms / 1000, resolve_end_ms(listed, rec.duration_ms or 0) / 1000, 0)
                first_s = max(0.0, titles.start_s - PIECE_NAME_BEFORE_S)
                last_s = titles.end_s + NAME_READ_FURTHER_S
                told = functools.partial(titles_listed, titles, recaps=not heard, alone=late)
                yield ToRead(first_s, last_s, told, listed=True, late=late)

    return frames(), signature


def _completed_before(ctx: PipelineContext, rec: FileRecord) -> bool:
    """Whether the other seasons completed the file's stored season audio answer, and this version made it."""
    current = ctx.store.evidence_version(rec.id, Source.SEASON_AUDIO) == season_files.SEASON_AUDIO_ANSWER_VERSION
    return current and stored_run(ctx, rec).signature.partition(OTHER_SEASONS)[2] == COMPLETED
