"""Core value types for Intro & Credits, and which markers a file's length allows. All times are integer
milliseconds."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass, replace
from enum import Enum
from typing import cast

# Plex's own maximum seen on a real library is 9 (from noise); Jellyfin's plugin accepts 64 segments.
MAX_CREDITS_SPANS = 8


class MarkerType(str, Enum):
    """Segment types we can decide and publish."""

    INTRO = "intro"
    CREDITS = "credits"
    RECAP = "recap"
    PREVIEW = "preview"

    @property
    def max_spans(self) -> int:
        """How many spans one file may hold of this type."""
        return MAX_CREDITS_SPANS if self is MarkerType.CREDITS else 1


class Source(str, Enum):
    """Where a candidate came from."""

    CHAPTERS = "chapters"
    THEINTRODB = "theintrodb"
    INTRODB = "introdb"
    SKIPDB = "skipdb"
    SEASON_AUDIO = "season_audio"
    CREDITS_TEXT = "credits_text"
    SERVER_MARKERS = "server_markers"
    # Markers on a Jellyfin/Emby server with importer plugins of a crowd database (IntroDB/TheIntroDB, SkipDB, AniSkip):
    # a copy, not a second opinion; the copy counts as that database's group.
    SERVER_MARKERS_IMPORTED = "server_markers_imported"
    USER = "user"
    # A season's only episode matched against the previous season's cached fingerprints: a hint that
    # needs a second source. Last in the enum so the order tie-break of the other sources doesn't move.
    SEASON_AUDIO_PREVIOUS = "season_audio_previous"


# What a source is called wherever a person reads it: the job log, decision reasons and the job summary's "Decided by"
# counts (web/static/js/app.js MARKER_SOURCE_NAMES). Proper nouns keep their capitals; the rest read mid-sentence.
SOURCE_LABELS: dict[Source, str] = {
    Source.CHAPTERS: "chapters",
    Source.THEINTRODB: "TheIntroDB",
    Source.INTRODB: "IntroDB",
    Source.SKIPDB: "SkipDB",
    Source.SEASON_AUDIO: "season audio",
    Source.SEASON_AUDIO_PREVIOUS: "last season's audio",
    Source.CREDITS_TEXT: "credit text",
    Source.SERVER_MARKERS: "server markers",
    Source.SERVER_MARKERS_IMPORTED: "server markers",
    Source.USER: "your edits",
}
# The crowd databases this app asks.
ONLINE_SOURCES: frozenset[Source] = frozenset({Source.INTRODB, Source.THEINTRODB, Source.SKIPDB})
# Season audio: this season's episodes matched with one another, and the hint taken from the previous season.
SEASON_AUDIO_SOURCES: frozenset[Source] = frozenset({Source.SEASON_AUDIO, Source.SEASON_AUDIO_PREVIOUS})
# Markers already on a server: agreement evidence that may shorten a skip and add the credits it marks again after a
# scene, never a type's sole source.
SERVER_SOURCES: frozenset[Source] = frozenset({Source.SERVER_MARKERS, Source.SERVER_MARKERS_IMPORTED})
# The evidence detail of a server's own marker made for an earlier file at this path (``Candidate.stale``): how the flag
# is stored, and what the Inspector shows beside it.
STALE_SERVER_MARKERS_DETAIL = (
    "Made for an earlier file at this path (the file was replaced since); not a second opinion"
)
# The evidence detail of the credits reader's roll candidate (``Candidate.credit_roll``): how the flag is stored.
CREDITS_ROLL_DETAIL = "The credit roll: the last credits section the reader found"
# The evidence detail of titles whose frames were read (``Candidate.shows_name``): how the flag is stored, and
# what the Inspector shows beside it.
NAME_SHOWN_DETAILS = {True: "The show's name is on screen", False: "No frame shows the show's name on its own"}


@dataclass(frozen=True)
class Candidate:
    """One source's claim about a segment.

    Attributes:
        type: Segment type.
        start_ms: Start offset.
        end_ms: End offset, or None when the segment runs to the end of the file.
        source: Evidence source.
        confidence: Source-reported confidence 0-1. It never outranks source order: candidates
            are ranked by the user's source order, then `Source` enum declaration order (e.g. two
            sources both absent from the user's order), then higher confidence (NaN or infinite
            counts as 0.0), then the shorter skip. Chapter selection ignores confidence (first
            intro/recap chapter, last credits/preview chapter, the earlier end on a tied start).
        origin: Free text that says where the claim comes from: the server id for server markers, the chapter title for
            chapters, "support/others" for season audio (``decide_model.support_of``), and for credit text the credit
            words read or the hint of the chapter the frames were read against (``decide_chapters.chapter_hint``).
        copied_from: For markers an importer plugin wrote (``server_markers_imported``): the crowd database the plugin
            imports, "introdb" (IntroDB or TheIntroDB), "skipdb" or "aniskip"; "" when it can't be told.
        stale: For a server's own marker: it was made for an earlier file at this path (Plex keeps an item's markers
            when its file is replaced). ``decide`` drops it on entry, so it confirms, decides and shortens nothing,
            as an unusable server answer doesn't; stored with :data:`STALE_SERVER_MARKERS_DETAIL` as its detail.
        credit_roll: For the credits reader's candidates: this one holds the credit roll (its other candidates are
            sections read before it). The origin can't say it (a chapter label, or no words); stored with
            :data:`CREDITS_ROLL_DETAIL` as its detail.
        shows_name: For season audio's short opening, or titles it heard that people list elsewhere: whether the show's
            name is on screen during them, None when that wasn't read. True for titles it found by the name. Stored with
            :data:`NAME_SHOWN_DETAILS` as its detail.
    """

    type: MarkerType
    start_ms: int
    end_ms: int | None
    source: Source
    confidence: float = 1.0
    origin: str = ""
    copied_from: str = ""
    stale: bool = False
    credit_roll: bool = False
    shows_name: bool | None = None


@dataclass(frozen=True)
class Marker:
    """A decided segment: the desired state servers are projected from."""

    type: MarkerType
    start_ms: int
    end_ms: int
    decided_by: tuple[str, ...]
    locked: bool = False


def ordered_spans(markers: Iterable[Marker]) -> tuple[Marker, ...]:
    """Return ``markers`` sorted by start."""
    return tuple(sorted(markers, key=lambda marker: marker.start_ms))


def spans_problem(mtype: MarkerType, markers: Sequence[Marker]) -> str | None:
    """Say what is wrong with a type's answer, or None when it is valid.

    The text reaches the API error, so it reads as a sentence.

    Args:
        mtype: The type every span must have.
        markers: The type's spans.

    Returns:
        One short problem, or None when the spans are of ``mtype``, within ``max_spans``, each ending after it
        starts, and not overlapping (touching is fine).
    """
    if any(marker.type is not mtype for marker in markers):
        return f"a section of another type is among the {mtype.value} sections"
    if len(markers) > mtype.max_spans:
        if mtype.max_spans == 1:
            return f"{mtype.value} can have only one section"
        return f"{mtype.value} can have at most {mtype.max_spans} sections"
    if any(marker.end_ms <= marker.start_ms for marker in markers):
        return f"a {mtype.value} section ends before it starts"
    ordered = ordered_spans(markers)
    if any(after.start_ms < before.end_ms for before, after in zip(ordered, ordered[1:], strict=False)):
        return f"{mtype.value} sections overlap"
    return None


@dataclass(frozen=True)
class FileIdentity:
    """File identity: path + size + mtime."""

    canonical_path: str
    size: int
    mtime_ns: int


@dataclass(frozen=True)
class MediaIds:
    """External ids for online lookups."""

    kind: str = "unknown"  # "movie" | "episode" | "unknown"
    tmdb: str | None = None
    imdb: str | None = None
    tvdb: str | None = None
    season: int | None = None
    episode: int | None = None

    @property
    def is_episode(self) -> bool:
        """Whether these ids describe a TV episode."""
        return self.kind == "episode"


# An end this near the file's end is the file's end: a source's idea of the file's length can be a little off. A
# convention, not measured.
EOF_CLAMP_MS = 2_000
# The shortest marker worth a skip button. A convention, not measured.
MIN_SEGMENT_MS = 3_000


def resolve_end_ms(candidate: Candidate, duration_ms: int) -> int:
    """Resolve a candidate's end offset against the file duration.

    Clamps to duration_ms when the candidate has no end or overshoots; the bound on how much overshoot is tolerable
    (2 s, or 5 s for online credits timed on another release) is enforced by ``decide_model.sanity_problem``, not here.

    Args:
        candidate: The candidate whose end offset to resolve.
        duration_ms: The file's duration in milliseconds.

    Returns:
        The end offset in milliseconds, never greater than duration_ms.
    """
    if candidate.end_ms is None:
        return duration_ms
    return min(candidate.end_ms, duration_ms)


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


def fit_span(start_ms: int, end_ms: int | None, limit_ms: int) -> tuple[bool, int | None]:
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


def fit_markers_to_end(markers: Sequence[Marker], end_ms: int | None) -> list[Marker]:
    """The decided markers a server can show for a file it can only play to ``end_ms``, by the rule of
    ``decide_model.fit_to_readable_end``; all of them when ``end_ms`` is None."""
    if end_ms is None:
        return list(markers)
    fitted = []
    for marker in markers:
        kept, end = fit_span(marker.start_ms, marker.end_ms, end_ms)
        if kept:
            fitted.append(replace(marker, end_ms=cast(int, end)))
    return fitted
