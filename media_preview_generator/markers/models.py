"""Core value types for Intro & Credits. All times are integer milliseconds."""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from datetime import UTC, datetime
from enum import Enum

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


def utcnow() -> datetime:
    """The current time (UTC); the default clock of jobs and triggers, replaced in tests."""
    return datetime.now(UTC)
