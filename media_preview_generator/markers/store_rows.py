"""What the marker store hands out for its rows, and how single rows are read."""

from __future__ import annotations

import json
import re
import sqlite3
from collections.abc import Mapping
from dataclasses import dataclass, field
from typing import ClassVar, NamedTuple

from ..marker_types import Candidate, Marker, MarkerType, MediaIds, Source
from .decide_chapters import story_chapter_ms
from .decide_model import DecisionStatus
from .decision_rules import Note, RowState, Rule
from .importers import importer_database

SERVER_SOURCE_VALUES = (Source.SERVER_MARKERS.value, Source.SERVER_MARKERS_IMPORTED.value)


# The status older rules stored for a type they couldn't settle ("Needs review"). Nothing writes it any more,
# but old databases still hold such rows: kept so they load, read as no evidence (``decision_status``) until the file is
# decided again.
LEGACY_NEEDS_REVIEW = "needs_review"


def candidate_state(candidate: Candidate) -> RowState | None:
    """The state a candidate's own flags put its evidence row in; None without a flag."""
    if candidate.stale:
        return RowState.MADE_FOR_EARLIER_FILE
    if candidate.credit_roll:
        return RowState.CREDIT_ROLL
    if candidate.shows_name is not None:
        return RowState.NAME_SHOWN if candidate.shows_name else RowState.NAME_NOT_SHOWN
    return None


def read_detail(detail: str) -> RowState | None:
    """The state a detail says, for a row stored before the ``state`` column; None for any other detail."""
    return next((state for state in RowState if state.phrase == detail), None)


def stored_state(row: sqlite3.Row) -> RowState | None:
    """An ``evidence`` row's state. An id a newer version wrote is left out."""
    if row["state"] is None:
        return read_detail(row["detail"])
    return {state.value: state for state in RowState}.get(row["state"])


def row_candidate(row: sqlite3.Row) -> Candidate:
    """The candidate an ``evidence`` row stores (one with a type and a start).

    Its ``origin`` is rebuilt from the row's own ``label`` (e.g. a chapter title) when set, falling back to the
    replace/lookup key in ``origin``: the two differ for chapters, which share one lookup key ("") across many
    differently-titled candidates. An importer plugin's copy gets ``copied_from`` from the plugin names its row's detail
    carries, so rows stored before the database was read get it too. The flags come from the row's state
    (:func:`stored_state`).
    """
    state = stored_state(row)
    return Candidate(
        type=MarkerType(row["type"]),
        start_ms=row["start_ms"],
        end_ms=row["end_ms"],
        source=Source(row["source"]),
        confidence=row["confidence"] if row["confidence"] is not None else 1.0,
        origin=row["label"] or row["origin"],
        copied_from=importer_database(row["detail"]) if row["source"] == Source.SERVER_MARKERS_IMPORTED.value else "",
        stale=state is RowState.MADE_FOR_EARLIER_FILE,
        credit_roll=state is RowState.CREDIT_ROLL,
        shows_name={RowState.NAME_SHOWN: True, RowState.NAME_NOT_SHOWN: False}.get(state) if state else None,
    )


def decision_status(raw: str) -> DecisionStatus:
    """A stored decision's status, the removed ``needs_review`` read as no evidence."""
    return DecisionStatus.NO_EVIDENCE if raw == LEGACY_NEEDS_REVIEW else DecisionStatus(raw)


class DecisionSaid(NamedTuple):
    """What a stored decision's reason says, as ids (``decision_rules``)."""

    rule: Rule | None
    notes: frozenset[Note]
    shortening_servers: tuple[str, ...]


# A row stored before the ``rule`` column holds only the sentence. Everything below reads that sentence, and nothing
# else does.


def _phrase_pattern(phrase: str) -> str:
    """A phrase as a regular expression: ``{count}`` and ``{n}`` stand for a number, any other ``{placeholder}`` for any
    text."""
    parts = re.split(r"\{(\w+)\}", phrase)  # text and placeholder names in turn
    return "".join(
        (r"\d+" if part in ("count", "n") else ".*?") if i % 2 else re.escape(part) for i, part in enumerate(parts)
    )


# Rules whose sentence is the whole reason: a reason that only starts like one is something else.
_WHOLE_REASON = frozenset(
    {
        Rule.LOCKED,
        Rule.UNLOCKED,
        Rule.DETECTION_OFF,
        Rule.CARRIED_OVER,
        Rule.NO_EVIDENCE,
        Rule.UNCONFIRMED_OPENING,
        Rule.COPIED_OPENING,
        Rule.INTRO_RECAP_OVERLAP,
        Rule.RECAP_BACK,
    }
)
# What may follow a rule's phrase where the phrase alone would also start another sentence.
_ENDS = {
    **dict.fromkeys(_WHOLE_REASON, "$"),
    Rule.CHAPTERS: "(?=; |$)",
    Rule.KEPT_OWN: ".*(?<=own marker|wn markers)$",
}
# Whole reasons first: a lone answer's template also fits the longer sentence about an unconfirmed opening.
_RULE_PATTERNS = tuple(
    (rule, re.compile(_phrase_pattern(rule.phrase) + _ENDS.get(rule, "")))
    for rule in sorted(Rule, key=lambda rule: rule not in _WHOLE_REASON)
)
_SHORTENED_RE = re.compile(rf"; {re.escape(Note.SHORTENED.phrase)}(?: \(([^)]*)\))?(?=; |$)")
_LATER_SECTIONS_RE = re.compile(rf"; {_phrase_pattern(Note.LATER_SECTIONS.phrase)}")


def read_sentence(reason: str) -> DecisionSaid:
    """What a reason says, worked out of its words, for a row stored before the ids were.

    Args:
        reason: The stored reason.

    Returns:
        The rule it starts with (None for a sentence no rule writes now), every note it contains, and the servers its
        shortened start names.
    """
    rule = next((rule for rule, pattern in _RULE_PATTERNS if pattern.match(reason)), None)
    notes = {
        note
        for note in (Note.SHARED_PART, Note.LATEST_START, Note.AUDIO_OVER_CHAPTER, Note.LATE_INTRO)
        if note.phrase in reason
    }
    if f"; {Note.START_FROM_TEXT.phrase}" in reason:
        notes.add(Note.START_FROM_TEXT)
    if _LATER_SECTIONS_RE.search(reason):
        notes.add(Note.LATER_SECTIONS)
    shortened = _SHORTENED_RE.search(reason)
    servers: tuple[str, ...] = ()
    if shortened:
        notes.add(Note.SHORTENED)
        servers = tuple(shortened.group(1).split(", ")) if shortened.group(1) else ()
    return DecisionSaid(rule, frozenset(notes), servers)


def decision_said(row: sqlite3.Row) -> DecisionSaid:
    """A ``decisions`` row's rule, notes and shortening servers. An id a newer version wrote is left out."""
    if row["rule"] is None:
        return read_sentence(row["reason"])
    rules, notes = {rule.value: rule for rule in Rule}, {note.value: note for note in Note}
    return DecisionSaid(
        rules.get(row["rule"]),
        frozenset(notes[n] for n in json.loads(row["notes"]) if n in notes),
        tuple(json.loads(row["shortening_servers"])),
    )


@dataclass(frozen=True)
class FileRecord:
    """A row of ``files``.

    ``missing_since`` is when a job or the missing-file sweep found the file gone from disk (``mark_missing``); None
    while it is there. A missing file keeps everything stored about it and is only left out of what lists files to
    work on, until it is seen again. ``original_title`` is the film's title in its original language, as a server
    listing gave it; None until one did.
    """

    id: int
    canonical_path: str
    size: int
    mtime_ns: int
    duration_ms: int | None
    season_key: str | None
    is_movie: bool
    missing_since: str | None = None
    original_title: str | None = None


@dataclass(frozen=True)
class EvidenceRow:
    """One stored evidence row; ``type`` is None for "looked it up, nothing there".

    ``label`` is the candidate's own title, e.g. a chapter name or season audio's "10/10" (empty when it has none).
    ``state`` is what code asks; ``detail`` is for people.
    """

    source: Source
    origin: str
    type: MarkerType | None
    start_ms: int | None
    end_ms: int | None
    confidence: float | None
    detail: str
    fetched_at: str
    label: str = ""
    state: RowState | None = None

    #: :attr:`found_nothing` in SQL, for an ``evidence`` row ``e``: neither kind has an end after its start.
    FOUND_NOTHING_SQL: ClassVar[str] = "e.start_ms IS e.end_ms"

    @property
    def found_nothing(self) -> bool:
        """Whether the row gives no times: an empty lookup, or credit text's answer that a credits chapter sits on
        story (``decide_chapters.chapter_over_story``)."""
        on_story = self.source is Source.CREDITS_TEXT and story_chapter_ms(self.start_ms, self.label) is not None
        return self.type is None or on_story


@dataclass(frozen=True)
class DecisionRow:
    """Stored decision for one marker type.

    ``decided_by`` is what the *proposed* marker was based on (empty when the row proposes nothing): the Inspector's
    editor shows it before the user overrides the proposal, and a proposal never reaches the ``markers`` table.
    ``told_by_others`` is the decision's (:class:`~.decide_model.TypeDecision`). ``answers`` is what the decision made
    of each stored answer of the type (:func:`~.decide.answer_outcomes`); empty when it wasn't recorded.
    """

    type: MarkerType
    status: DecisionStatus
    reason: str
    proposed_start_ms: int | None
    proposed_end_ms: int | None
    settings_fingerprint: str
    decided_at: str
    decided_by: tuple[str, ...] = ()
    told_by_others: bool = False
    answers: tuple[dict, ...] = ()
    rule: Rule | None = field(default=None, compare=False)
    notes: frozenset[Note] = field(default=frozenset(), compare=False)
    shortening_servers: tuple[str, ...] = field(default=(), compare=False)


def decision_row(row: sqlite3.Row) -> DecisionRow:
    """The :class:`DecisionRow` a ``decisions`` row stores."""
    said = decision_said(row)
    return DecisionRow(
        MarkerType(row["type"]),
        decision_status(row["status"]),
        row["reason"],
        row["proposed_start_ms"],
        row["proposed_end_ms"],
        row["settings_fingerprint"],
        row["decided_at"],
        tuple(json.loads(row["decided_by"] or "[]")),
        bool(row["told_by_others"]),
        tuple(json.loads(row["answers"] or "[]")),
        rule=said.rule,
        notes=said.notes,
        shortening_servers=said.shortening_servers,
    )


class KeptOwnFile(NamedTuple):
    """A file whose last run left a type to the server's own marker without deciding it, and its identity then."""

    type: MarkerType
    path: str
    size: int
    mtime_ns: int


@dataclass(frozen=True)
class ItemPublishStateRow:
    """What this app last left on one server item (from any file)."""

    server_id: str
    item_id: str
    markers: tuple[Marker, ...]
    status: str
    version: int
    updated_at: str
    # Types the server's own markers replaced and are kept there (Plex "Keep Plex's"); never ours in ``markers``.
    kept_types: frozenset[MarkerType] = frozenset()
    # The item's version files when this app last wrote it (Plex); None when not recorded.
    item_files: tuple[str, ...] | None = None
    # The item's files that left a type to the server's own marker without deciding it (the kept status,
    # ``outcomes.is_kept_own``), read from those files' decisions. Filled by ``published_items`` only.
    kept_own: tuple[KeptOwnFile, ...] = ()
    # Those types whose file is still the one that run saw. Filled by Check servers (``reconcile``), which reads them
    # back; kept apart from ``kept_types``, which ``published_to_item`` reads.
    own_types: frozenset[MarkerType] = frozenset()


@dataclass(frozen=True)
class PublishStateRow:
    """What we last sent to one server for one file."""

    server_id: str
    item_id: str | None
    markers: tuple[Marker, ...]
    status: str
    message: str
    updated_at: str


SHARE_WAITING = "waiting"
SHARE_SENT = "sent"
SHARE_ALREADY_THERE = "already_there"
SHARE_EPISODE_MISMATCH = "episode_mismatch"
SHARE_REFUSED = "refused"


@dataclass(frozen=True)
class ShareRow:
    """One span this app shares with TheIntroDB (a row of ``theintrodb_shares``); ``end_ms`` None runs to the end."""

    file_id: int
    type: MarkerType
    status: str
    detail: str
    kind: str
    tmdb: str | None
    imdb: str | None
    tvdb: str | None
    season: int | None
    episode: int | None
    log_title: str
    start_ms: int
    end_ms: int | None
    duration_ms: int | None
    locked: bool
    ready_at: str
    checked_at: str | None
    updated_at: str
    canonical_path: str = ""
    episode_tvdb: str | None = None
    mapping: str | None = None
    tidb_tvdb: str | None = None
    tidb_season: int | None = None
    tidb_episode: int | None = None

    @property
    def ids(self) -> MediaIds:
        """The external ids the span is sent with."""
        return MediaIds(self.kind, self.tmdb, self.imdb, self.tvdb, self.season, self.episode)

    @property
    def identity_complete(self) -> bool:
        """Whether the row holds what an episode is sent with (a movie needs no episode id)."""
        if self.kind != "episode":
            return True
        return self.episode_tvdb is not None and self.episode_tvdb.isascii() and self.episode_tvdb.isdigit()


@dataclass(frozen=True)
class FingerprintCheck:
    """A fingerprinted file for the cache sweep to look for on disk, with the identity its row had when listed.

    ``missing_long`` says the file has been marked missing (``mark_missing``) for at least as long as the sweep asked
    about.
    """

    file_id: int
    canonical_path: str
    size: int
    mtime_ns: int
    missing_long: bool = False


class PreviousDecision(NamedTuple):
    """What we last decided for one type of a file that has since been replaced.

    Attributes:
        type: The marker type.
        spans: ``(start_ms, end_ms)`` of each decided marker, in start order; empty when it needed review or had no
            evidence.
        duration_ms: The replaced file's length.
        seen_at: When the replaced file was last stored (``files.updated_at``, an ISO time): the latest one counts.
        decided_by: The sources that decided the marker (empty without one).
        versions: The stored version of each deciding source's answer (``evidence_versions``); None when the
            snapshot was kept aside by a build that didn't keep versions (``replaced_versions``).
    """

    type: MarkerType
    spans: tuple[tuple[int, int], ...]
    duration_ms: int
    seen_at: str
    decided_by: tuple[str, ...] = ()
    versions: Mapping[str, int] | None = None


# The statuses of a decision of ours (a type turned off, or left to a server's own marker, is none).
JUDGED_STATUSES = (DecisionStatus.DECIDED.value, DecisionStatus.NO_EVIDENCE.value, LEGACY_NEEDS_REVIEW)


class EndPictureKey(NamedTuple):
    """What one end-picture share was measured on: ``file_a``'s candidate intro (``start_ms``-``end_ms`` on its side)
    against the same stretch of ``file_b``, ``offset_ms`` later there."""

    file_a: int
    file_b: int
    start_ms: int
    end_ms: int
    offset_ms: int


@dataclass(frozen=True)
class CachedShare:
    """A cached end-picture share (None: no frames could be compared), and where the cards both files show end (ms;
    None: not looked for)."""

    share: float | None
    card_ends_ms: tuple[int, ...] | None = None


@dataclass(frozen=True)
class StoredFingerprint:
    """A cached chromaprint fingerprint (raw little-endian uint32 points; empty for a file without audio)."""

    file_id: int
    window: str
    start_s: float
    length_s: float
    algorithm: int
    points: bytes
