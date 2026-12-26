"""The types the decision rules work on, and the checks that say whether one marker is sane for its file."""

from __future__ import annotations

import math
import os
import statistics
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from enum import Enum
from typing import NamedTuple, cast

from loguru import logger

from .decision_rules import Note, Rule
from .external_ids import episode_numbers
from .models import SOURCE_LABELS, Candidate, Marker, MarkerType, Source

KEPT_BEFORE_RULE_CHANGE = Rule.KEPT_BEFORE_RULE_CHANGE.phrase
# An end this near the file's end is the file's end: a source's idea of the file's length can be a little off. A
# convention, not measured.
EOF_CLAMP_MS = 2_000
# The shortest marker worth a skip button. A convention, not measured.
MIN_SEGMENT_MS = 3_000
# The longest an intro or recap can be: a longer one is a mislabelled chapter, such as a film's whole opening. A
# convention, not measured.
MAX_INTRO_MS = 300_000
# How far before its end a movie's credits can start. In 102 movies with credits chapters the longest ran 852 s, and
# 95 % of them 563 s or less. A film longer than 2 h 30 gets a tenth of its length instead
# (``credits.detector_due.file_credits_limits_ms``).
MOVIE_CREDITS_MAX_FROM_END_MS = 900_000
# Where in the file an intro or recap can start at the latest without a second proof, and credits or a preview at the
# earliest (rule 2). Season audio listens to the part before the first one (``audio.fingerprint.WINDOW_FRACTION``, which
# a test keeps equal to it). A credits window the user chose moves the second one, but never before the middle of the
# file: a window longer than a short file can't switch the rule off. Whole percents, so comparing is exact
# (0.35 * 1_320_000 == 461999.99999999994 in binary floating point).
LATEST_INTRO_START_PERCENT = 35
EARLIEST_CREDITS_PERCENT = 75
EARLIEST_CHOSEN_CREDITS_PERCENT = 50
# Streaming releases can label story "Intro" (one episode: 126 s against
# the season's 3-11 s). With at least this many other episodes of the season carrying an intro chapter, one lasting
# more than max(2 x their median, median + 30 s) needs an agreeing source.
SEASON_INTRO_CHAPTERS_MIN_OTHERS = 2
SEASON_INTRO_CHAPTER_MIN_MARGIN_MS = 30_000
# IntroDB data looks partly seeded from other sources, so IntroDB and TheIntroDB are always one
# independence group -- never two votes, whether or not they agree with each other.
_INTRODB_GROUP = "introdb/theintrodb"
INDEPENDENCE_GROUP = {
    Source.INTRODB: _INTRODB_GROUP,
    Source.THEINTRODB: _INTRODB_GROUP,
    # An importer plugin whose database can't be told (rule 8): the crowd group, as before the database was read.
    Source.SERVER_MARKERS_IMPORTED: _INTRODB_GROUP,
    # The previous season's audio is the same method on the same show: never a second opinion for season audio.
    Source.SEASON_AUDIO_PREVIOUS: Source.SEASON_AUDIO.value,
}
# Markers an importer plugin wrote on a Jellyfin/Emby server are the database it imports again (rule 8): a SkipDB
# importer's copy never agrees with SkipDB. AniSkip isn't a source yet and nothing has measured what it copies, so its
# copies stay with the crowd group (precision first). Only the SkipDB row
# changes a result today: the other two restate the default above, spelled out so the AniSkip choice is a visible
# decision, not a fallback someone "simplifies" away.
_IMPORTED_GROUP = {"introdb": _INTRODB_GROUP, "skipdb": Source.SKIPDB.value, "aniskip": _INTRODB_GROUP}
# How a reason names a source, mid-sentence. A marker on a server is one thing that server holds ("only a server's own
# marker has the intro"), where the job log's lines speak of its markers.
REASON_SOURCE_LABELS = SOURCE_LABELS | {
    Source.SERVER_MARKERS: "a server's own marker",
    Source.SERVER_MARKERS_IMPORTED: "a server's imported marker",
}
START_SEGMENTS = (MarkerType.INTRO, MarkerType.RECAP)
# IntroDB and TheIntroDB take no duration: their times come from whichever release their users timed, so on a file at
# the other speed of a PAL speed-up they run 4.3 % off (one episode, 25 fps: IntroDB 324-354 s from a 23.976 release,
# the file's own theme 310-338 s). An importer plugin's copy of them is the same times. SkipDB matches the file's
# duration, so its times are this file's.
TIMED_ON_ANY_RELEASE = frozenset({Source.INTRODB, Source.THEINTRODB})
_TIMED_ON_ANY_RELEASE_COPY = "introdb"
# An IntroDB or TheIntroDB intro (or an importer plugin's copy of one) starting in the first 2 s and shorter than 20 s
# is a logo at the start of the file, not the show's intro (one show: IntroDB gives Netflix's "N", 0-7 s, for all
# 10 episodes, where season audio finds the theme at 263.0-284.8 s on E01). Season audio takes such a stretch of its
# own only when it finds nothing else (``audio.season``'s ``FILE_START_S`` and ``MIN_FILE_START_LENGTH_S``, which a
# test keeps equal to these); none of 43 verified online intros was shorter than 10 s there, and the 3 IntroDB and
# TheIntroDB intros of 10-20 s there on the labelled intro set were all wrong. Below 20 s neither counts unless
# confirmed (:func:`decide_short_opening`).
ONLINE_LOGO_BEFORE_MS = 2_000
MIN_ONLINE_INTRO_AT_START_MS = 20_000
# Credits or a preview of IntroDB, TheIntroDB or an importer plugin's copy of them run to the end of the release their
# users timed, which can run a few seconds past this file's end (one show: IntroDB 2.8-4.8 s past on 20 episodes;
# two of those episodes start within 1 s of credit text). Up to this far past the end such an answer is clamped like any
# other; further, the release's clock is off by as much (one show's S12E15: 9.8 s past, starting 8 s after the file's
# credits; another show's S03E12 on the online set: 8 s past, 10 s early).
ONLINE_END_PAST_FILE_MS = 5_000
# How many other episodes must play titles after a scene to outweigh a listing when neither shows the show's name: a
# name in script letters or drawn as a logo can't be read (The Cook of Castamar, ONE PIECE).
MIN_HEARD_OVER_LISTED = 3
# An opening that starts at least this far into a file follows a scene; sound before it can be a logo or a rating card
# that every episode opens with. Of season audio's stretches under 20 s, those starting at 20 to 30 s agree with another
# source's intro for 16 of 18 that have one, those at 10 to 20 s for 1 of 5.
AFTER_A_SCENE_MS = 20_000


class DecisionStatus(str, Enum):
    """Outcome of deciding one marker type for one file."""

    DECIDED = "decided"
    NO_EVIDENCE = "no_evidence"
    DISABLED = "disabled"


@dataclass(frozen=True)
class DecisionContext:
    """Per-file inputs to the rules.

    Attributes:
        intro_chapter_limit_ms: The season's limit on an intro chapter deciding alone (:func:`intro_chapter_limit_ms`
            of the other episodes); None when the season can't tell.
        movie_credits_max_from_end_ms: How far before the end a movie's credits may start. It follows a credits
            window the user set beyond the default, or a longer window would decode more and then discard what it found.
        credits_window_ms: The credits window the user chose for this file's kind, 0 for Automatic. Credits starting
            within it are sane even where the last-25% rule would refuse them, for the same reason: a window the user
            widened must not decode more only for the answer to be discarded.
        frame_rate: The file's video frame rate, None when unknown. On a 25 fps or film-rate file an IntroDB or
            TheIntroDB answer timed on a release at the other speed is read on this file's clock
            (:func:`on_file_clock`).
        credits_scan_window_ms: An episode's credit text tail (0 for anything else). A credit text start inside it
            that an online start agrees with is kept even before the last 25 % (:func:`confirmed_early_credits`).
        episode_parts: How many episodes the file holds (:func:`episode_parts`); credits at the end of each but the
            last are placed like credits at the file's end (:func:`part_edges_ms`).
        season_opening_ends_ms: Where the opening of each other episode of the season ends, for the episodes something
            says it is the titles of (:func:`vouched_opening_ends_ms`).
        confirmed_opening_ends_ms: Where season audio's openings of this file end that those episodes confirmed
            before; they stay confirmed.
        copied_opening_unheard: Whether no other episode of the season has the sound of the file's
            :func:`copied_opening`.
        opening_plays_later: Whether at least two other episodes of the show play season audio's short opening of
            this file well into theirs. Titles can follow an opening scene; a logo or rating card opens the file.
        heard_opening: The part of an opening IntroDB or TheIntroDB lists here that at least two other episodes of the
            season play, as season audio's answer; None when season audio has an answer of its own or they don't.
        listing_shifts_ms: How much later than IntroDB or TheIntroDB lists them this file plays its titles, where at
            least two other episodes of the season do by the same (``audio.season_openings.listing_shifts``).
        answered_sources: Sources that have read the file though no answer of theirs is weighed here, so no rule waits
            for them. They keep their place in ``source_order``.
        intro_anywhere: An intro may start anywhere in the file: only :func:`late_intro` asks that, with two proofs.
    """

    duration_ms: int
    is_movie: bool
    enabled_types: frozenset[MarkerType]
    source_order: tuple[str, ...]
    intro_chapter_limit_ms: int | None = None
    movie_credits_max_from_end_ms: int = MOVIE_CREDITS_MAX_FROM_END_MS
    credits_window_ms: int = 0
    frame_rate: float | None = None
    credits_scan_window_ms: int = 0
    episode_parts: int = 1
    season_opening_ends_ms: tuple[tuple[int, ...], ...] = ()
    confirmed_opening_ends_ms: tuple[int, ...] = ()
    copied_opening_unheard: bool = False
    opening_plays_later: bool = False
    heard_opening: Candidate | None = None
    listing_shifts_ms: Mapping[Source, int] = field(default_factory=dict)
    intro_anywhere: bool = False
    answered_sources: frozenset[Source] = frozenset()


MAX_EPISODE_PARTS = 6
# Each episode in such a file ends with credits of its own, and the next may open on its staff card: a credits start
# within this share of an episode's length either side of where it ends is placed like one at the file's end (the
# second story's staff cards follow the first story's end by a few seconds).
PART_EDGE_FRACTION = 0.05


def episode_parts(path: str) -> int:
    """How many episodes a file holds by its name (``external_ids.episode_numbers``): 2 for "S01E04-E05" or
    "S01E04E05", 3 for "S01E04-E06"; 1 for one episode, a name that says nothing, numbers that leave a gap, or more
    than ``MAX_EPISODE_PARTS``."""
    numbers = episode_numbers(os.path.basename(path))
    listed = all(b == a + 1 for a, b in zip(numbers, numbers[1:], strict=False))
    # More episodes than one file plausibly holds is a name that says nothing reliable.
    return len(numbers) if listed and 2 <= len(numbers) <= MAX_EPISODE_PARTS else 1


def part_edges_ms(duration_ms: int, parts: int) -> list[tuple[int, int]]:
    """Where each episode but the last of a file holding ``parts`` of them ends, as a window ``PART_EDGE_FRACTION`` of
    an episode's share of the file either side of it; empty for one episode."""
    if parts < 2 or duration_ms <= 0:
        return []
    part_ms = duration_ms / parts
    edge_ms = part_ms * PART_EDGE_FRACTION
    return [(round(k * part_ms - edge_ms), round(k * part_ms + edge_ms)) for k in range(1, parts)]


@dataclass(frozen=True)
class TypeDecision:
    """Decision for one marker type.

    ``markers`` is the type's answer, in start order: empty unless DECIDED. ``told_by_others`` says it is an intro taken
    from other episodes' intros, which tells no further episode (``audio.season_known.known_titles``). ``confirmed_by``
    names the sources other than servers' markers that agree with an intro or credits chapter, whether or not they moved
    an edge of it (``decided_by`` names them only when they did); it isn't stored.

    ``rule`` and ``notes`` say what ``reason`` says, for code to ask; ``shortening_servers`` names the servers whose own
    markers moved the start (``Note.SHORTENED``), none when their answers name no server. The reason stands for them in
    comparisons.
    """

    type: MarkerType
    status: DecisionStatus
    markers: tuple[Marker, ...]
    proposed: Marker | None
    reason: str
    told_by_others: bool = False
    confirmed_by: tuple[str, ...] = field(default=(), compare=False)
    rule: Rule | None = field(default=None, compare=False)
    notes: frozenset[Note] = field(default=frozenset(), compare=False)
    shortening_servers: tuple[str, ...] = field(default=(), compare=False)

    @property
    def is_locked(self) -> bool:
        """Whether the user set or kept this answer (any of its markers is locked)."""
        return any(marker.locked for marker in self.markers)


def resolve_end_ms(candidate: Candidate, duration_ms: int) -> int:
    """Resolve a candidate's end offset against the file duration.

    Clamps to duration_ms when the candidate has no end or overshoots; the bound on how much overshoot is tolerable
    (2 s, or 5 s for online credits timed on another release) is enforced by :func:`sanity_problem`, not here.

    Args:
        candidate: The candidate whose end offset to resolve.
        duration_ms: The file's duration in milliseconds.

    Returns:
        The end offset in milliseconds, never greater than duration_ms.
    """
    if candidate.end_ms is None:
        return duration_ms
    return min(candidate.end_ms, duration_ms)


def sanity_problem(candidate: Candidate, ctx: DecisionContext) -> str | None:
    """Check whether a candidate is a plausible segment for this file.

    Args:
        candidate: The candidate to check.
        ctx: The file's duration, movie flag, and other per-file context.

    Returns:
        A short reason why the candidate is implausible, or None when it passes every check.
    """
    problem = times_problem(candidate, ctx)
    if problem is None and timed_on_any_release(candidate) and is_short_opening(candidate, ctx.duration_ms):
        return (
            f"online intro shorter than {MIN_ONLINE_INTRO_AT_START_MS // 1000} s from the file's first"
            f" {ONLINE_LOGO_BEFORE_MS // 1000} s: a logo at the start of the file"
        )
    return problem


def starts_late(start_ms: int, duration_ms: int) -> bool:
    """Whether a time lies after 35% of the file (``LATEST_INTRO_START_PERCENT``), where an intro or recap isn't sane by
    itself (:func:`late_intro`)."""
    return start_ms * 100 > LATEST_INTRO_START_PERCENT * duration_ms


def fits_anywhere(candidate: Candidate, duration_ms: int) -> bool:
    """Whether an intro passes every sanity check but the one of where it starts."""
    anywhere = DecisionContext(duration_ms, False, frozenset(), (), intro_anywhere=True)
    return candidate.type is MarkerType.INTRO and sanity_problem(candidate, anywhere) is None


def support_of(audio: Candidate) -> int:
    """How many other episodes of the season share the sound of a season audio answer, read from its label
    (``Candidate.origin``, "support/others": "8/9"); 0 when it has no such label."""
    support, _, others = audio.origin.partition("/")
    return int(support) if support.isdecimal() and others.isdecimal() else 0


def is_short_opening(candidate: Candidate, duration_ms: int) -> bool:
    """An intro starting in the first 2 s and shorter than 20 s (``ONLINE_LOGO_BEFORE_MS``,
    ``MIN_ONLINE_INTRO_AT_START_MS``)."""
    if candidate.type is not MarkerType.INTRO:
        return False
    length = resolve_end_ms(candidate, duration_ms) - candidate.start_ms
    return candidate.start_ms < ONLINE_LOGO_BEFORE_MS and length < MIN_ONLINE_INTRO_AT_START_MS


def heard_after_a_scene(
    audio: Candidate, listed: Sequence[Candidate], duration_ms: int, *, on_a_server: bool = False
) -> bool:
    """Whether titles season audio heard outweigh the times listed online without the show's name on screen in either
    (``Candidate.shows_name``): at least ``MIN_HEARD_OVER_LISTED`` other episodes play them, after a scene, and none of
    the times listed holds a part of them (longer titles can). Their frames aren't read for the name where a server has
    the same titles (``on_a_server``), which says as much."""
    if (audio.shows_name is not False and not on_a_server) or audio.start_ms < AFTER_A_SCENE_MS:
        return False
    end_ms = resolve_end_ms(audio, duration_ms)
    return support_of(audio) >= MIN_HEARD_OVER_LISTED and all(
        c.start_ms >= end_ms or resolve_end_ms(c, duration_ms) <= audio.start_ms for c in listed
    )


def times_problem(candidate: Candidate, ctx: DecisionContext) -> str | None:
    """:func:`sanity_problem`'s checks of the times alone, whichever source gave them."""
    d = ctx.duration_ms
    start = candidate.start_ms
    if d <= 0:
        return "duration unknown"
    if start < 0:
        return "negative start"
    if start >= d:
        return "starts past the end of the file"
    if candidate.end_ms is not None and candidate.end_ms < start:
        return "ends before it starts"
    if candidate.end_ms is not None and candidate.end_ms > d + end_allowance_ms(candidate):
        return "ends past the end of the file"
    end = resolve_end_ms(candidate, d)
    length = end - start
    if length < MIN_SEGMENT_MS:
        return "segment too short"
    if candidate.type in START_SEGMENTS:
        # An intro/recap that reaches the file end is a mis-detected chapter/scene, not a skip
        # segment -- reuse the same 2 s-from-end bound as the overshoot clamp above.
        if end >= d - EOF_CLAMP_MS:
            return f"{candidate.type.value} runs to end of file"
        anywhere = ctx.intro_anywhere and candidate.type is MarkerType.INTRO
        if not anywhere and starts_late(start, d):
            return f"{candidate.type.value} starts after {LATEST_INTRO_START_PERCENT}% of the file"
        if length > MAX_INTRO_MS:
            return f"{candidate.type.value} too long"
    else:
        window_ms = ctx.credits_window_ms if candidate.type is MarkerType.CREDITS else 0
        # Only credit text read there proves an edge's staff cards: a server or online start there may be story.
        at_part_edge = candidate.source is Source.CREDITS_TEXT and any(
            lo <= start <= hi for lo, hi in part_edges_ms(d, ctx.episode_parts)
        )
        if at_part_edge:
            return None
        if start < _earliest_placed_ms(d, window_ms):
            return f"{candidate.type.value} starts before the last {100 - EARLIEST_CREDITS_PERCENT}% of the file"
        if candidate.type is MarkerType.CREDITS and start < earliest_credits_start_ms(
            d,
            is_movie=ctx.is_movie,
            credits_window_ms=ctx.credits_window_ms,
            movie_credits_max_from_end_ms=ctx.movie_credits_max_from_end_ms,
        ):
            return f"movie credits start more than {ctx.movie_credits_max_from_end_ms // 1000} s before the end"
    return None


def end_allowance_ms(candidate: Candidate) -> int:
    """How far past the file's end a candidate may end and still be clamped to it: ``ONLINE_END_PAST_FILE_MS`` for
    credits or a preview :func:`timed_on_any_release` (their end is another release's), ``EOF_CLAMP_MS`` otherwise."""
    if candidate.type not in START_SEGMENTS and timed_on_any_release(candidate):
        return ONLINE_END_PAST_FILE_MS
    return EOF_CLAMP_MS


@dataclass(frozen=True)
class FileLimits:
    """The facts about one file that a server's own marker is checked against (:func:`unusable_server_marker`).

    Plain values so they travel to the Plex database node with a write; a new reason's facts are added here.

    Attributes:
        duration_ms: The file's duration; 0 or less when unknown.
        size: The file's size in bytes now; None when unknown (an app older than this field), or 0.
    """

    duration_ms: int
    size: int | None = None


def unusable_server_marker(candidate: Candidate, limits: FileLimits) -> str | None:
    """Why a server's own marker can't be right for this file at all, or None when it may be.

    "Keep Plex's" means using Plex's marker when Plex has already processed the file, and a server's marker stops our
    detection of its type for the same reason. Only an impossible marker is refused: one that starts before 0 or past
    the end of the file, ends past it (beyond the same 2 s clamp our answers get), ends before it starts, or is
    shorter than any real segment. That came from another cut of the file or a bad analysis, so the server counts as
    not having processed it. The placement rules our own answers must also pass (where an intro or credits may sit)
    are left out: the server may know its file better. Each new reason is added here, which the pipeline and Plex's
    publisher both call.

    Args:
        candidate: The server's marker, in the times the server serves.
        limits: This file's limits.

    Returns:
        The reason, or None when the marker may be kept (always, for a file of unknown length).
    """
    d = limits.duration_ms
    if d <= 0:
        return None
    start, end = candidate.start_ms, candidate.end_ms
    if start < 0:
        return "negative start"
    if start >= d:
        return "starts past the end of the file"
    if end is not None and end < start:
        return "ends before it starts"
    if end is not None and end > d + EOF_CLAMP_MS:
        return "ends past the end of the file"
    if resolve_end_ms(candidate, d) - start < MIN_SEGMENT_MS:
        return "segment too short"
    return None


def _fit_span(start_ms: int, end_ms: int | None, limit_ms: int) -> tuple[bool, int | None]:
    """The one rule for a span against where its file ends: one starting at or past ``limit_ms`` is dropped, and one
    ending past it, or running to the file's end, ends there.

    Returns:
        Whether the span stays, and the end it has then.
    """
    if start_ms >= limit_ms:
        return False, end_ms
    if end_ms is None or end_ms > limit_ms:
        return True, limit_ms
    return True, end_ms


class FittedCandidates(NamedTuple):
    """What :func:`fit_to_readable_end` made of the candidates: those that remain, those dropped, and the originals of
    those that remain with an earlier end."""

    candidates: list[Candidate]
    dropped: list[Candidate]
    trimmed: list[Candidate]


def fit_to_readable_end(candidates: Sequence[Candidate], end_ms: int | None) -> FittedCandidates:
    """The candidates that fit a file whose video can only be read to ``end_ms`` (it was cut short). Nothing changes
    when ``end_ms`` is None (the file is read to its stated length, or can't be told).

    Args:
        candidates: Every candidate for the file.
        end_ms: Where the file's video ends, or None.

    Returns:
        The candidates that remain in their order, those dropped and the originals of those trimmed.
    """
    if end_ms is None:
        return FittedCandidates(list(candidates), [], [])
    fitted = FittedCandidates([], [], [])
    for candidate in candidates:
        kept, end = _fit_span(candidate.start_ms, candidate.end_ms, end_ms)
        if not kept:
            logger.debug(
                "{} candidate of {} dropped: starts past the end of the file (it can be read to {} ms)",
                candidate.type.value,
                candidate.source.value,
                end_ms,
            )
            fitted.dropped.append(candidate)
            continue
        if end != candidate.end_ms:
            fitted.trimmed.append(candidate)
            candidate = replace(candidate, end_ms=end)
        fitted.candidates.append(candidate)
    return fitted


def fit_markers_to_end(markers: Sequence[Marker], end_ms: int | None) -> list[Marker]:
    """The decided markers a server can show for a file it can only play to ``end_ms``, by the rule of
    :func:`fit_to_readable_end`; all of them when ``end_ms`` is None."""
    if end_ms is None:
        return list(markers)
    fitted = []
    for marker in markers:
        kept, end = _fit_span(marker.start_ms, marker.end_ms, end_ms)
        if kept:
            fitted.append(replace(marker, end_ms=cast(int, end)))
    return fitted


def _earliest_placed_ms(duration_ms: int, window_ms: int) -> int:
    """The earliest credits or preview start the position rule keeps: the last 25 % of the file
    (``EARLIEST_CREDITS_PERCENT``), or anywhere inside a window the user chose (0 for none) that doesn't reach before
    the middle of the file (``EARLIEST_CHOSEN_CREDITS_PERCENT``).
    """

    def percent_of_file(percent: int) -> int:
        """Rounded up, so ``start >= this`` is exactly ``start * 100 >= percent * duration_ms``."""
        return -(-percent * duration_ms // 100)

    inside_window = max(duration_ms - window_ms, percent_of_file(EARLIEST_CHOSEN_CREDITS_PERCENT))
    return min(percent_of_file(EARLIEST_CREDITS_PERCENT), inside_window)


def earliest_credits_start_ms(
    duration_ms: int, *, is_movie: bool, credits_window_ms: int, movie_credits_max_from_end_ms: int
) -> int:
    """The earliest credits start rule 2 keeps for a file; :func:`sanity_problem` refuses every earlier one.

    The credit text detector reads before its tail no further than this allows (``detector.find_credits``), so the
    two read the same numbers: a start it could find earlier would only be refused here.

    Args:
        duration_ms: The file's duration.
        is_movie: The file is a movie (the movie cap applies).
        credits_window_ms: The credits window the user chose for the file's kind, 0 for Automatic.
        movie_credits_max_from_end_ms: How far before the end a movie's credits may start.

    Returns:
        Milliseconds from the start of the file: the last 25 % (or a chosen window, never before the middle), and for
        a movie no more than ``movie_credits_max_from_end_ms`` before the end.
    """
    earliest = _earliest_placed_ms(duration_ms, credits_window_ms)
    if is_movie:
        earliest = max(earliest, duration_ms - movie_credits_max_from_end_ms)
    return earliest


def credits_limits_ms(*, is_episode: bool, tv_window_s: int | None, movie_window_s: int | None) -> tuple[int, int]:
    """A file's credits window and movie cap, from the windows the user chose (``markers.credits_window``).

    Args:
        is_episode: The file is a TV episode (it has a season); anything else follows the movie window.
        tv_window_s: The window for TV episodes, None for Automatic.
        movie_window_s: The window for movies and files of unknown kind, None for Automatic.

    Returns:
        ``(credits_window_ms, movie_credits_max_from_end_ms)`` as :class:`DecisionContext` takes them: the window of
        the file's kind (0 for Automatic), and the movie cap, which follows a movie window above
        ``MOVIE_CREDITS_MAX_FROM_END_MS`` but never drops below it.
    """
    chosen = tv_window_s if is_episode else movie_window_s
    return (chosen or 0) * 1000, max(MOVIE_CREDITS_MAX_FROM_END_MS, (movie_window_s or 0) * 1000)


def independence_group(candidate: Candidate) -> str:
    if candidate.source is Source.SERVER_MARKERS_IMPORTED and candidate.copied_from in _IMPORTED_GROUP:
        return _IMPORTED_GROUP[candidate.copied_from]
    return INDEPENDENCE_GROUP.get(candidate.source, candidate.source.value)


def group_label(group: str) -> str:
    """How a reason names an independence group (:func:`independence_group`)."""
    return "IntroDB/TheIntroDB" if group == _INTRODB_GROUP else REASON_SOURCE_LABELS[Source(group)]


def no_evidence(mtype: MarkerType, proposed: Marker | None, rule: Rule, reason: str | None = None) -> TypeDecision:
    """Nothing is published for the type; ``proposed`` is the closest answer there was, kept for the Inspector. The
    reason is the rule's phrase, unless it says more (``reason``)."""
    return TypeDecision(mtype, DecisionStatus.NO_EVIDENCE, (), proposed, reason or rule.phrase, rule=rule)


def marker_is_sane(marker: Marker, ctx: DecisionContext) -> bool:
    """Whether a composed marker's times pass :func:`sanity_problem`. The online-logo check judges an online answer as
    it came, not a marker composed from one it kept and another source's edge, so it isn't asked here."""
    probe = Candidate(marker.type, marker.start_ms, marker.end_ms, Source(marker.decided_by[0]))
    return times_problem(probe, ctx) is None


def chosen_chapter(chapters: Iterable[Candidate], duration_ms: int) -> Candidate:
    """The chapter of a type the rules decide from (rule 3), of at least one: the first intro or recap chapter, or the
    last credits or preview one; on a tied start, the one with the earlier end (shorter skip)."""

    def key(c: Candidate) -> tuple[int, int]:
        return c.start_ms if c.type in START_SEGMENTS else -c.start_ms, resolve_end_ms(c, duration_ms)

    return min(chapters, key=key)


def intro_chapter_length_ms(candidates: Iterable[Candidate], duration_ms: int) -> int | None:
    """How long the intro chapter the rules would decide from lasts (one episode's input to the season check).

    Args:
        candidates: The episode's evidence (only its sane intro chapters count).
        duration_ms: The episode's duration.

    Returns:
        The chosen intro chapter's length, or None when the episode has no sane intro chapter.
    """
    sanity = DecisionContext(duration_ms, False, frozenset({MarkerType.INTRO}), ())
    chapters = [
        c
        for c in candidates
        if c.source is Source.CHAPTERS and c.type is MarkerType.INTRO and sanity_problem(c, sanity) is None
    ]
    if not chapters:
        return None
    chosen = chosen_chapter(chapters, duration_ms)
    return resolve_end_ms(chosen, duration_ms) - chosen.start_ms


def intro_chapter_limit_ms(other_lengths_ms: Sequence[int]) -> int | None:
    """The longest intro chapter that may still decide alone, from the season's other intro chapters.

    Args:
        other_lengths_ms: :func:`intro_chapter_length_ms` of every other episode of the season that has one.

    Returns:
        ``max(2 x median, median + 30 s)`` rounded down (lengths are whole ms, so "longer than" is unchanged), or None
        with fewer than two other episodes.
    """
    if len(other_lengths_ms) < SEASON_INTRO_CHAPTERS_MIN_OTHERS:
        return None
    median = statistics.median(other_lengths_ms)
    return math.floor(max(2 * median, median + SEASON_INTRO_CHAPTER_MIN_MARGIN_MS))


def decided_marker(decision: TypeDecision) -> Marker:
    """The one span of a DECIDED decision still on the start rules, before a stage may add sections."""
    assert len(decision.markers) == 1, decision
    return decision.markers[0]


def timed_on_any_release(candidate: Candidate) -> bool:
    """Whether a candidate's times may come from another release than this file: IntroDB, TheIntroDB, or an importer
    plugin's copy of them (they take no duration)."""
    if candidate.source is Source.SERVER_MARKERS_IMPORTED:
        return candidate.copied_from == _TIMED_ON_ANY_RELEASE_COPY
    return candidate.source in TIMED_ON_ANY_RELEASE


def refused_only_for_starting_late(of_type: list[Candidate], ctx: DecisionContext) -> bool:
    return all(starts_late(c.start_ms, ctx.duration_ms) and fits_anywhere(c, ctx.duration_ms) for c in of_type)


def failed_sanity_reason(count: int) -> str:
    """Why a type has nothing: each of the ``count`` answers it had failed :func:`sanity_problem`."""
    answers, their = ("answer", "its") if count == 1 else ("answers", "their")
    return Rule.SANITY_FAILED.phrase.format(count=count, answers=answers, their=their)


def overlap_ms(a: TypeDecision, b: TypeDecision) -> int:
    """The most any span of ``a`` overlaps any span of ``b``."""
    return max(
        (max(0, min(x.end_ms, y.end_ms) - max(x.start_ms, y.start_ms)) for x in a.markers for y in b.markers),
        default=0,
    )


def demote(decision: TypeDecision, rule: Rule) -> TypeDecision:
    return no_evidence(decision.type, decision.markers[0] if decision.markers else None, rule)


def length_ms(candidate: Candidate, duration_ms: int) -> int:
    return resolve_end_ms(candidate, duration_ms) - candidate.start_ms
