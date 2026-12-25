"""SQLite store for Intro & Credits.

Writes go through one connection under the store's lock, several statements in a ``BEGIN IMMEDIATE`` transaction.
Reads run on pooled read-only connections and, with WAL, wait for neither the lock nor a writer. Only a thread inside
its own transaction reads on the writing connection, so it sees what it has written.
"""

from __future__ import annotations

import functools
import glob
import hashlib
import json
import os
import re
import sqlite3
import threading
import urllib.parse
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from types import MappingProxyType
from typing import Any, NamedTuple, cast

from loguru import logger

from .decide import (
    KNOWN_PICTURES_REASON,
    KNOWN_TITLES_REASON,
    DecisionStatus,
    TypeDecision,
    story_chapter_ms,
)
from .models import (
    CREDITS_ROLL_DETAIL,
    NAME_SHOWN_DETAILS,
    SERVER_SOURCES,
    STALE_SERVER_MARKERS_DETAIL,
    Candidate,
    FileIdentity,
    Marker,
    MarkerType,
    MediaIds,
    Source,
    ordered_spans,
    spans_problem,
)
from .outcomes import VERSIONS_WAITING, is_kept_own
from .sources.server_markers import importer_database

SCHEMA_VERSION = 4
# The lookup key of the version row that marks a file whose stored length was measured again.
DURATION_REMEASURED = "duration-remeasured"
# The rule the stamp was made under. v1 stamps came from a rule that took the video's end for a truncated film's real
# length (Iron Man 2 stored 51:10 of 2:05), so a v1-stamped file is measured once more under the current rule.
DURATION_REMEASURE_VERSION = 2
_SERVER_SOURCE_VALUES = (Source.SERVER_MARKERS.value, Source.SERVER_MARKERS_IMPORTED.value)
# A file Check servers took for a server isn't taken for it again sooner (it may not have run: gone from disk, cancelled).
_RECHECK_TAKEN_AGAIN = timedelta(days=1)
# ``meta`` key: the last file id whose fingerprint the cache sweep checked (``fingerprint_checks``).
_FINGERPRINT_CHECKED_UP_TO = "fingerprint_checked_up_to"
# ``meta`` keys: the last file id the missing-file sweep checked among files on disk, and among files marked missing
# (``file_checks``).
_FILES_CHECKED_UP_TO = "files_checked_up_to"
_MISSING_CHECKED_UP_TO = "missing_files_checked_up_to"
# A pair's cached runs are versioned ``PAIR_RUNS_VERSION + step × speeds`` (``audio.season.SeasonClock``, which
# takes the step from here): caching a pair drops its rows of another runs version, which nothing reads again.
PAIR_VERSION_STEP = 1_000
# How far a replaced file's length may be from the new one's for the carry-over (``carry_over``): a snapshot with no
# marker doesn't replace one with a marker unless their lengths are this close (a run over a half-copied file reads a
# wrong length and finds nothing).
REPLACED_LENGTH_TOLERANCE_MS = 1_000
# The fingerprint window whose points ``season_pair_runs`` runs are matched from: ``audio.fingerprint.WINDOW`` (which
# imports this module, so it can't be imported here; test_store_audio pins the two together).
SEASON_PAIR_WINDOW = "intro"

_IDENTITY_FAILURE_TABLES = (
    "member_probe_failures",
    "member_fingerprint_failures",
    "credits_text_timeouts",
    "end_picture_failures",
)


# Tables whose rows go when a file's identity changes (``upsert_file``) and when its answer is forgotten
# (``forget_file``), by ``file_id``. ``theintrodb_shares`` is cleared next to them, except spans already sent.
_PER_FILE_ANSWER_TABLES = (
    "evidence",
    "evidence_versions",
    "fingerprints",
    "decisions",
    "server_kinds",
    "publish_basis",
    "detector_runs",
    "detector_failures",
    "intro_chapter_limits",
    "server_marker_rereads",
    "frame_rates",
    "version_reruns",
)
# Tables keyed by two files (a matched pair), cleared for either.
_PAIR_TABLES = ("season_pair_runs", "season_end_pictures")


def _identity_failures_table(table: str) -> str:
    """The CREATE TABLE statement of one of the ``_IDENTITY_FAILURE_TABLES``.

    Args:
        table: One of the table names.

    Returns:
        The statement.
    """
    return f"""CREATE TABLE IF NOT EXISTS {table} (
        canonical_path TEXT PRIMARY KEY,
        size INTEGER NOT NULL,
        mtime_ns INTEGER NOT NULL,
        failed_at TEXT NOT NULL)"""


_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS meta (key TEXT PRIMARY KEY, value TEXT NOT NULL)",
    """CREATE TABLE IF NOT EXISTS files (
        id INTEGER PRIMARY KEY,
        canonical_path TEXT NOT NULL UNIQUE,
        size INTEGER NOT NULL,
        mtime_ns INTEGER NOT NULL,
        duration_ms INTEGER,
        season_key TEXT,
        is_movie INTEGER NOT NULL DEFAULT 0,
        updated_at TEXT NOT NULL,
        missing_since TEXT,
        original_title TEXT)""",
    "CREATE INDEX IF NOT EXISTS idx_files_season ON files(season_key)",
    "CREATE INDEX IF NOT EXISTS idx_files_identity ON files(size, mtime_ns)",
    """CREATE TABLE IF NOT EXISTS fingerprints (
        file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
        window TEXT NOT NULL,
        start_s REAL NOT NULL,
        length_s REAL NOT NULL,
        algorithm INTEGER NOT NULL,
        points BLOB NOT NULL,
        PRIMARY KEY (file_id, window))""",
    """CREATE TABLE IF NOT EXISTS evidence (
        id INTEGER PRIMARY KEY,
        file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
        source TEXT NOT NULL,
        origin TEXT NOT NULL DEFAULT '',
        label TEXT NOT NULL DEFAULT '',
        type TEXT,
        start_ms INTEGER,
        end_ms INTEGER,
        confidence REAL,
        detail TEXT NOT NULL DEFAULT '',
        fetched_at TEXT NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS idx_evidence_file ON evidence(file_id, source, origin)",
    # The chapter rules / parser / reader version one lookup's evidence rows were made with: a different version in
    # this build means the rows are derived again (an unchanged file is otherwise never probed or asked again).
    """CREATE TABLE IF NOT EXISTS evidence_versions (
        file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
        source TEXT NOT NULL,
        origin TEXT NOT NULL DEFAULT '',
        version INTEGER NOT NULL,
        PRIMARY KEY (file_id, source, origin))""",
    # ``locked_at`` is when the user locked the row, kept apart from ``updated_at`` so re-deciding or re-publishing
    # around a lock can't overwrite the date the Inspector shows for the user's own edit. NULL on unlocked rows.
    """CREATE TABLE IF NOT EXISTS markers (
        file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
        type TEXT NOT NULL,
        start_ms INTEGER NOT NULL,
        end_ms INTEGER NOT NULL,
        decided_by TEXT NOT NULL,
        locked INTEGER NOT NULL DEFAULT 0,
        updated_at TEXT NOT NULL,
        locked_at TEXT,
        PRIMARY KEY (file_id, type, start_ms))""",
    # ``decided_by`` holds the PROPOSED marker's sources (JSON list, ``[]`` when there is no proposal): a proposal has
    # no row in ``markers``, and the editor shows what it was based on before the user overrides it.
    """CREATE TABLE IF NOT EXISTS decisions (
        file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
        type TEXT NOT NULL,
        status TEXT NOT NULL,
        reason TEXT NOT NULL,
        proposed_start_ms INTEGER,
        proposed_end_ms INTEGER,
        settings_fingerprint TEXT NOT NULL,
        decided_at TEXT NOT NULL,
        decided_by TEXT NOT NULL DEFAULT '[]',
        told_by_others INTEGER NOT NULL DEFAULT 0,
        PRIMARY KEY (file_id, type))""",
    # markers_hash and verified_at are no longer written (always NULL); the columns stay until a schema bump.
    """CREATE TABLE IF NOT EXISTS publish_state (
        file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
        server_id TEXT NOT NULL,
        item_id TEXT,
        markers_hash TEXT,
        markers_json TEXT NOT NULL DEFAULT '[]',
        status TEXT NOT NULL,
        message TEXT NOT NULL DEFAULT '',
        updated_at TEXT NOT NULL,
        verified_at TEXT,
        PRIMARY KEY (file_id, server_id))""",
    "CREATE INDEX IF NOT EXISTS idx_publish_state_item ON publish_state(server_id, item_id)",
    # What this app last left on a server item, whichever file published it: Plex serves one marker set per item
    # across all its versions. Not tied to a file row, so replacing or removing a file keeps it.
    """CREATE TABLE IF NOT EXISTS item_publish_state (
        server_id TEXT NOT NULL,
        item_id TEXT NOT NULL,
        markers_json TEXT NOT NULL DEFAULT '[]',
        status TEXT NOT NULL,
        version INTEGER NOT NULL,
        updated_at TEXT NOT NULL,
        PRIMARY KEY (server_id, item_id))""",
    # Marker types a server's own detection replaced on an item whose server is set to keep them ("Keep Plex's").
    # A separate table so a markers.db from before it only gains the table.
    """CREATE TABLE IF NOT EXISTS item_kept_types (
        server_id TEXT NOT NULL,
        item_id TEXT NOT NULL,
        type TEXT NOT NULL,
        PRIMARY KEY (server_id, item_id, type))""",
    # The version files a server item had when this app last wrote its markers (Plex: one set for every version).
    """CREATE TABLE IF NOT EXISTS item_versions (
        server_id TEXT NOT NULL,
        item_id TEXT NOT NULL,
        files_json TEXT NOT NULL,
        PRIMARY KEY (server_id, item_id))""",
    # What a file's last publish to a server was based on: its decided set and the item row version it saw.
    """CREATE TABLE IF NOT EXISTS publish_basis (
        file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
        server_id TEXT NOT NULL,
        decided_hash TEXT NOT NULL,
        item_version INTEGER NOT NULL,
        PRIMARY KEY (file_id, server_id))""",
    # The media server's own kind for a file (movie / episode / unknown), so it isn't asked again every run.
    """CREATE TABLE IF NOT EXISTS server_kinds (
        file_id INTEGER PRIMARY KEY REFERENCES files(id) ON DELETE CASCADE,
        kind TEXT NOT NULL,
        confirmed_at TEXT NOT NULL)""",
    # Runs the v3 matcher found between two fingerprinted files. file_a is the matcher's first argument: the matcher
    # isn't symmetric, and the season step always pairs two files the same way round. One row per version:
    # the version names the speed each side was matched at, and a file at another frame rate than most of its season
    # is matched at both to tell which one its audio plays at. The cache before this one kept one row per pair
    # (``season_pairs``); it is only a cache, so it is dropped.
    "DROP TABLE IF EXISTS season_pairs",
    """CREATE TABLE IF NOT EXISTS season_pair_runs (
        file_a INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
        file_b INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
        matcher_version INTEGER NOT NULL,
        runs_json TEXT NOT NULL,
        PRIMARY KEY (file_a, file_b, matcher_version))""",
    "CREATE INDEX IF NOT EXISTS idx_season_pair_runs_b ON season_pair_runs(file_b)",
    # Season audio's end-picture check (``audio.end_picture``): the share of matching frames at the end of file_a's
    # candidate intro (start_ms-end_ms on its side) and the same stretch of file_b, offset_ms later there. NULL: no
    # frames could be compared. A separate table, so a markers.db from before it only gains it.
    """CREATE TABLE IF NOT EXISTS season_end_pictures (
        file_a INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
        file_b INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
        start_ms INTEGER NOT NULL,
        end_ms INTEGER NOT NULL,
        offset_ms INTEGER NOT NULL,
        check_version INTEGER NOT NULL,
        share REAL,
        card_ends TEXT,
        PRIMARY KEY (file_a, file_b, start_ms, end_ms, offset_ms))""",
    "CREATE INDEX IF NOT EXISTS idx_season_end_pictures_b ON season_end_pictures(file_b)",
    # What a local detector's last answer for a file was based on (season audio: the season's fingerprinted files), so
    # it runs again only when that changes.
    """CREATE TABLE IF NOT EXISTS detector_runs (
        file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
        source TEXT NOT NULL,
        signature TEXT NOT NULL,
        run_at TEXT NOT NULL,
        PRIMARY KEY (file_id, source))""",
    # What a local detector's last failed attempt for a file was based on (season audio: its own fingerprint failed), so
    # other files' runs don't ask for it again until that changes.
    """CREATE TABLE IF NOT EXISTS detector_failures (
        file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
        source TEXT NOT NULL,
        signature TEXT NOT NULL,
        failed_at TEXT NOT NULL,
        PRIMARY KEY (file_id, source))""",
    # The season's limit on an intro chapter deciding alone that a file's last decisions used (NULL: none), so a later
    # run of any episode of the season can tell which siblings were decided with a limit that has since changed.
    """CREATE TABLE IF NOT EXISTS intro_chapter_limits (
        file_id INTEGER PRIMARY KEY REFERENCES files(id) ON DELETE CASCADE,
        limit_ms INTEGER,
        decided_at TEXT NOT NULL)""",
    # A file's video frame rate as ffprobe read it (NULL: probed, no rate: no video stream, or none it reports), with
    # the identity it was read from: a row whose identity isn't the file's counts as unread. Season audio matches 25 fps
    # and film-rate releases at one speed, and decide reads online times on the file's clock by it (``markers.speed``).
    # A separate table, so a markers.db from before it only gains it.
    """CREATE TABLE IF NOT EXISTS frame_rates (
        file_id INTEGER PRIMARY KEY REFERENCES files(id) ON DELETE CASCADE,
        size INTEGER NOT NULL,
        mtime_ns INTEGER NOT NULL,
        frame_rate REAL)""",
    # What a file's decisions were before a new file replaced it at its path (a transcode, a same-named upgrade), per
    # type we had decided, needed review for or found nothing for: its spans (JSON ``[[start_ms, end_ms], ...]``,
    # ``[]``: none decided) and the sources that decided them, the replaced file's length and when it was last stored. A new identity clears the file's decisions; the carry-over
    # (``carry_over``) reads this instead. Migration 3 creates it for a markers.db from before it.
    """CREATE TABLE IF NOT EXISTS replaced_decisions (
        file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
        type TEXT NOT NULL,
        spans TEXT NOT NULL DEFAULT '[]',
        decided_by TEXT NOT NULL DEFAULT '[]',
        duration_ms INTEGER NOT NULL,
        seen_at TEXT NOT NULL,
        PRIMARY KEY (file_id, type))""",
    # The versions of the answers that decided a ``replaced_decisions`` row's marker, per deciding source (JSON
    # ``{source: version}``), kept aside with it: the carry-over drops a marker only content detectors decided once a
    # newer version of them read the new file and found nothing. ``seen_at`` is the row's own: a row a build without
    # this table wrote (one from before it, or a rollback) matches none (``carry_over`` bounds its versions by what
    # such builds had). A separate table, so a markers.db from before it only gains it.
    """CREATE TABLE IF NOT EXISTS replaced_versions (
        file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
        type TEXT NOT NULL,
        seen_at TEXT NOT NULL,
        versions TEXT NOT NULL DEFAULT '{}',
        PRIMARY KEY (file_id, type))""",
    # Files a step couldn't read, with the identity they had then, so the step isn't repeated until that identity
    # changes or the entry is old. Not tied to a file row: an unreadable file never gets one. Four tables of one shape:
    # a season member's ffprobe, a file's fingerprint (kept apart from probe failures, which also stop a member's
    # chapters being read), a credit text decode that timed out, and season audio's end-picture read.
    *(_identity_failures_table(table) for table in _IDENTITY_FAILURE_TABLES),
    # A server's empty (or unusable) answer for a file, asked again by Check servers: how many times it was read again
    # without markers (the backoff step; gone once the answer has markers or the file changes), when the last re-read
    # that couldn't replace the answer happened (the backoff counts from it), and when Check servers last took the
    # file for it: once the file ran, or at once for a file it can't run (gone from disk, not in that library), so
    # those take turns with the rest.
    """CREATE TABLE IF NOT EXISTS server_marker_rereads (
        file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
        server_id TEXT NOT NULL,
        rereads INTEGER NOT NULL DEFAULT 0,
        taken_at TEXT,
        failed_reread_at TEXT,
        PRIMARY KEY (file_id, server_id))""",
    # When Check servers last listed a drifted server item's files, so items it can't fix take turns with the rest.
    """CREATE TABLE IF NOT EXISTS drift_listings (
        server_id TEXT NOT NULL,
        item_id TEXT NOT NULL,
        listed_at TEXT NOT NULL,
        PRIMARY KEY (server_id, item_id))""",
    # How many times Check servers ran the files of a server item whose last publish failed, since the failure that
    # item row version records, and when it last did (the RECHECK_AFTER backoff counts from it).
    """CREATE TABLE IF NOT EXISTS failed_item_retries (
        server_id TEXT NOT NULL,
        item_id TEXT NOT NULL,
        item_version INTEGER NOT NULL,
        retries INTEGER NOT NULL,
        retried_at TEXT NOT NULL,
        PRIMARY KEY (server_id, item_id))""",
    """CREATE TABLE IF NOT EXISTS source_usage (
        source TEXT NOT NULL,
        day TEXT NOT NULL,
        used INTEGER,
        limit_ INTEGER,
        remaining INTEGER,
        updated_at TEXT NOT NULL,
        PRIMARY KEY (source, day))""",
    # An online source's last answer for each episode of a series ("found" or "no entry"), keyed by the id the lookup
    # was sent with, so a series the source has nothing for stops costing its daily budget
    # (``record_series_lookup``). Not tied to a file row: a replaced episode keeps its series' answers.
    """CREATE TABLE IF NOT EXISTS series_lookups (
        source TEXT NOT NULL,
        series_key TEXT NOT NULL,
        episode TEXT NOT NULL,
        found INTEGER NOT NULL,
        answered_at TEXT NOT NULL,
        PRIMARY KEY (source, series_key, episode))""",
    # When a source's lookups of a series were paused: the pause runs from here (later "no entry" answers don't extend
    # it), and only "no entry" answers after it ended can start the next one. A separate table, so a markers.db that
    # already has ``series_lookups`` only gains it.
    """CREATE TABLE IF NOT EXISTS series_pauses (
        source TEXT NOT NULL,
        series_key TEXT NOT NULL,
        paused_at TEXT NOT NULL,
        PRIMARY KEY (source, series_key))""",
    # The version of a detector (or other stored rule) a file was last taken to be read again for, because an answer
    # its decisions rest on was from an older one (``markers.versions``): it isn't taken again until that version rises.
    # For the decision rules (``decide.DECIDE_RULES``) every run that decides the file records the version it used.
    # A separate table, so a markers.db from before it only gains it.
    """CREATE TABLE IF NOT EXISTS version_reruns (
        file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
        detector TEXT NOT NULL,
        version INTEGER NOT NULL,
        taken_at TEXT NOT NULL,
        PRIMARY KEY (file_id, detector))""",
    # Files the user set to send this app's markers to every server whatever its setting ("Keep Plex's" included): a
    # choice about the path, not an answer, so a new file at the path keeps it and clearing the answer leaves it. A
    # separate table, so a markers.db from before it only gains it.
    """CREATE TABLE IF NOT EXISTS file_use_ours (
        file_id INTEGER PRIMARY KEY REFERENCES files(id) ON DELETE CASCADE,
        set_at TEXT NOT NULL)""",
    # What this app shares with TheIntroDB, one row per file and type (``markers.share``): waiting out its 24 hours,
    # sent, or left unsent with the reason. ``end_ms`` NULL is a span that runs to the end of the file. A separate
    # table, so a markers.db from before it only gains it.
    """CREATE TABLE IF NOT EXISTS theintrodb_shares (
        file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
        type TEXT NOT NULL,
        status TEXT NOT NULL,
        detail TEXT NOT NULL DEFAULT '',
        kind TEXT NOT NULL,
        tmdb TEXT,
        imdb TEXT,
        tvdb TEXT,
        season INTEGER,
        episode INTEGER,
        episode_title TEXT,
        episode_tvdb TEXT,
        mapping TEXT,
        tidb_tvdb TEXT,
        tidb_season INTEGER,
        tidb_episode INTEGER,
        log_title TEXT NOT NULL,
        start_ms INTEGER NOT NULL,
        end_ms INTEGER,
        duration_ms INTEGER,
        locked INTEGER NOT NULL DEFAULT 0,
        ready_at TEXT NOT NULL,
        checked_at TEXT,
        updated_at TEXT NOT NULL,
        PRIMARY KEY (file_id, type))""",
    "CREATE INDEX IF NOT EXISTS idx_theintrodb_shares_ready ON theintrodb_shares(status, ready_at)",
)

# Ordered migrations: _MIGRATIONS[v] holds the statements that take an existing database from schema version v to
# v+1. Only a change an older build can't live with takes a version: it refuses the newer database. A plain new column
# goes in _ADDED_COLUMNS instead, and a new table only in _SCHEMA.
_MIGRATIONS: dict[int, tuple[str, ...]] = {
    1: (
        "ALTER TABLE markers ADD COLUMN locked_at TEXT",
        "ALTER TABLE decisions ADD COLUMN decided_by TEXT NOT NULL DEFAULT '[]'",
    ),
    2: ("ALTER TABLE files ADD COLUMN missing_since TEXT",),
    # A type's answer is a list of spans: ``markers`` is keyed by start too, ``replaced_decisions`` keeps its spans as
    # JSON. SQLite can't change a primary key in place, so both tables are rebuilt and their rows (locks included) are
    # copied. ``replaced_decisions`` joined schema 3 without a version bump, through ``_SCHEMA`` (which runs after
    # these steps), so a database from before it gains the old shape first and the copy below has a table to read.
    3: (
        """CREATE TABLE IF NOT EXISTS replaced_decisions (
            file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
            type TEXT NOT NULL,
            start_ms INTEGER,
            end_ms INTEGER,
            decided_by TEXT NOT NULL DEFAULT '[]',
            duration_ms INTEGER NOT NULL,
            seen_at TEXT NOT NULL,
            PRIMARY KEY (file_id, type))""",
        """CREATE TABLE markers_v4 (
            file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
            type TEXT NOT NULL,
            start_ms INTEGER NOT NULL,
            end_ms INTEGER NOT NULL,
            decided_by TEXT NOT NULL,
            locked INTEGER NOT NULL DEFAULT 0,
            updated_at TEXT NOT NULL,
            locked_at TEXT,
            PRIMARY KEY (file_id, type, start_ms))""",
        "INSERT INTO markers_v4 (file_id, type, start_ms, end_ms, decided_by, locked, updated_at, locked_at) "
        "SELECT file_id, type, start_ms, end_ms, decided_by, locked, updated_at, locked_at FROM markers",
        "DROP TABLE markers",
        "ALTER TABLE markers_v4 RENAME TO markers",
        """CREATE TABLE replaced_decisions_v4 (
            file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
            type TEXT NOT NULL,
            spans TEXT NOT NULL DEFAULT '[]',
            decided_by TEXT NOT NULL DEFAULT '[]',
            duration_ms INTEGER NOT NULL,
            seen_at TEXT NOT NULL,
            PRIMARY KEY (file_id, type))""",
        "INSERT INTO replaced_decisions_v4 (file_id, type, spans, decided_by, duration_ms, seen_at) "
        "SELECT file_id, type, CASE WHEN start_ms IS NULL THEN '[]' ELSE json_array(json_array(start_ms, end_ms)) END, "
        "decided_by, duration_ms, seen_at FROM replaced_decisions",
        "DROP TABLE replaced_decisions",
        "ALTER TABLE replaced_decisions_v4 RENAME TO replaced_decisions",
    ),
}

# Columns added to a table after it shipped, as ``(table, column, declaration)``. `_SCHEMA` is CREATE TABLE IF NOT
# EXISTS only, so an existing database gains them on open; an older build ignores them.
_ADDED_COLUMNS: tuple[tuple[str, str, str], ...] = (
    ("files", "original_title", "TEXT"),
    ("season_end_pictures", "card_ends", "TEXT"),
    ("theintrodb_shares", "episode_tvdb", "TEXT"),
    ("theintrodb_shares", "mapping", "TEXT"),
    ("theintrodb_shares", "tidb_tvdb", "TEXT"),
    ("theintrodb_shares", "tidb_season", "INTEGER"),
    ("theintrodb_shares", "tidb_episode", "INTEGER"),
    ("decisions", "told_by_others", "INTEGER NOT NULL DEFAULT 0"),
)


def backup_suffix(version: int | str) -> str:
    """The suffix of the copy made of markers.db before it is upgraded to schema ``version``."""
    return f".pre-v{version}.bak"


# The copy this build makes: an older build refuses the new schema, and the copy is what a downgrade puts back.
BACKUP_SUFFIX = backup_suffix(SCHEMA_VERSION)


class MarkerStoreUnavailable(RuntimeError):
    """markers.db can't be opened (made by a newer version, or damaged). The message says what to do."""


def _upgrade_copy(db_path: str) -> str | None:
    """The copy made before an upgrade that this build can open, the highest schema first; None when there is none."""
    openable: list[tuple[int, str]] = []
    for path in glob.glob(glob.escape(db_path) + backup_suffix("*")):
        try:
            # immutable: a copy nothing writes is read without creating -wal or -shm files beside it.
            uri = f"file:{urllib.parse.quote(os.path.abspath(path))}?mode=ro&immutable=1"
            conn = sqlite3.connect(uri, uri=True)
            conn.row_factory = sqlite3.Row
            try:
                version = MarkerStore._schema_version(conn)
            finally:
                conn.close()
        except (sqlite3.Error, ValueError):
            continue
        if version <= SCHEMA_VERSION:
            openable.append((version, path))
    return max(openable)[1] if openable else None


# The reason stored (and shown) for a type the user locked in the Inspector. `decide.decide()` writes the same words
# for a locked marker on the next run; `test_store.py` pins the two together so a save and a run never disagree.
LOCKED_BY_USER = "locked by user"
# The reason a just-unlocked type carries until the next detection run decides it again (`unlock_markers`).
UNLOCKED_PENDING = "unlocked; the next job decides this type again"
# The status older rules stored for a type they couldn't settle ("Needs review"). Nothing writes it any more,
# but old databases still hold such rows: kept so they load, read as no evidence (``_status``) until the file is
# decided again.
LEGACY_NEEDS_REVIEW = "needs_review"


def _row_detail(candidate: Candidate, detail: str) -> str:
    """The detail one evidence row stores: a flag a candidate carries is its detail, else the call's."""
    if candidate.stale:
        return STALE_SERVER_MARKERS_DETAIL
    if candidate.credit_roll:
        return CREDITS_ROLL_DETAIL
    if candidate.shows_name is not None:
        return NAME_SHOWN_DETAILS[candidate.shows_name]
    return detail


def _shows_name(detail: str | None) -> bool | None:
    """``Candidate.shows_name`` from its stored detail."""
    return next((shown for shown, stored in NAME_SHOWN_DETAILS.items() if stored == detail), None)


def _candidate(row: sqlite3.Row) -> Candidate:
    """The candidate an ``evidence`` row stores (one with a type and a start).

    Its ``origin`` is rebuilt from the row's own ``label`` (e.g. a chapter title) when set, falling back to the
    replace/lookup key in ``origin``: the two differ for chapters, which share one lookup key ("") across many
    differently-titled candidates. An importer plugin's copy gets ``copied_from`` from the plugin names its row's detail
    carries, so rows stored before the database was read get it too; the flags come from the detail the same way
    (:func:`_row_detail`).
    """
    detail = row["detail"]
    return Candidate(
        type=MarkerType(row["type"]),
        start_ms=row["start_ms"],
        end_ms=row["end_ms"],
        source=Source(row["source"]),
        confidence=row["confidence"] if row["confidence"] is not None else 1.0,
        origin=row["label"] or row["origin"],
        copied_from=importer_database(detail) if row["source"] == Source.SERVER_MARKERS_IMPORTED.value else "",
        stale=detail == STALE_SERVER_MARKERS_DETAIL,
        credit_roll=detail == CREDITS_ROLL_DETAIL,
        shows_name=_shows_name(detail),
    )


def _status(raw: str) -> DecisionStatus:
    """A stored decision's status, the removed ``needs_review`` read as no evidence."""
    return DecisionStatus.NO_EVIDENCE if raw == LEGACY_NEEDS_REVIEW else DecisionStatus(raw)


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

    @property
    def found_nothing(self) -> bool:
        """Whether the row gives no times: an empty lookup, or credit text's answer that a credits chapter sits on
        story (``decide.chapter_over_story``)."""
        on_story = self.source is Source.CREDITS_TEXT and story_chapter_ms(self.start_ms, self.label) is not None
        return self.type is None or on_story


@dataclass(frozen=True)
class DecisionRow:
    """Stored decision for one marker type.

    ``decided_by`` is what the *proposed* marker was based on (empty when the row proposes nothing): the Inspector's
    editor shows it before the user overrides the proposal, and a proposal never reaches the ``markers`` table.
    ``told_by_others`` is the decision's (:class:`~.decide.TypeDecision`).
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


def _same_identity_on_disk(path: str, size: int, mtime_ns: int) -> bool:
    """Whether the file on disk is still the one a record describes (path + size + mtime)."""
    try:
        st = os.stat(path)
    except OSError:
        return False
    return (st.st_size, st.st_mtime_ns) == (size, mtime_ns)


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
    # Types a file of the item left to the server's own marker without deciding them (the kept status,
    # ``outcomes.is_kept_own``), read from those files' decisions. Filled by ``published_items`` only, so Check servers
    # reads them back; kept apart from ``kept_types``, which ``published_to_item`` reads.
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
        return self.kind != "episode" or (self.episode_tvdb is not None and self.episode_tvdb.isdigit())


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
_JUDGED = (DecisionStatus.DECIDED.value, DecisionStatus.NO_EVIDENCE.value, LEGACY_NEEDS_REVIEW)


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


# Tables a check's cached reads come from (a file's row, its evidence, frame rate, fingerprints, decided and locked
# markers, detector runs and failures, the use-ours choice): a write to any of them moves ``MarkerStore.data_generation``.
_READ_TABLES = frozenset(
    {
        "files",
        "evidence",
        "evidence_versions",
        "frame_rates",
        "fingerprints",
        "markers",
        "detector_runs",
        "detector_failures",
        "file_use_ours",
        *_IDENTITY_FAILURE_TABLES,
    }
)
_WRITTEN_TABLE = re.compile(
    r"\s*(?:INSERT(?:\s+OR\s+\w+)?\s+INTO|REPLACE\s+INTO|UPDATE(?:\s+OR\s+\w+)?|DELETE\s+FROM)\s+(\w+)", re.IGNORECASE
)


class _WritesSeen:
    """A transaction's connection: runs what it is given and notes which tables the statements write."""

    def __init__(self, conn: sqlite3.Connection) -> None:
        self._conn = conn
        self.tables: set[str] = set()

    def _note(self, sql: str) -> None:
        written = _WRITTEN_TABLE.match(sql)
        if written:
            self.tables.add(written.group(1).lower())

    def execute(self, sql: str, *args: object) -> sqlite3.Cursor:
        self._note(sql)
        return self._conn.execute(sql, *args)  # type: ignore[arg-type]

    def executemany(self, sql: str, *args: object) -> sqlite3.Cursor:
        self._note(sql)
        return self._conn.executemany(sql, *args)  # type: ignore[arg-type]

    def __getattr__(self, name: str) -> object:
        return getattr(self._conn, name)


def read_memoised(method: Callable) -> Callable:
    """Make a read return what this thread's run (``MarkerStore.read_memo``) already read with the same arguments.

    The memo is dropped by any write this thread makes and by a write to a table the reads come from by any thread
    (``MarkerStore.data_generation``), so a repeated read sees everything a fresh one would. Lists and dicts are handed
    out as copies (their items are frozen).
    """

    @functools.wraps(method)
    def wrapper(self: MarkerStore, *args: object, **kwargs: object) -> object:
        memo = self._current_memo()
        if memo is None:
            return method(self, *args, **kwargs)
        key = (method.__name__, args, tuple(sorted(kwargs.items())))
        if key not in memo:
            memo[key] = method(self, *args, **kwargs)
        value = memo[key]
        return value.copy() if isinstance(value, list | dict | set) else value

    return wrapper


class MarkerStore:
    """Thread-safe access to ``markers.db``.

    Attributes:
        data_generation: Moves on every committed write to a table a check's reads come from (``_READ_TABLES``). A
            value cached while it was at N is out of date once it isn't N.
        season_generation: Moves with ``data_generation``, except for a write of a server's marker answer alone, which
            nothing a job keeps of a season (``season_cache.SeasonResults``) is read from. About one done file in
            thirty has its Plex markers read again, and each would otherwise end every season's kept reads.
    """

    def __init__(self, db_path: str, *, clock: Callable[[], datetime] | None = None) -> None:
        """Open (and create) the store.

        Args:
            db_path: Path to the SQLite file.
            clock: Returns the current UTC datetime (tests inject a fake clock).
        """
        os.makedirs(os.path.dirname(db_path) or ".", exist_ok=True)
        self.db_path = db_path
        self._clock = clock or (lambda: datetime.now(UTC))
        self._lock = threading.RLock()
        self._tx_owner: int | None = None
        self.data_generation = 0
        self.season_generation = 0
        self._local = threading.local()  # this thread's read memo and how many writes it has made
        self._conn = sqlite3.connect(db_path, check_same_thread=False, isolation_level=None, timeout=30)
        self._conn.row_factory = sqlite3.Row
        self._conn.execute("PRAGMA synchronous=NORMAL")
        self._conn.execute("PRAGMA foreign_keys=ON")
        self._readers: list[sqlite3.Connection] = []
        self._readers_lock = threading.Lock()
        self._closed = False
        try:
            with self._lock:
                self._open_schema()
        except BaseException:
            # A newer-version refusal or a failed migration must not leave a half-open connection
            # holding the database file locked for whoever tries to open it next.
            self._conn.close()
            raise

    def _open_schema(self) -> None:
        """Check (and, if needed, upgrade) the schema version, then create or catch up the schema.

        The version check runs straight off ``sqlite_master`` before any DDL -- including the switch
        to WAL, which also rewrites the file -- so a database from a newer build is refused truly
        untouched: still its original journal mode, no ``-wal`` file, no tables gained. On an
        existing, non-newer database (or a brand-new one with no ``meta`` table yet), migrations, the
        (idempotent) ``_SCHEMA`` statements and the version write all run inside one transaction, so a
        migration statement that fails leaves both the schema and the recorded version exactly where
        they were.

        The version is read a *second* time as the first statement inside that transaction, and both
        the refusal and the migrations are decided from that read. Two processes opening the same store
        at once would otherwise both see the old version outside it: two of this build would both run
        ``_MIGRATIONS``' bare ``ALTER TABLE`` and the second would die with "duplicate column name",
        and a build older than the one that won the race would open a schema it doesn't support.
        ``BEGIN IMMEDIATE`` serialises them, so the one that waited sees the version the other just
        wrote. Only the *first* refusal leaves the file untouched -- by the second, WAL has already
        rewritten it -- but a refused open closes the connection either way and writes nothing.

        Raises:
            MarkerStoreUnavailable: The database's ``schema_version`` is newer than this build supports.
        """
        before = self._schema_version(self._conn)
        self._refuse_newer(before)
        if before < SCHEMA_VERSION:
            self._backup_before_migrating()
        self._conn.execute("PRAGMA journal_mode=WAL")
        with self._tx() as conn:
            current = self._schema_version(conn)
            self._refuse_newer(current)
            while current < SCHEMA_VERSION:
                for stmt in _MIGRATIONS.get(current, ()):
                    conn.execute(stmt)
                current += 1
            for stmt in _SCHEMA:
                conn.execute(stmt)
            self._add_missing_columns(conn)
            conn.execute(
                "INSERT INTO meta(key, value) VALUES ('schema_version', ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (str(current),),
            )

    @staticmethod
    def _add_missing_columns(conn: sqlite3.Connection) -> None:
        """Add the ``_ADDED_COLUMNS`` a database made before them doesn't have, and what depends on them."""
        added: set[tuple[str, str]] = set()
        for table, column, declaration in _ADDED_COLUMNS:
            if column not in {row["name"] for row in conn.execute(f"PRAGMA table_info({table})")}:
                conn.execute(f"ALTER TABLE {table} ADD COLUMN {column} {declaration}")
                added.add((table, column))
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_theintrodb_shares_tidb "
            "ON theintrodb_shares(tidb_tvdb, tidb_season, tidb_episode)"
        )
        if ("decisions", "told_by_others") in added:
            # Until the column, only the start of the reason said it, so the stored decisions get it from there.
            conn.execute(
                "UPDATE decisions SET told_by_others=1 WHERE type=? AND (reason LIKE ? OR reason LIKE ?)",
                (MarkerType.INTRO.value, f"{KNOWN_TITLES_REASON}%", f"{KNOWN_PICTURES_REASON}%"),
            )

    def _backup_before_migrating(self) -> None:
        """Copy markers.db to ``<db>.pre-v<N>.bak`` once, before the migration to schema N runs.

        An existing copy is kept (the first one is the database before any schema-N build touched it). A copy that
        fails is logged, and the migration goes on: without it only a downgrade loses its way back.
        """
        backup = self.db_path + backup_suffix(SCHEMA_VERSION)
        if os.path.exists(backup):
            return
        try:
            backup_database(self.db_path, backup)
            logger.info("Copied markers.db to {} before upgrading its schema", os.path.basename(backup))
        except (OSError, sqlite3.Error) as exc:
            logger.warning("Couldn't copy markers.db before upgrading its schema: {}", exc)

    def _refuse_newer(self, current: int) -> None:
        """Stop opening a database written by a build that knows more than this one.

        Args:
            current: The version just read.

        Raises:
            MarkerStoreUnavailable: ``current`` is newer than this build supports.
        """
        if current <= SCHEMA_VERSION:
            return
        copy = _upgrade_copy(self.db_path)
        way_back = (
            f"To go back to this version, stop the app and put {os.path.basename(copy)} back as markers.db. "
            "What Intro & Credits stored since that copy is lost."
            if copy
            else "Upgrade again, or stop the app and put back a markers.db backup made with this version."
        )
        raise MarkerStoreUnavailable(
            f"markers.db was created by a newer version (schema {current}, this build supports {SCHEMA_VERSION}). "
            f"{way_back}"
        )

    @staticmethod
    def _schema_version(conn: sqlite3.Connection) -> int:
        """The recorded ``schema_version``, or this build's when the database has nothing to migrate from.

        Args:
            conn: The connection to read on.

        Returns:
            The version. A database with no ``meta`` table (or no row in it) is brand new, so there is no
            version to refuse or migrate from and this build's own is the answer.
        """
        meta_exists = conn.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='meta'").fetchone()
        if not meta_exists:
            return SCHEMA_VERSION
        row = conn.execute("SELECT value FROM meta WHERE key='schema_version'").fetchone()
        return int(row["value"]) if row else SCHEMA_VERSION

    def _now(self) -> str:
        return self._clock().isoformat()

    def close(self) -> None:
        """Close the connection and every pooled reader."""
        with self._lock:
            self._conn.close()
        with self._readers_lock:
            self._closed = True
            for reader in self._readers:
                reader.close()
            self._readers.clear()

    @contextmanager
    def _reading(self, *, snapshot: bool = False) -> Iterator[sqlite3.Connection]:
        """A connection for a read-only block; reads never wait for the store lock or for a writer (WAL).

        A thread inside its own ``_tx`` gets the writing connection under the lock instead, so it sees its own
        uncommitted writes. Each statement reads the latest commit; a block must read every row it asks for (no cursor
        left part-read), or the connection's next borrower would keep reading that older commit.

        Args:
            snapshot: The block runs several statements that must agree: one read transaction spans them. A single
                statement needs none, and the BEGIN and ROLLBACK cost a fifth of a done file's check.

        Yields:
            A connection no other thread uses until the block ends.
        """
        if self._tx_owner == threading.get_ident():
            with self._lock:
                yield self._conn
            return
        with self._readers_lock:
            conn = self._readers.pop() if self._readers else None
        if conn is None:
            conn = sqlite3.connect(self.db_path, check_same_thread=False, isolation_level=None, timeout=30)
            conn.row_factory = sqlite3.Row
            conn.execute("PRAGMA query_only=ON")
        healthy = False
        try:
            if snapshot:
                conn.execute("BEGIN")
                try:
                    yield conn
                finally:
                    healthy = self._end_read(conn)
            else:
                yield conn
                healthy = True
        finally:
            with self._readers_lock:
                pooled = healthy and not self._closed
                if pooled:
                    self._readers.append(conn)
            if not pooled:
                conn.close()

    @staticmethod
    def _end_read(conn: sqlite3.Connection) -> bool:
        """End a reader's read transaction; False when the connection can't be used again."""
        # ROLLBACK, not COMMIT: the block wrote nothing, and a ROLLBACK also resets any cursor left open, which
        # would otherwise keep its old snapshot into the next thread's read.
        for ending in ("ROLLBACK", "COMMIT"):
            try:
                conn.execute(ending)
            except sqlite3.Error:
                continue
            return True
        return False

    @contextmanager
    def _tx(
        self, *, cached_reads_unchanged: bool = False, season_reads_unchanged: bool = False
    ) -> Iterator[sqlite3.Connection]:
        """One ``BEGIN IMMEDIATE`` transaction under the store lock; the lock is released on every path.

        A transaction that wrote moves this thread's write count, and ``data_generation`` when it wrote a table the
        checks read, before the lock is released.

        Args:
            cached_reads_unchanged: The caller promises its writes change nothing a cached read returns (a ``files``
                row's ``updated_at``, which no read hands out but the carry-over's), so neither is moved.
            season_reads_unchanged: The caller promises its writes change nothing a season's kept reads come from (a
                server's marker answer), so ``season_generation`` stays.

        Raises:
            RuntimeError: Called again on the same thread while its own transaction is still open --
                the store lock is reentrant, so a plain nested call would otherwise silently start
                (or roll back) the wrong transaction.
        """
        with self._lock:
            if self._tx_owner is not None:
                raise RuntimeError("nested MarkerStore transaction")
            if self._conn.in_transaction:
                # A COMMIT or ROLLBACK that failed (disk full, I/O error) can leave the transaction open;
                # without this every later BEGIN raises "cannot start a transaction within a transaction".
                self._rollback_quietly()
            self._conn.execute("BEGIN IMMEDIATE")
            self._tx_owner = threading.get_ident()
            seen = _WritesSeen(self._conn)
            try:
                try:
                    yield cast(sqlite3.Connection, seen)
                except BaseException:
                    self._rollback_quietly()
                    raise
                try:
                    self._conn.execute("COMMIT")
                except BaseException:
                    self._rollback_quietly()
                    raise
            finally:
                self._tx_owner = None
                if seen.tables and not cached_reads_unchanged:
                    self._local.writes = getattr(self._local, "writes", 0) + 1
                    if seen.tables & _READ_TABLES:
                        self.data_generation += 1
                        if not season_reads_unchanged:
                            self.season_generation += 1

    @contextmanager
    def read_memo(self) -> Iterator[None]:
        """Within the block, this thread's ``read_memoised`` reads are made once per fact (a file's run reads the same
        evidence, locks and frame rate several times). Not nested: an inner block shares the outer one's memo."""
        if getattr(self._local, "memo", None) is not None:
            yield
            return
        self._local.memo = {}
        self._local.memo_tag = None
        try:
            yield
        finally:
            self._local.memo = None

    def _current_memo(self) -> dict | None:
        """This thread's read memo, emptied first when anything it read from may have changed since."""
        memo = getattr(self._local, "memo", None)
        if memo is None:
            return None
        tag = (self.data_generation, getattr(self._local, "writes", 0))
        if self._local.memo_tag != tag:
            memo.clear()
            self._local.memo_tag = tag
        return memo

    def _rollback_quietly(self) -> None:
        if not self._conn.in_transaction:
            return
        try:
            self._conn.execute("ROLLBACK")
        except sqlite3.Error as exc:
            logger.warning("markers.db rollback failed: {}", exc)

    @staticmethod
    def _file(row: sqlite3.Row) -> FileRecord:
        return FileRecord(
            id=row["id"],
            canonical_path=row["canonical_path"],
            size=row["size"],
            mtime_ns=row["mtime_ns"],
            duration_ms=row["duration_ms"],
            season_key=row["season_key"],
            is_movie=bool(row["is_movie"]),
            missing_since=row["missing_since"],
            original_title=row["original_title"],
        )

    def upsert_file(
        self,
        identity: FileIdentity,
        *,
        duration_ms: int | None,
        season_key: str | None,
        is_movie: bool,
        original_title: str | None = None,
    ) -> FileRecord:
        """Insert or refresh a file; a size/mtime change invalidates derived data (locked markers survive).

        A changed identity clears evidence (and its versions), fingerprints, decisions, the server kind, season pairs
        and end-picture checks, detector runs and failures, the season intro-chapter limit, the frame rate, Check
        servers' re-read counts and every server's ``publish_basis``, so the next run offers the markers to every server
        again even when an in-place replacement (e.g. a Tdarr transcode) lands on identical times: the Jellyfin plugin
        serves nothing for a file whose size changed until it is sent again, and its publisher sends it when the
        stored size differs. ``publish_state`` keeps ``markers_json``/``status`` so that publish still knows what to
        replace. ``duration_ms=None`` on a changed identity stores NULL, since the old duration can no longer be
        trusted; on an unchanged identity it keeps the previous value. Either way the file is on disk again, so a
        ``missing_since`` mark is cleared. ``original_title`` is stored when given and never erased by None (a source
        that doesn't know it). What the replaced identity's decisions were is kept aside first
        (``replaced_decisions``, :meth:`replaced_in_place`), for the carry-over.

        A file already stored exactly like this is returned as it is, with only its ``updated_at`` (when it was last
        looked at) moved.

        Returns:
            The record.
        """
        # One statement decides and writes: a file stored exactly like this only has its updated_at moved. Anything
        # else (a changed identity, a missing mark to clear) matches no row and takes the full path below.
        now = self._now()
        with self._tx(cached_reads_unchanged=True) as conn:
            touched = conn.execute(
                "UPDATE files SET updated_at=? WHERE canonical_path=? AND size=? AND mtime_ns=? "
                "AND (? IS NULL OR duration_ms=?) AND season_key IS ? AND is_movie=? AND missing_since IS NULL "
                "AND (? IS NULL OR original_title IS ?)",
                (
                    now,
                    identity.canonical_path,
                    identity.size,
                    identity.mtime_ns,
                    duration_ms,
                    duration_ms,
                    season_key,
                    int(is_movie),
                    original_title,
                    original_title,
                ),
            ).rowcount
            held = (
                conn.execute("SELECT * FROM files WHERE canonical_path=?", (identity.canonical_path,)).fetchone()
                if touched
                else None
            )
        if held is not None:
            return self._file(held)
        with self._tx() as conn:
            row = conn.execute("SELECT * FROM files WHERE canonical_path=?", (identity.canonical_path,)).fetchone()
            if row is None:
                cur = conn.execute(
                    "INSERT INTO files (canonical_path, size, mtime_ns, duration_ms, season_key, is_movie, updated_at, "
                    "original_title) VALUES (?,?,?,?,?,?,?,?)",
                    (
                        identity.canonical_path,
                        identity.size,
                        identity.mtime_ns,
                        duration_ms,
                        season_key,
                        int(is_movie),
                        now,
                        original_title,
                    ),
                )
                file_id = cur.lastrowid
            else:
                file_id = row["id"]
                if (row["size"], row["mtime_ns"]) != (identity.size, identity.mtime_ns):
                    self._keep_replaced_decisions(conn, row)
                    for table in _PER_FILE_ANSWER_TABLES:
                        conn.execute(f"DELETE FROM {table} WHERE file_id=?", (file_id,))
                    self._clear_unsent_shares(conn, file_id)
                    for table in _PAIR_TABLES:
                        conn.execute(f"DELETE FROM {table} WHERE file_a=? OR file_b=?", (file_id, file_id))
                    conn.execute("DELETE FROM markers WHERE file_id=? AND locked=0", (file_id,))
                    conn.execute(
                        "UPDATE files SET size=?, mtime_ns=?, duration_ms=?, season_key=?, is_movie=?, updated_at=?, "
                        "missing_since=NULL, original_title=COALESCE(?, original_title) WHERE id=?",
                        (
                            identity.size,
                            identity.mtime_ns,
                            duration_ms,
                            season_key,
                            int(is_movie),
                            now,
                            original_title,
                            file_id,
                        ),
                    )
                else:
                    conn.execute(
                        "UPDATE files SET size=?, mtime_ns=?, duration_ms=COALESCE(?, duration_ms), season_key=?, "
                        "is_movie=?, updated_at=?, missing_since=NULL, original_title=COALESCE(?, original_title) "
                        "WHERE id=?",
                        (
                            identity.size,
                            identity.mtime_ns,
                            duration_ms,
                            season_key,
                            int(is_movie),
                            now,
                            original_title,
                            file_id,
                        ),
                    )
            new_row = conn.execute("SELECT * FROM files WHERE id=?", (file_id,)).fetchone()
        return self._file(new_row)

    @read_memoised
    def get_file(self, canonical_path: str) -> FileRecord | None:
        """Look a file up by canonical path."""
        with self._reading() as conn:
            row = conn.execute("SELECT * FROM files WHERE canonical_path=?", (canonical_path,)).fetchone()
        return self._file(row) if row else None

    @staticmethod
    def _judged(
        conn: sqlite3.Connection, file_id: int
    ) -> list[tuple[str, tuple[tuple[int, int], ...], tuple[str, ...]]]:
        """A file's decisions of ours per type: its decided markers' times and the sources that decided them, or no
        spans and no sources (no evidence)."""
        markers: dict[str, list[sqlite3.Row]] = {}
        for r in conn.execute("SELECT * FROM markers WHERE file_id=? ORDER BY start_ms", (file_id,)).fetchall():
            markers.setdefault(r["type"], []).append(r)
        judged: list[tuple[str, tuple[tuple[int, int], ...], tuple[str, ...]]] = []
        for r in conn.execute("SELECT type, status FROM decisions WHERE file_id=?", (file_id,)).fetchall():
            if r["status"] not in _JUDGED:
                continue
            rows = markers.get(r["type"], []) if r["status"] == DecisionStatus.DECIDED.value else []
            spans = tuple((m["start_ms"], m["end_ms"]) for m in rows)
            decided_by = tuple(dict.fromkeys(source for m in rows for source in json.loads(m["decided_by"])))
            judged.append((r["type"], spans, decided_by))
        return judged

    def _keep_replaced_decisions(self, conn: sqlite3.Connection, row: sqlite3.Row) -> None:
        """Keep aside what a file's decisions were before its identity changes (``replaced_decisions``), with the
        versions of the answers that decided them (``replaced_versions``). An identity of unknown length has nothing to
        compare a new one with; one never decided leaves the earlier snapshot, the last decision made at this path; and
        "no marker" leaves a marker kept aside from a file of another length (a run over a half-copied file reads a
        wrong length and finds nothing). Runs before the identity's answers and their versions are cleared."""
        if not row["duration_ms"]:
            return
        stored = self._answer_versions(conn, row["id"])
        for mtype, spans, decided_by in self._judged(conn, row["id"]):
            if not spans:
                held = conn.execute(
                    "SELECT duration_ms FROM replaced_decisions WHERE file_id=? AND type=? AND spans != '[]'",
                    (row["id"], mtype),
                ).fetchone()
                if held is not None and abs(held["duration_ms"] - row["duration_ms"]) > REPLACED_LENGTH_TOLERANCE_MS:
                    continue
            conn.execute(
                "INSERT OR REPLACE INTO replaced_decisions (file_id, type, spans, decided_by, duration_ms, seen_at) "
                "VALUES (?,?,?,?,?,?)",
                (
                    row["id"],
                    mtype,
                    json.dumps([list(span) for span in spans]),
                    json.dumps(list(decided_by)),
                    row["duration_ms"],
                    row["updated_at"],
                ),
            )
            versions = {source: stored[source] for source in decided_by if source in stored}
            conn.execute(
                "INSERT OR REPLACE INTO replaced_versions (file_id, type, seen_at, versions) VALUES (?,?,?,?)",
                (row["id"], mtype, row["updated_at"], json.dumps(versions, sort_keys=True)),
            )

    @staticmethod
    def _answer_versions(conn: sqlite3.Connection, file_id: int) -> dict[str, int]:
        """A file's stored answer version per source (the file's own answers: those under no server's origin)."""
        return {
            r["source"]: r["version"]
            for r in conn.execute(
                "SELECT source, version FROM evidence_versions WHERE file_id=? AND origin=''", (file_id,)
            )
        }

    def moved_here(self, rec: FileRecord) -> bool:
        """Whether a file's identity (size and mtime) is another path's row too: it was moved here from there (a move
        keeps both rows when its row couldn't go with it, ``missing.adopt_moved``), so it didn't replace this path's
        earlier file."""
        with self._reading() as conn:
            return (
                conn.execute(
                    "SELECT 1 FROM files WHERE size=? AND mtime_ns=? AND id != ? LIMIT 1",
                    (rec.size, rec.mtime_ns, rec.id),
                ).fetchone()
                is not None
            )

    def same_identity(self, size: int, mtime_ns: int, *, other_than: str) -> list[FileRecord]:
        """The rows of other paths with this size and mtime: where a file first seen at ``other_than`` may have been
        moved from.

        Args:
            size: The file's size.
            mtime_ns: Its modified time.
            other_than: Its path, left out.

        Returns:
            Their records, the one looked at last first.
        """
        with self._reading() as conn:
            rows = conn.execute(
                "SELECT * FROM files WHERE size=? AND mtime_ns=? AND canonical_path != ? "
                "ORDER BY updated_at DESC, id DESC",
                (size, mtime_ns, other_than),
            ).fetchall()
        return [self._file(r) for r in rows]

    def move_file(self, file_id: int, old_path: str, new_path: str) -> FileRecord | None:
        """Give a moved file's row its new path, keeping everything stored for it (and its failures kept by path). It is
        on disk there, so a missing mark comes off, and an episode's season is its new folder.

        Args:
            file_id: The row.
            old_path: The path it is stored under.
            new_path: Where the file is now.

        Returns:
            The moved record; None when the row isn't at ``old_path`` any more or ``new_path`` already has a row.
        """
        with self._tx() as conn:
            if conn.execute("SELECT 1 FROM files WHERE canonical_path=?", (new_path,)).fetchone():
                return None
            if not conn.execute(
                "UPDATE files SET canonical_path=?, missing_since=NULL, "
                "season_key=CASE WHEN season_key IS NULL THEN NULL ELSE ? END WHERE id=? AND canonical_path=?",
                (new_path, os.path.dirname(new_path), file_id, old_path),
            ).rowcount:
                return None
            for table in _IDENTITY_FAILURE_TABLES:
                conn.execute(
                    f"UPDATE OR IGNORE {table} SET canonical_path=? WHERE canonical_path=?", (new_path, old_path)
                )
            row = conn.execute("SELECT * FROM files WHERE id=?", (file_id,)).fetchone()
        return self._file(row)

    def replaced_in_place(self, file_id: int) -> list[PreviousDecision]:
        """What a file's earlier identities at its path last decided, per type (the carry-over).

        Args:
            file_id: The file.

        Returns:
            One per type an earlier identity decided, needed review for or found nothing for.
        """
        with self._reading() as conn:
            rows = conn.execute(
                "SELECT r.type, r.spans, r.decided_by, r.duration_ms, r.seen_at, v.versions "
                "FROM replaced_decisions r LEFT JOIN replaced_versions v "
                "ON v.file_id = r.file_id AND v.type = r.type AND v.seen_at = r.seen_at "
                "WHERE r.file_id=? ORDER BY r.type",
                (file_id,),
            ).fetchall()
        return [
            PreviousDecision(
                MarkerType(r["type"]),
                tuple((start, end) for start, end in json.loads(r["spans"])),
                r["duration_ms"],
                r["seen_at"],
                tuple(json.loads(r["decided_by"])),
                None if r["versions"] is None else MappingProxyType(json.loads(r["versions"])),
            )
            for r in rows
        ]

    def files_published_to(self, items: Iterable[tuple[str, str]], *, other_than: int) -> list[FileRecord]:
        """The files whose last publish to a server went to one of these items, sorted by id (the carry-over looks for
        the file a new one replaced among them).

        Args:
            items: ``(server_id, item_id)`` pairs.
            other_than: A file to leave out (the new one).

        Returns:
            Their records.
        """
        found: dict[int, FileRecord] = {}
        with self._reading(snapshot=True) as conn:
            for server_id, item_id in items:
                for r in conn.execute(
                    "SELECT f.* FROM publish_state p JOIN files f ON f.id = p.file_id "
                    "WHERE p.server_id=? AND p.item_id=? AND f.id != ?",
                    (server_id, item_id, other_than),
                ):
                    found[r["id"]] = self._file(r)
        return [found[file_id] for file_id in sorted(found)]

    def previous_decisions_of(self, file_id: int) -> list[PreviousDecision]:
        """A file's own decisions as :class:`PreviousDecision` (it was replaced by another file).

        Args:
            file_id: The replaced file.

        Returns:
            One per type it decided, needed review for or found nothing for; none when its length is unknown.
        """
        with self._reading(snapshot=True) as conn:
            row = conn.execute("SELECT duration_ms, updated_at FROM files WHERE id=?", (file_id,)).fetchone()
            if row is None or not row["duration_ms"]:
                return []
            judged = self._judged(conn, file_id)
            stored = self._answer_versions(conn, file_id)
        return [
            PreviousDecision(
                MarkerType(mtype),
                spans,
                row["duration_ms"],
                row["updated_at"],
                decided_by,
                MappingProxyType({source: stored[source] for source in decided_by if source in stored}),
            )
            for mtype, spans, decided_by in sorted(judged, key=lambda j: j[0])
        ]

    def files_in_season(self, season_key: str) -> list[FileRecord]:
        """All known files of a season folder that aren't missing from disk, sorted by path."""
        with self._reading() as conn:
            rows = conn.execute(
                "SELECT * FROM files WHERE season_key=? AND missing_since IS NULL ORDER BY canonical_path",
                (season_key,),
            ).fetchall()
        return [self._file(r) for r in rows]

    @read_memoised
    def season_intro_answers(self, season_key: str) -> list[tuple[str, int, list[Candidate]]]:
        """The intro answers of a season's files, read at once.

        Args:
            season_key: The season's key (``files.season_key``).

        Returns:
            Path, duration and intro candidates of each file with a known duration and an answer, sorted by path;
            files missing from disk are left out.
        """
        with self._reading() as conn:
            rows = conn.execute(
                "SELECT f.canonical_path, f.duration_ms, e.* FROM files f "
                "JOIN evidence e ON e.file_id = f.id WHERE f.season_key=? AND f.missing_since IS NULL "
                "AND f.duration_ms > 0 AND e.type=? AND e.start_ms IS NOT NULL ORDER BY f.canonical_path, e.id",
                (season_key, MarkerType.INTRO.value),
            ).fetchall()
        files: dict[str, tuple[str, int, list[Candidate]]] = {}
        for r in rows:
            path = r["canonical_path"]
            files.setdefault(path, (path, r["duration_ms"], []))[2].append(_candidate(r))
        return list(files.values())

    def season_intros(self, season_key: str) -> list[tuple[str, Marker, bool]]:
        """The intros decided for a season's files, read at once.

        Args:
            season_key: The season's key (``files.season_key``).

        Returns:
            Path, intro and whether other episodes told it (``TypeDecision.told_by_others``) of each file that has one,
            sorted by path; files missing from disk are left out.
        """
        with self._reading() as conn:
            rows = conn.execute(
                "SELECT f.canonical_path, m.start_ms, m.end_ms, m.decided_by, m.locked, d.told_by_others FROM files f "
                "JOIN markers m ON m.file_id = f.id AND m.type=? "
                "LEFT JOIN decisions d ON d.file_id = f.id AND d.type = m.type "
                "WHERE f.season_key=? AND f.missing_since IS NULL ORDER BY f.canonical_path, m.start_ms",
                (MarkerType.INTRO.value, season_key),
            ).fetchall()
        return [
            (
                r["canonical_path"],
                Marker(
                    MarkerType.INTRO,
                    r["start_ms"],
                    r["end_ms"],
                    tuple(json.loads(r["decided_by"])),
                    bool(r["locked"]),
                ),
                bool(r["told_by_others"]),
            )
            for r in rows
        ]

    def files_waiting_for_other_versions(self, detector: str | None = None, version: int = 0) -> list[str]:
        """Canonical paths of the files whose last publish to a server waits for its item's other versions to agree
        (``outcomes.VERSIONS_WAITING``), sorted; files missing from disk are left out.

        Args:
            detector: The name a re-run of them is recorded under (``record_version_reruns``); None lists them all.
            version: With ``detector``, files already taken for it at this version are left out.

        Returns:
            The paths.
        """
        with self._reading() as conn:
            rows = conn.execute(
                "SELECT DISTINCT f.canonical_path FROM publish_state p JOIN files f ON f.id = p.file_id "
                "LEFT JOIN version_reruns r ON r.file_id = f.id AND r.detector = ? "
                "WHERE p.status='waiting' AND substr(p.message, 1, ?) = ? AND f.missing_since IS NULL "
                "AND (r.version IS NULL OR r.version < ?) ORDER BY f.canonical_path",
                (detector, len(VERSIONS_WAITING), VERSIONS_WAITING, version),
            ).fetchall()
        return [r["canonical_path"] for r in rows]

    def files_with_season_audio_intro(self) -> list[str]:
        """Canonical paths of the files whose intro marker was decided with a season audio answer (or the
        previous-season hint) and isn't locked, sorted; files missing from disk are left out."""
        with self._reading() as conn:
            rows = conn.execute(
                "SELECT f.canonical_path FROM markers m JOIN files f ON f.id = m.file_id "
                "WHERE m.type=? AND m.locked=0 AND f.missing_since IS NULL AND EXISTS "
                "(SELECT 1 FROM json_each(m.decided_by) WHERE json_each.value IN (?, ?)) ORDER BY f.canonical_path",
                (MarkerType.INTRO.value, Source.SEASON_AUDIO.value, Source.SEASON_AUDIO_PREVIOUS.value),
            ).fetchall()
        return [r["canonical_path"] for r in rows]

    def files_decided_by_online_and_server_markers(self) -> list[str]:
        """Canonical paths of the files with an unlocked intro or credits decided by an IntroDB or TheIntroDB answer
        together with a server's own marker, and by no source that reads the file (chapters, season audio, credit
        text), sorted; files missing from disk are left out. Settings v18 decides them again: on a 25 fps file the
        pair can be online times from the film-rate release and a marker made for an earlier file of the item. On that
        run the server's answer is read again and flagged when Plex says so, or, from a Plex server that shows our
        markers now (so can't be read again), stops counting."""
        with self._reading() as conn:
            rows = conn.execute(
                "SELECT DISTINCT f.canonical_path FROM markers m JOIN files f ON f.id = m.file_id "
                "WHERE m.type IN (?, ?) AND m.locked=0 AND f.missing_since IS NULL "
                "AND EXISTS (SELECT 1 FROM json_each(m.decided_by) WHERE json_each.value = ?) "
                "AND EXISTS (SELECT 1 FROM json_each(m.decided_by) WHERE json_each.value IN (?, ?)) "
                "AND NOT EXISTS (SELECT 1 FROM json_each(m.decided_by) WHERE json_each.value IN (?, ?, ?)) "
                "ORDER BY f.canonical_path",
                (
                    MarkerType.INTRO.value,
                    MarkerType.CREDITS.value,
                    Source.SERVER_MARKERS.value,
                    Source.INTRODB.value,
                    Source.THEINTRODB.value,
                    Source.CHAPTERS.value,
                    Source.SEASON_AUDIO.value,
                    Source.CREDITS_TEXT.value,
                ),
            ).fetchall()
        return [r["canonical_path"] for r in rows]

    def record_version_reruns(self, entries: Iterable[tuple[str, str, int]]) -> None:
        """Record that files were taken to be read again: ``(canonical_path, detector, version)`` each. A path
        markers.db doesn't know is skipped."""
        now = self._now()
        with self._tx() as conn:
            conn.executemany(
                "INSERT OR REPLACE INTO version_reruns (file_id, detector, version, taken_at) "
                "SELECT id, ?, ?, ? FROM files WHERE canonical_path=?",
                [(detector, int(version), now, path) for path, detector, version in entries],
            )

    def version_rerun(self, file_id: int, detector: str) -> int | None:
        """The version of ``detector`` the file was last taken to be read again for, or None."""
        with self._reading() as conn:
            row = conn.execute(
                "SELECT version FROM version_reruns WHERE file_id=? AND detector=?", (file_id, detector)
            ).fetchone()
        return int(row["version"]) if row else None

    def record_member(
        self,
        identity: FileIdentity,
        *,
        duration_ms: int,
        season_key: str,
        chapters: list[Candidate],
        chapter_version: int,
        frame_rate: float | None,
    ) -> FileRecord | None:
        """Record a file another file's season step probed, with its chapters and frame rate, in one transaction.

        A file the store never saw is added. A known file is refreshed only while its row still has the identity that
        was probed: the season step never changes another file's identity (size and mtime), which only that file's own
        run (holding its path lock) may do. It may give a moved sibling its old row first (``missing.adopt_moved``),
        which keeps the identity.

        Args:
            identity: The identity the file had when it was probed.
            duration_ms: Its duration.
            season_key: The season folder, kept when the row already has one.
            chapters: Its chapter candidates.
            chapter_version: The chapter rules version that made them.
            frame_rate: Its video frame rate (None: the probe found none).

        Returns:
            The record, or None when the row has another identity now.
        """
        now = self._now()
        with self._tx() as conn:
            row = conn.execute("SELECT * FROM files WHERE canonical_path=?", (identity.canonical_path,)).fetchone()
            new_file = row is None
            if row is None:
                file_id = cast(
                    int,
                    conn.execute(
                        "INSERT INTO files (canonical_path, size, mtime_ns, duration_ms, season_key, is_movie, updated_at) "
                        "VALUES (?,?,?,?,?,0,?)",
                        (identity.canonical_path, identity.size, identity.mtime_ns, duration_ms, season_key, now),
                    ).lastrowid,
                )
            elif (row["size"], row["mtime_ns"]) != (identity.size, identity.mtime_ns):
                return None
            else:
                file_id = row["id"]
                if row["duration_ms"] != duration_ms:
                    self._delete_credits_text_answers(conn, file_id)  # read against the old length
                # Just probed on disk with its stored identity: a missing mark comes off.
                conn.execute(
                    "UPDATE files SET duration_ms=?, season_key=COALESCE(season_key, ?), updated_at=?, "
                    "missing_since=NULL WHERE id=?",
                    (duration_ms, season_key, now, file_id),
                )
            self._write_evidence(conn, file_id, Source.CHAPTERS, chapters, "", "", chapter_version, (), now)
            if new_file:  # a stored row without a stamp is left to the pipeline's repair
                conn.execute(
                    "INSERT OR REPLACE INTO evidence_versions (file_id, source, origin, version) VALUES (?,?,?,?)",
                    (file_id, Source.CHAPTERS.value, DURATION_REMEASURED, DURATION_REMEASURE_VERSION),
                )
            self._write_frame_rate(conn, file_id, (identity.size, identity.mtime_ns), frame_rate)
            new_row = conn.execute("SELECT * FROM files WHERE id=?", (file_id,)).fetchone()
        return self._file(new_row)

    def replace_evidence(
        self,
        file_id: int,
        source: Source,
        candidates: list[Candidate],
        *,
        origin: str = "",
        detail: str = "",
        version: int | None = None,
        also_replaces: Iterable[Source] = (),
    ) -> None:
        """Replace one source's evidence under one lookup key. An empty list records "looked it up, nothing there".

        ``origin`` is the replace/lookup key (e.g. a server id) -- it alone scopes what this call deletes and
        re-inserts. Each candidate's own ``c.origin`` (e.g. a chapter title) is stored separately as ``label``
        and never affects scoping, so replacing chapters under the shared default key ("") always clears every
        previous chapter candidate, however many different titles they carried. Rows are stored under ``source``,
        whatever each candidate's own source says.

        Args:
            file_id: The file.
            source: The source the rows are stored under.
            candidates: The answer's candidates.
            origin: The lookup key.
            detail: Shown with every row (the Inspector); never a secret.
            version: The chapter rules / parser / reader version that made the answer (None: unknown).
            also_replaces: Other sources whose rows and version under the same ``origin`` this answer replaces.
        """
        now = self._now()
        with self._tx(season_reads_unchanged={source, *also_replaces} <= SERVER_SOURCES) as conn:
            if source in SERVER_SOURCES and origin:
                self._count_server_reread(conn, file_id, origin, has_markers=bool(candidates))
            self._write_evidence(conn, file_id, source, candidates, origin, detail, version, also_replaces, now)

    def replace_detector_answer(
        self,
        file_id: int,
        answers: Mapping[Source, list[Candidate]],
        *,
        version: int,
        run: tuple[Source, str] | None = None,
    ) -> None:
        """Store a local detector's answer under each of its sources, and what it was based on, in one transaction.

        A failure (or the process ending) part way leaves the old answer and the old basis, so the answer stays due. A
        credit text answer (found or not) means its decode finished, so the file's decode timeout and its recorded
        failure are forgotten: an answer asked again the same day (a detector version bump) isn't held back by a
        timeout the answer replaced, nor a later one by a "cut short" a forced re-detect read past.

        Args:
            file_id: The file.
            answers: Candidates per source the detector stores under (an empty list: "looked, nothing there").
            version: The detector's version.
            run: ``(source, signature)`` for ``detector_runs``, or None when the detector keeps no basis.
        """
        now = self._now()
        with self._tx() as conn:
            for source in sorted(answers, key=lambda s: s.value):
                self._write_evidence(conn, file_id, source, answers[source], "", "", version, (), now)
            if run is not None:
                conn.execute(
                    "INSERT OR REPLACE INTO detector_runs (file_id, source, signature, run_at) VALUES (?,?,?,?)",
                    (file_id, run[0].value, run[1], now),
                )
            if Source.CREDITS_TEXT in answers:
                conn.execute(
                    "DELETE FROM credits_text_timeouts "
                    "WHERE canonical_path = (SELECT canonical_path FROM files WHERE id=?)",
                    (file_id,),
                )
                # So is a failure recorded for it (a decode error, or the file found cut short): read now, it neither
                # holds the file back nor stops rule 3 waiting for this answer.
                conn.execute(
                    "DELETE FROM detector_failures WHERE file_id=? AND source=?", (file_id, Source.CREDITS_TEXT.value)
                )

    @staticmethod
    def _count_server_reread(conn: sqlite3.Connection, file_id: int, server_id: str, *, has_markers: bool) -> None:
        """Before a server's new answer for a file is stored: an answer with markers forgets the re-reads; an empty one
        that replaces an empty one counts one more (``server_rechecks_due`` backs off by that count)."""
        if has_markers:
            conn.execute("DELETE FROM server_marker_rereads WHERE file_id=? AND server_id=?", (file_id, server_id))
            return
        marks = ",".join("?" * len(SERVER_SOURCES))
        stored, typed = conn.execute(
            f"SELECT COUNT(*), COUNT(type) FROM evidence WHERE file_id=? AND origin=? AND source IN ({marks})",  # noqa: S608
            (file_id, server_id, *_SERVER_SOURCE_VALUES),
        ).fetchone()
        if stored and not typed:
            conn.execute(
                "INSERT INTO server_marker_rereads (file_id, server_id, rereads) VALUES (?,?,1) "
                "ON CONFLICT(file_id, server_id) DO UPDATE SET rereads = rereads + 1",
                (file_id, server_id),
            )

    @staticmethod
    def _write_evidence(
        conn: sqlite3.Connection,
        file_id: int,
        source: Source,
        candidates: list[Candidate],
        origin: str,
        detail: str,
        version: int | None,
        also_replaces: Iterable[Source],
        now: str,
    ) -> None:
        """:meth:`replace_evidence` inside an open transaction."""
        for replaced in dict.fromkeys((source, *also_replaces)):
            for table in ("evidence", "evidence_versions"):
                conn.execute(
                    f"DELETE FROM {table} WHERE file_id=? AND source=? AND origin=?",
                    (file_id, replaced.value, origin),
                )
        if version is not None:
            conn.execute(
                "INSERT INTO evidence_versions (file_id, source, origin, version) VALUES (?,?,?,?)",
                (file_id, source.value, origin, version),
            )
        if not candidates:
            conn.execute(
                "INSERT INTO evidence (file_id, source, origin, detail, fetched_at) VALUES (?,?,?,?,?)",
                (file_id, source.value, origin, detail, now),
            )
        for c in candidates:
            conn.execute(
                "INSERT INTO evidence (file_id, source, origin, label, type, start_ms, end_ms, confidence, "
                "detail, fetched_at) VALUES (?,?,?,?,?,?,?,?,?,?)",
                (
                    file_id,
                    source.value,
                    origin,
                    c.origin,
                    c.type.value,
                    c.start_ms,
                    c.end_ms,
                    c.confidence,
                    _row_detail(c, detail),
                    now,
                ),
            )

    def duration_remeasure_stamp(self, file_id: int) -> int | None:
        """The rule (``DURATION_REMEASURE_VERSION``) the file's stored length was last measured again under; None when
        it never was (a changed file starts unmarked)."""
        return self.evidence_version(file_id, Source.CHAPTERS, DURATION_REMEASURED)

    def duration_remeasured(self, file_id: int) -> bool:
        """Whether a stored length was measured again, under the current rule, for the file as it is."""
        stamp = self.duration_remeasure_stamp(file_id)
        return stamp is not None and stamp >= DURATION_REMEASURE_VERSION

    def forget_length_answers(self, file_id: int) -> None:
        """Drop the credit text answer and what it was based on, for a file whose stored length just changed: it was
        read against the old length (a cut-short file's end, a credits start), so it is read again, and the next
        decision is made without it."""
        with self._tx() as conn:
            self._delete_credits_text_answers(conn, file_id)

    @staticmethod
    def _delete_credits_text_answers(conn: sqlite3.Connection, file_id: int) -> None:
        for table in ("evidence", "evidence_versions", "detector_runs", "detector_failures"):
            conn.execute(f"DELETE FROM {table} WHERE file_id=? AND source=?", (file_id, Source.CREDITS_TEXT.value))  # noqa: S608

    def mark_duration_remeasured(self, file_id: int) -> None:
        """Record that the file's stored length was measured again, whatever the answer was. Kept as a version row
        under its own key, so it goes with the file's other versions when the file changes and shows as no evidence."""
        with self._tx(season_reads_unchanged=True) as conn:
            conn.execute(
                "INSERT OR REPLACE INTO evidence_versions (file_id, source, origin, version) VALUES (?,?,?,?)",
                (file_id, Source.CHAPTERS.value, DURATION_REMEASURED, DURATION_REMEASURE_VERSION),
            )

    @read_memoised
    def evidence_version(self, file_id: int, source: Source, origin: str = "") -> int | None:
        """The version one lookup's stored evidence was made with (None = never stored, or stored without one)."""
        with self._reading() as conn:
            row = conn.execute(
                "SELECT version FROM evidence_versions WHERE file_id=? AND source=? AND origin=?",
                (file_id, source.value, origin),
            ).fetchone()
        return int(row["version"]) if row else None

    def restamp_evidence_version(self, file_id: int, source: Source, origin: str, version: int) -> None:
        """Record one lookup's stored answer, left as it is, as made with ``version``.

        Args:
            file_id: The file.
            source: The source the answer is stored under.
            origin: The lookup key.
            version: The version it now counts as.
        """
        with self._tx(season_reads_unchanged=source in SERVER_SOURCES) as conn:
            conn.execute(
                "UPDATE evidence_versions SET version=? WHERE file_id=? AND source=? AND origin=?",
                (version, file_id, source.value, origin),
            )

    @read_memoised
    def evidence_fetched_at(self, file_id: int, source: Source, origin: str = "") -> datetime | None:
        """When a source was last looked up for this file (None = never)."""
        with self._reading() as conn:
            row = conn.execute(
                "SELECT MAX(fetched_at) AS t FROM evidence WHERE file_id=? AND source=? AND origin=?",
                (file_id, source.value, origin),
            ).fetchone()
        return datetime.fromisoformat(row["t"]) if row and row["t"] else None

    def _evidence_query(self, file_id: int) -> list[sqlite3.Row]:
        with self._reading() as conn:
            return conn.execute("SELECT * FROM evidence WHERE file_id=? ORDER BY id", (file_id,)).fetchall()

    @read_memoised
    def evidence_rows(self, file_id: int) -> list[EvidenceRow]:
        """Every evidence row for a file, including empty lookups."""
        return [
            EvidenceRow(
                source=Source(r["source"]),
                origin=r["origin"],
                type=MarkerType(r["type"]) if r["type"] else None,
                start_ms=r["start_ms"],
                end_ms=r["end_ms"],
                confidence=r["confidence"],
                detail=r["detail"],
                fetched_at=r["fetched_at"],
                label=r["label"] or "",
            )
            for r in self._evidence_query(file_id)
        ]

    @read_memoised
    def get_evidence(self, file_id: int) -> list[Candidate]:
        """Candidates for the decision rules (empty lookups excluded)."""
        return [
            _candidate(r) for r in self._evidence_query(file_id) if r["type"] is not None and r["start_ms"] is not None
        ]

    def save_decisions(
        self, file_id: int, decisions: dict[MarkerType, TypeDecision], *, settings_fingerprint: str
    ) -> None:
        """Store decisions; DECIDED writes the type's spans, anything else removes its unlocked spans.

        Raises:
            ValueError: A decided type's spans fail :func:`spans_problem`; nothing of the file is saved.
        """
        for mtype, d in decisions.items():
            if d.status is DecisionStatus.DECIDED and (problem := spans_problem(mtype, d.markers)):
                raise ValueError(f"Couldn't store the {mtype.value} decision: {problem}")
        now = self._now()
        with self._tx() as conn:
            for mtype, d in decisions.items():
                locked = conn.execute(
                    "SELECT 1 FROM markers WHERE file_id=? AND type=? AND locked=1", (file_id, mtype.value)
                ).fetchone()
                proposed = d.proposed
                conn.execute(
                    "INSERT OR REPLACE INTO decisions (file_id, type, status, reason, proposed_start_ms, proposed_end_ms, "
                    "settings_fingerprint, decided_at, decided_by, told_by_others) VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (
                        file_id,
                        mtype.value,
                        d.status.value,
                        d.reason,
                        proposed.start_ms if proposed else None,
                        proposed.end_ms if proposed else None,
                        settings_fingerprint,
                        now,
                        json.dumps(list(proposed.decided_by) if proposed else []),
                        int(d.told_by_others),
                    ),
                )
                if locked:
                    continue
                conn.execute("DELETE FROM markers WHERE file_id=? AND type=? AND locked=0", (file_id, mtype.value))
                if d.status is DecisionStatus.DECIDED:
                    conn.executemany(
                        "INSERT INTO markers (file_id, type, start_ms, end_ms, decided_by, locked, updated_at) "
                        "VALUES (?,?,?,?,?,0,?)",
                        [
                            (file_id, mtype.value, m.start_ms, m.end_ms, json.dumps(list(m.decided_by)), now)
                            for m in d.markers
                        ],
                    )

    def _markers(self, file_id: int, locked_only: bool) -> dict[MarkerType, tuple[Marker, ...]]:
        sql = "SELECT * FROM markers WHERE file_id=?" + (" AND locked=1" if locked_only else "") + " ORDER BY start_ms"
        with self._reading() as conn:
            rows = conn.execute(sql, (file_id,)).fetchall()
        out: dict[MarkerType, list[Marker]] = {}
        for r in rows:
            mtype = MarkerType(r["type"])
            marker = Marker(mtype, r["start_ms"], r["end_ms"], tuple(json.loads(r["decided_by"])), bool(r["locked"]))
            out.setdefault(mtype, []).append(marker)
        return {mtype: tuple(spans) for mtype, spans in out.items()}

    def get_markers(self, file_id: int) -> dict[MarkerType, tuple[Marker, ...]]:
        """Desired markers (decided + locked) for a file, each type's spans in start order."""
        return self._markers(file_id, locked_only=False)

    @read_memoised
    def get_locked(self, file_id: int) -> dict[MarkerType, tuple[Marker, ...]]:
        """User-locked markers for a file, each type's spans in start order."""
        return self._markers(file_id, locked_only=True)

    def lock_marker(self, file_id: int, markers: tuple[Marker, ...]) -> None:
        """Lock a type's whole answer; detection never replaces it.

        The low-level primitive: it writes the ``markers`` rows only (every span must be of one type). The Inspector editor calls
        :meth:`save_user_markers`, which also records the decision so the file doesn't keep its old answer
        until the next run.

        Raises:
            ValueError: ``markers`` is empty or fails :func:`spans_problem`.
        """
        if not markers:
            raise ValueError("Couldn't lock the markers: no spans given")
        if problem := spans_problem(markers[0].type, markers):
            raise ValueError(f"Couldn't lock the markers: {problem}")
        now = self._now()
        with self._tx() as conn:
            self._write_lock(conn, file_id, markers, now)

    @staticmethod
    def _write_lock(conn: sqlite3.Connection, file_id: int, markers: Sequence[Marker], now: str) -> None:
        """Replace every row of the spans' type with them, locked."""
        conn.execute("DELETE FROM markers WHERE file_id=? AND type=?", (file_id, markers[0].type.value))
        conn.executemany(
            "INSERT INTO markers (file_id, type, start_ms, end_ms, decided_by, locked, updated_at, locked_at) "
            "VALUES (?,?,?,?,?,1,?,?)",
            [(file_id, m.type.value, m.start_ms, m.end_ms, json.dumps(list(m.decided_by)), now, now) for m in markers],
        )

    def save_user_markers(
        self, file_id: int, markers: Iterable[Marker], *, settings_fingerprint: str
    ) -> dict[MarkerType, tuple[Marker, ...]]:
        """Lock the user's own markers and record each type as decided by them, in one transaction.

        The whole save lands or none of it does, and it lands before any server is contacted so a
        publish that fails can never lose the edit. The decision row is rewritten to
        :data:`LOCKED_BY_USER` so the Inspector and the Season view show the lock straight away, with the
        same words the next detection run writes for a locked type. The proposal the lock replaces is dropped for the
        same reason: a run's own decision for a locked type carries none, so keeping it would make the row flip back
        on the next run.

        Args:
            file_id: The file's row id.
            markers: The markers to lock: every span of each type the user saved, which replaces all of that type's
                stored spans.
            settings_fingerprint: ``GlobalMarkersSettings.detection_fingerprint()`` right now, so the next run doesn't
                rewrite these rows only because their fingerprint was stale.

        Returns:
            The locked spans by type, as stored, each type's in start order.

        Raises:
            ValueError: A type's spans fail :func:`spans_problem` (the message says how); nothing is saved.
        """
        grouped: dict[MarkerType, list[Marker]] = {}
        for m in markers:
            grouped.setdefault(m.type, []).append(replace(m, locked=True))
        saved = {mtype: ordered_spans(spans) for mtype, spans in grouped.items()}
        for mtype, spans in saved.items():
            if problem := spans_problem(mtype, spans):
                raise ValueError(problem)
        now = self._now()
        with self._tx() as conn:
            for mtype, spans in saved.items():
                self._write_lock(conn, file_id, spans, now)
                conn.execute(
                    "INSERT OR REPLACE INTO decisions (file_id, type, status, reason, proposed_start_ms, "
                    "proposed_end_ms, settings_fingerprint, decided_at, decided_by) VALUES (?,?,?,?,NULL,NULL,?,?,'[]')",
                    (file_id, mtype.value, DecisionStatus.DECIDED.value, LOCKED_BY_USER, settings_fingerprint, now),
                )
        return saved

    def unlock_markers(self, file_id: int, types: Iterable[MarkerType]) -> frozenset[MarkerType]:
        """Drop the user's lock on these types and leave each undecided until the next run decides it.

        The stored decision can't be restored here — a locked type's row says "locked by user", not what detection had
        found — so the type is left with no answer and a stale fingerprint, which makes the next run re-decide and
        re-publish it. What the servers still show is left alone on purpose: the next run replaces it.

        Args:
            file_id: The file's row id.
            types: The marker types to unlock.

        Returns:
            The types that were actually locked (the rest were already unlocked or absent).
        """
        now = self._now()
        unlocked: set[MarkerType] = set()
        with self._tx() as conn:
            for mtype in types:
                cur = conn.execute(
                    "DELETE FROM markers WHERE file_id=? AND type=? AND locked=1", (file_id, mtype.value)
                )
                if not cur.rowcount:
                    continue
                unlocked.add(mtype)
                # An empty fingerprint never equals a real one, so `_decisions_changed` always re-saves this type.
                conn.execute(
                    "INSERT OR REPLACE INTO decisions (file_id, type, status, reason, proposed_start_ms, "
                    "proposed_end_ms, settings_fingerprint, decided_at, decided_by) VALUES (?,?,?,?,NULL,NULL,'',?,'[]')",
                    (file_id, mtype.value, DecisionStatus.NO_EVIDENCE.value, UNLOCKED_PENDING, now),
                )
        return frozenset(unlocked)

    def locked_at(self, file_id: int) -> dict[MarkerType, str]:
        """When the user locked each locked marker of a file, by type (rows locked before this column are left out)."""
        with self._reading() as conn:
            rows = conn.execute(
                "SELECT type, locked_at FROM markers WHERE file_id=? AND locked=1 AND locked_at IS NOT NULL",
                (file_id,),
            ).fetchall()
        return {MarkerType(r["type"]): r["locked_at"] for r in rows}

    def get_decisions(self, file_id: int) -> dict[MarkerType, DecisionRow]:
        """Stored decisions by type."""
        with self._reading() as conn:
            rows = conn.execute("SELECT * FROM decisions WHERE file_id=?", (file_id,)).fetchall()
        return {
            MarkerType(r["type"]): DecisionRow(
                MarkerType(r["type"]),
                _status(r["status"]),
                r["reason"],
                r["proposed_start_ms"],
                r["proposed_end_ms"],
                r["settings_fingerprint"],
                r["decided_at"],
                tuple(json.loads(r["decided_by"] or "[]")),
                bool(r["told_by_others"]),
            )
            for r in rows
        }

    def set_publish_state(
        self,
        file_id: int,
        server_id: str,
        *,
        item_id: str | None,
        markers: list[Marker] | None,
        status: str,
        message: str = "",
    ) -> None:
        """Record a publish attempt. ``markers=None`` keeps the last successfully published set."""
        now = self._now()
        with self._tx() as conn:
            if markers is None:
                prev = conn.execute(
                    "SELECT markers_json FROM publish_state WHERE file_id=? AND server_id=?", (file_id, server_id)
                ).fetchone()
                markers_json = prev["markers_json"] if prev else "[]"
            else:
                markers_json = self._markers_to_json(markers)
            conn.execute(
                "INSERT OR REPLACE INTO publish_state (file_id, server_id, item_id, markers_json, status, message, "
                "updated_at) VALUES (?,?,?,?,?,?,?)",
                (file_id, server_id, item_id, markers_json, status, message, now),
            )

    @staticmethod
    def _markers_to_json(markers: Iterable[Marker]) -> str:
        return json.dumps([[m.type.value, m.start_ms, m.end_ms, list(m.decided_by), m.locked] for m in markers])

    @staticmethod
    def _shown(markers_json: str) -> list[tuple[MarkerType, int, int]]:
        return [(m.type, m.start_ms, m.end_ms) for m in MarkerStore._markers_from_json(markers_json)]

    @staticmethod
    def _markers_from_json(text: str | None) -> tuple[Marker, ...]:
        return tuple(
            Marker(MarkerType(t), start, end, tuple(by), bool(locked))
            for t, start, end, by, locked in json.loads(text or "[]")
        )

    @staticmethod
    def _publish_row(r: sqlite3.Row) -> PublishStateRow:
        markers = MarkerStore._markers_from_json(r["markers_json"])
        return PublishStateRow(r["server_id"], r["item_id"], markers, r["status"], r["message"], r["updated_at"])

    def get_publish_state(self, file_id: int, server_id: str) -> PublishStateRow | None:
        """Last publish record for one server."""
        with self._reading() as conn:
            r = conn.execute(
                "SELECT * FROM publish_state WHERE file_id=? AND server_id=?", (file_id, server_id)
            ).fetchone()
        return self._publish_row(r) if r else None

    def publish_states(self, file_id: int) -> list[PublishStateRow]:
        """Publish records for every server, sorted by server id."""
        with self._reading() as conn:
            rows = conn.execute("SELECT * FROM publish_state WHERE file_id=? ORDER BY server_id", (file_id,)).fetchall()
        return [self._publish_row(r) for r in rows]

    def set_server_kind(self, file_id: int, kind: str) -> None:
        """Remember the kind an owning server reported for a file (cleared when the file changes).

        Args:
            file_id: The file.
            kind: ``movie``, ``episode`` or ``unknown``.
        """
        with self._tx() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO server_kinds (file_id, kind, confirmed_at) VALUES (?,?,?)",
                (file_id, kind, self._now()),
            )

    def get_server_kind(self, file_id: int) -> str | None:
        """The kind a server reported for this version of the file, or None when none has."""
        with self._reading() as conn:
            row = conn.execute("SELECT kind FROM server_kinds WHERE file_id=?", (file_id,)).fetchone()
        return row["kind"] if row else None

    def set_fingerprint(
        self,
        file_id: int,
        *,
        size: int,
        mtime_ns: int,
        window: str,
        start_s: float,
        length_s: float,
        algorithm: int,
        points: bytes,
    ) -> bool:
        """Store a fingerprint computed from the file with identity ``(size, mtime_ns)``.

        One that replaces a stored fingerprint (made another way: ``get_fingerprint`` refused it) of a window the matcher
        runs are matched from (the opening, its own or retimed) also drops the runs cached with the old one.

        Returns:
            False (nothing stored) when the file's row has another identity now: the file was replaced while ffmpeg
            ran, and its own next run fingerprints the new file.
        """
        with self._tx() as conn:
            row = conn.execute("SELECT size, mtime_ns FROM files WHERE id=?", (file_id,)).fetchone()
            if row is None or (row["size"], row["mtime_ns"]) != (size, mtime_ns):
                return False
            replaced = conn.execute(
                "SELECT 1 FROM fingerprints WHERE file_id=? AND window=?", (file_id, window)
            ).fetchone()
            matched_from = window == SEASON_PAIR_WINDOW or window.startswith(f"{SEASON_PAIR_WINDOW}@")
            if replaced and matched_from:
                conn.execute("DELETE FROM season_pair_runs WHERE file_a=? OR file_b=?", (file_id, file_id))
            conn.execute(
                "INSERT OR REPLACE INTO fingerprints (file_id, window, start_s, length_s, algorithm, points) "
                "VALUES (?,?,?,?,?,?)",
                (file_id, window, start_s, length_s, algorithm, points),
            )
        return True

    @staticmethod
    def _made_as(row: sqlite3.Row, algorithm: int | None, length_s: float | None) -> bool:
        # length_s is compared to the millisecond: the ffmpeg command passes it with three decimals.
        return (algorithm is None or row["algorithm"] == algorithm) and (
            length_s is None or round(row["length_s"], 3) == round(length_s, 3)
        )

    def get_fingerprint(
        self, file_id: int, window: str, *, algorithm: int | None = None, length_s: float | None = None
    ) -> StoredFingerprint | None:
        """The cached fingerprint of a file.

        Args:
            file_id: The file.
            window: The fingerprinted window.
            algorithm: The chromaprint algorithm it must have been made with (None: any).
            length_s: The window length it must have been made with (None: any).

        Returns:
            The fingerprint, or None when it was never fingerprinted (or changed since), or was made with another
            algorithm or window length (it is computed again).
        """
        with self._reading() as conn:
            r = conn.execute("SELECT * FROM fingerprints WHERE file_id=? AND window=?", (file_id, window)).fetchone()
        if r is None or not self._made_as(r, algorithm, length_s):
            return None
        return StoredFingerprint(
            r["file_id"], r["window"], r["start_s"], r["length_s"], r["algorithm"], bytes(r["points"])
        )

    def fingerprint_stretches(self, file_id: int, *, algorithm: int) -> list[StoredFingerprint]:
        """The stretches of a file fingerprinted on their own (windows named ``SEASON_PAIR_WINDOW`` and ``:``), in the
        order of their start."""
        with self._reading() as conn:
            rows = conn.execute(
                "SELECT * FROM fingerprints WHERE file_id=? AND window LIKE ? AND algorithm=? ORDER BY start_s, window",
                (file_id, f"{SEASON_PAIR_WINDOW}:%", algorithm),
            ).fetchall()
        return [
            StoredFingerprint(
                r["file_id"], r["window"], r["start_s"], r["length_s"], r["algorithm"], bytes(r["points"])
            )
            for r in rows
        ]

    @read_memoised
    def has_fingerprint(
        self, file_id: int, window: str, *, algorithm: int | None = None, length_s: float | None = None
    ) -> bool:
        """Whether ``get_fingerprint`` with the same arguments finds one, without reading its points."""
        with self._reading() as conn:
            r = conn.execute(
                "SELECT algorithm, length_s FROM fingerprints WHERE file_id=? AND window=?", (file_id, window)
            ).fetchone()
        return r is not None and self._made_as(r, algorithm, length_s)

    def fingerprinted_files(self, season_key: str, window: str, algorithm: int) -> list[str]:
        """The files of a season that have a fingerprint of this kind, sorted by path; ones missing from disk are left
        out.

        Args:
            season_key: The season's key (``files.season_key``).
            window: The fingerprinted window.
            algorithm: The algorithm it must have been made with.

        Returns:
            Their paths.
        """
        with self._reading() as conn:
            rows = conn.execute(
                "SELECT f.canonical_path FROM files f JOIN fingerprints p ON p.file_id = f.id AND p.window=? "
                "WHERE f.season_key=? AND p.algorithm=? AND f.missing_since IS NULL ORDER BY f.canonical_path",
                (window, season_key, algorithm),
            ).fetchall()
        return [r["canonical_path"] for r in rows]

    def season_keys(self) -> list[str]:
        """Every season of a stored file, missing from disk or not."""
        with self._reading() as conn:
            rows = conn.execute("SELECT DISTINCT season_key FROM files WHERE season_key IS NOT NULL").fetchall()
        return [r["season_key"] for r in rows]

    def fingerprint_checks(self, limit: int, missing_for: timedelta | None = None) -> list[FingerprintCheck]:
        """The next files with a cached fingerprint for the cache sweep to look for on disk (nothing is marked).

        In file id order from just after the cursor ``finish_fingerprint_checks`` left, wrapping round to the lowest id
        once the highest is passed, so each file is checked once per pass over the cache.

        Args:
            limit: Most files to return.
            missing_for: How long a file has to have been marked missing for ``FingerprintCheck.missing_long``; None
                says it of no file.

        Returns:
            Each file with its row's identity, in that order.
        """
        if limit <= 0:
            return []
        query = (
            "SELECT p.file_id, f.canonical_path, f.size, f.mtime_ns, f.missing_since FROM fingerprints p "
            "JOIN files f ON f.id = p.file_id WHERE p.file_id {} ? GROUP BY p.file_id ORDER BY p.file_id LIMIT ?"
        )
        with self._reading(snapshot=True) as conn:
            row = conn.execute("SELECT value FROM meta WHERE key=?", (_FINGERPRINT_CHECKED_UP_TO,)).fetchone()
            after = int(row["value"]) if row else 0
            batch = conn.execute(query.format(">"), (after, limit)).fetchall()
            if len(batch) < limit:
                batch += conn.execute(query.format("<="), (after, limit - len(batch))).fetchall()
        marked_before = None if missing_for is None else self._clock() - missing_for
        return [
            FingerprintCheck(
                r["file_id"],
                r["canonical_path"],
                r["size"],
                r["mtime_ns"],
                missing_long=marked_before is not None
                and r["missing_since"] is not None
                and datetime.fromisoformat(r["missing_since"]) <= marked_before,
            )
            for r in batch
        ]

    def finish_fingerprint_checks(self, checked_up_to: int, gone: Iterable[FingerprintCheck]) -> int:
        """Record a sweep's checks in one transaction: drop the cache of the files found gone, and move the cursor.

        A gone file's fingerprints, the matcher runs cached with them, its end-picture shares and failures, and its
        unreadable-member entries go. Its ``files`` row stays, with the decisions, locked markers and publish records tied to it. A file
        whose row has another identity or path than when it was listed is left alone: a new file came to that path, and its
        own run may already have fingerprinted it, or the file was moved and its row went with it
        (``missing.adopt_moved``).

        Args:
            checked_up_to: The id of the last file checked (``fingerprint_checks`` order); the next sweep starts after it.
            gone: Each file found gone, as ``fingerprint_checks`` listed it.

        Returns:
            How many files' cache was dropped.
        """
        dropped = 0
        with self._tx() as conn:
            conn.execute(
                "INSERT INTO meta(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                (_FINGERPRINT_CHECKED_UP_TO, str(checked_up_to)),
            )
            for check in gone:
                unchanged = conn.execute(
                    "SELECT 1 FROM files WHERE id=? AND size=? AND mtime_ns=? AND canonical_path=?",
                    (check.file_id, check.size, check.mtime_ns, check.canonical_path),
                ).fetchone()
                if unchanged is None:
                    continue
                dropped += 1
                conn.execute("DELETE FROM fingerprints WHERE file_id=?", (check.file_id,))
                for table in ("season_pair_runs", "season_end_pictures"):
                    conn.execute(f"DELETE FROM {table} WHERE file_a=? OR file_b=?", (check.file_id, check.file_id))
                for table in ("member_probe_failures", "member_fingerprint_failures", "end_picture_failures"):
                    conn.execute(f"DELETE FROM {table} WHERE canonical_path=?", (check.canonical_path,))
        return dropped

    def file_checks(self, limit: int) -> list[FileRecord]:
        """The next files for the missing-file sweep to look for on disk (nothing is marked).

        Files marked missing come first, up to half of ``limit``, so one that is back is seen soon; then files on
        disk. Each group goes in file id order from just after its own cursor (``finish_file_checks``), wrapping round
        to its lowest id once the highest is passed, so every file is checked once per pass over its group.

        Args:
            limit: Most files to return.

        Returns:
            The files' rows, marked ones first.
        """
        if limit <= 0:
            return []
        with self._reading(snapshot=True) as conn:
            marked = self._cursor_batch(conn, "missing_since IS NOT NULL", _MISSING_CHECKED_UP_TO, max(1, limit // 2))
            on_disk = self._cursor_batch(conn, "missing_since IS NULL", _FILES_CHECKED_UP_TO, limit - len(marked))
        return [self._file(r) for r in (*marked, *on_disk)]

    def _cursor_batch(self, conn: sqlite3.Connection, where: str, cursor_key: str, limit: int) -> list[sqlite3.Row]:
        """Up to ``limit`` rows of ``files`` matching ``where``, in id order from after the cursor, wrapping round."""
        if limit <= 0:
            return []
        query = f"SELECT * FROM files WHERE {where} AND id {{}} ? ORDER BY id LIMIT ?"  # noqa: S608 - fixed clauses
        row = conn.execute("SELECT value FROM meta WHERE key=?", (cursor_key,)).fetchone()
        after = int(row["value"]) if row else 0
        batch = conn.execute(query.format(">"), (after, limit)).fetchall()
        if len(batch) < limit:
            batch += conn.execute(query.format("<="), (after, limit - len(batch))).fetchall()
        return batch

    def finish_file_checks(self, *, missing_up_to: int | None, on_disk_up_to: int | None) -> None:
        """Move the missing-file sweep's cursors: the next sweep starts after these file ids (``file_checks`` order).

        Args:
            missing_up_to: The id of the last file checked among those listed as marked missing; None: not moved.
            on_disk_up_to: The same among those listed as on disk.
        """
        with self._tx() as conn:
            for key, value in ((_MISSING_CHECKED_UP_TO, missing_up_to), (_FILES_CHECKED_UP_TO, on_disk_up_to)):
                if value is not None:
                    conn.execute(
                        "INSERT INTO meta(key, value) VALUES (?, ?) "
                        "ON CONFLICT(key) DO UPDATE SET value=excluded.value",
                        (key, str(value)),
                    )

    def mark_missing(self, rec: FileRecord) -> bool:
        """Mark a file found gone from disk as missing, keeping everything stored about it.

        Only while its row still has the identity it had when it was read (before the disk was checked) and isn't
        marked yet: a new file stored at that path meanwhile (an upgrade landing) is on disk. Nothing is deleted:
        decisions, locked and edited markers, evidence and publish records stay, so a file that comes back (a disk
        that was only unmounted, an upgrade's gap) is as it was.

        Args:
            rec: The file, as its row was read.

        Returns:
            True when it was marked now.
        """
        with self._tx() as conn:
            return bool(
                conn.execute(
                    "UPDATE files SET missing_since=? WHERE id=? AND canonical_path=? AND size=? AND mtime_ns=? "
                    "AND missing_since IS NULL",
                    (self._now(), rec.id, rec.canonical_path, rec.size, rec.mtime_ns),
                ).rowcount
            )

    def clear_missing(self, file_id: int) -> bool:
        """The file is on disk again: take its ``missing_since`` mark off.

        Args:
            file_id: The file's row id.

        Returns:
            True when it was marked.
        """
        with self._tx() as conn:
            return bool(
                conn.execute(
                    "UPDATE files SET missing_since=NULL WHERE id=? AND missing_since IS NOT NULL", (file_id,)
                ).rowcount
            )

    def get_season_pair(
        self, file_a: int, file_b: int, matcher_version: int
    ) -> list[tuple[float, float, float, float]] | None:
        """Cached matcher runs between two files (``file_a`` was the matcher's first argument); None when not computed."""
        with self._reading() as conn:
            r = conn.execute(
                "SELECT runs_json FROM season_pair_runs WHERE file_a=? AND file_b=? AND matcher_version=?",
                (file_a, file_b, matcher_version),
            ).fetchone()
        return None if r is None else [tuple(run) for run in json.loads(r["runs_json"])]

    def set_season_pair(
        self,
        file_a: int,
        file_b: int,
        matcher_version: int,
        runs: list[tuple[float, float, float, float]],
        *,
        identity_a: tuple[int, int],
        identity_b: tuple[int, int],
    ) -> bool:
        """Cache matcher runs between two files.

        Args:
            file_a: The matcher's first file.
            file_b: The second file.
            matcher_version: The version the runs are valid for.
            runs: The runs.
            identity_a: ``(size, mtime_ns)`` of the first file as it was matched.
            identity_b: The same for the second file.

        Returns:
            False (nothing stored) when either file's row has another identity now or its fingerprint is gone: one of
            them was replaced while the season was matched.
        """
        with self._tx() as conn:
            rows = conn.execute(
                "SELECT f.id, f.size, f.mtime_ns FROM files f JOIN fingerprints p ON p.file_id = f.id "
                "AND p.window=? WHERE f.id IN (?, ?)",
                (SEASON_PAIR_WINDOW, file_a, file_b),
            ).fetchall()
            matched = {file_a: tuple(identity_a), file_b: tuple(identity_b)}
            if len(rows) != 2 or any((r["size"], r["mtime_ns"]) != matched[r["id"]] for r in rows):
                return False
            conn.execute(
                "DELETE FROM season_pair_runs WHERE file_a=? AND file_b=? AND matcher_version % ? != ?",
                (file_a, file_b, PAIR_VERSION_STEP, matcher_version % PAIR_VERSION_STEP),
            )
            conn.execute(
                "INSERT OR REPLACE INTO season_pair_runs (file_a, file_b, matcher_version, runs_json) VALUES (?,?,?,?)",
                (file_a, file_b, matcher_version, json.dumps([list(run) for run in runs])),
            )
        return True

    def get_end_picture(self, key: EndPictureKey, check_version: int) -> CachedShare | None:
        """A cached end-picture share between two files (season audio's check); None when not checked yet."""
        with self._reading() as conn:
            r = conn.execute(
                "SELECT share, card_ends FROM season_end_pictures WHERE file_a=? AND file_b=? AND start_ms=? AND end_ms=? "
                "AND offset_ms=? AND check_version=?",
                (*key, check_version),
            ).fetchone()
        if r is None:
            return None
        return CachedShare(r["share"], None if r["card_ends"] is None else tuple(json.loads(r["card_ends"])))

    def set_end_picture(
        self,
        key: EndPictureKey,
        check_version: int,
        share: float | None,
        *,
        card_ends_ms: Sequence[int] | None = None,
        identity_a: tuple[int, int],
        identity_b: tuple[int, int],
    ) -> bool:
        """Cache an end-picture share between two files.

        Args:
            key: The files and the stretch compared.
            check_version: The version the share is valid for.
            share: The share of matching frames, None when no frames could be compared.
            card_ends_ms: Where the cards both files show end, None when they weren't looked for.
            identity_a: ``(size, mtime_ns)`` of the first file as it was decoded.
            identity_b: The same for the second file.

        Returns:
            False (nothing stored) when either file's row has another identity now: one of them was replaced while it
            was decoded.
        """
        with self._tx() as conn:
            rows = conn.execute(
                "SELECT id, size, mtime_ns FROM files WHERE id IN (?, ?)", (key.file_a, key.file_b)
            ).fetchall()
            decoded = {key.file_a: tuple(identity_a), key.file_b: tuple(identity_b)}
            if len(rows) != 2 or any((r["size"], r["mtime_ns"]) != decoded[r["id"]] for r in rows):
                return False
            conn.execute(
                "INSERT OR REPLACE INTO season_end_pictures (file_a, file_b, start_ms, end_ms, offset_ms, "
                "check_version, share, card_ends) VALUES (?,?,?,?,?,?,?,?)",
                (*key, check_version, share, None if card_ends_ms is None else json.dumps(list(card_ends_ms))),
            )
        return True

    @read_memoised
    def get_detector_run(self, file_id: int, source: Source) -> str | None:
        """The signature a local detector's stored answer for a file was based on, or None."""
        with self._reading() as conn:
            r = conn.execute(
                "SELECT signature FROM detector_runs WHERE file_id=? AND source=?", (file_id, source.value)
            ).fetchone()
        return r["signature"] if r else None

    def set_detector_run(self, file_id: int, source: Source, signature: str) -> None:
        """Record what a local detector's answer for a file was based on."""
        with self._tx() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO detector_runs (file_id, source, signature, run_at) VALUES (?,?,?,?)",
                (file_id, source.value, signature, self._now()),
            )

    @read_memoised
    def get_detector_failure(self, file_id: int, source: Source) -> str | None:
        """The signature a local detector's last failed attempt for a file was based on, or None."""
        with self._reading() as conn:
            r = conn.execute(
                "SELECT signature FROM detector_failures WHERE file_id=? AND source=?", (file_id, source.value)
            ).fetchone()
        return r["signature"] if r else None

    def set_detector_failure(self, file_id: int, source: Source, signature: str) -> None:
        """Record what a local detector's failed attempt for a file was based on (replaces the previous one)."""
        with self._tx() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO detector_failures (file_id, source, signature, failed_at) VALUES (?,?,?,?)",
                (file_id, source.value, signature, self._now()),
            )

    def get_intro_chapter_limit(self, file_id: int) -> tuple[bool, int | None]:
        """The season intro-chapter limit a file's last decisions used.

        Returns:
            ``(stored, limit_ms)``: whether one was stored, and the limit (None: no limit applied).
        """
        with self._reading() as conn:
            r = conn.execute("SELECT limit_ms FROM intro_chapter_limits WHERE file_id=?", (file_id,)).fetchone()
        return (False, None) if r is None else (True, r["limit_ms"])

    @read_memoised
    def get_frame_rate(self, file_id: int) -> tuple[bool, float | None]:
        """A file's video frame rate as ffprobe read it from the file as its row is now.

        Returns:
            ``(stored, frame_rate)``: whether the file was probed for it with its current identity, and the rate (None:
            it has none).
        """
        with self._reading() as conn:
            r = conn.execute(
                "SELECT r.frame_rate FROM frame_rates r JOIN files f ON f.id = r.file_id "
                "AND f.size = r.size AND f.mtime_ns = r.mtime_ns WHERE r.file_id=?",
                (file_id,),
            ).fetchone()
        return (False, None) if r is None else (True, r["frame_rate"])

    def set_frame_rate(self, file_id: int, frame_rate: float | None, *, identity: tuple[int, int]) -> bool:
        """Store a file's video frame rate as ffprobe read it. A rate other than the stored one (a first one
        included) drops the file's cached season pairs: they may have been matched at another speed.

        Args:
            file_id: The file.
            frame_rate: The rate, None when it has none.
            identity: ``(size, mtime_ns)`` of the file as it was probed.

        Returns:
            False (nothing stored) when the file's row has another identity now: it was replaced while it was probed.
        """
        with self._tx() as conn:
            row = conn.execute("SELECT size, mtime_ns FROM files WHERE id=?", (file_id,)).fetchone()
            if row is None or (row["size"], row["mtime_ns"]) != tuple(identity):
                return False
            self._write_frame_rate(conn, file_id, identity, frame_rate)
        return True

    @staticmethod
    def _write_frame_rate(
        conn: sqlite3.Connection, file_id: int, identity: tuple[int, int], frame_rate: float | None
    ) -> None:
        old = conn.execute("SELECT size, mtime_ns, frame_rate FROM frame_rates WHERE file_id=?", (file_id,)).fetchone()
        if old is None or (old["size"], old["mtime_ns"], old["frame_rate"]) != (*identity, frame_rate):
            conn.execute("DELETE FROM season_pair_runs WHERE file_a=? OR file_b=?", (file_id, file_id))
        conn.execute(
            "INSERT OR REPLACE INTO frame_rates (file_id, size, mtime_ns, frame_rate) VALUES (?,?,?,?)",
            (file_id, *identity, frame_rate),
        )

    def set_intro_chapter_limit(self, file_id: int, limit_ms: int | None) -> None:
        """Record the season intro-chapter limit a file's decisions were just made with."""
        with self._tx() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO intro_chapter_limits (file_id, limit_ms, decided_at) VALUES (?,?,?)",
                (file_id, limit_ms, self._now()),
            )

    @read_memoised
    def is_use_ours(self, file_id: int) -> bool:
        """Whether the file is set to send this app's markers to every server, whatever its setting says."""
        with self._reading() as conn:
            return conn.execute("SELECT 1 FROM file_use_ours WHERE file_id=?", (file_id,)).fetchone() is not None

    def set_use_ours(self, file_id: int, on: bool) -> None:
        """Set or clear a file's "use this app's markers" choice.

        Not cleared when the file is replaced (``upsert_file``): it is a choice about the path, as a lock is.
        """
        with self._tx() as conn:
            if on:
                conn.execute(
                    "INSERT OR IGNORE INTO file_use_ours (file_id, set_at) VALUES (?,?)", (file_id, self._now())
                )
            else:
                conn.execute("DELETE FROM file_use_ours WHERE file_id=?", (file_id,))

    @staticmethod
    def _share_row(r: sqlite3.Row) -> ShareRow:
        return ShareRow(
            file_id=r["file_id"],
            type=MarkerType(r["type"]),
            status=r["status"],
            detail=r["detail"],
            kind=r["kind"],
            tmdb=r["tmdb"],
            imdb=r["imdb"],
            tvdb=r["tvdb"],
            season=r["season"],
            episode=r["episode"],
            log_title=r["log_title"],
            start_ms=r["start_ms"],
            end_ms=r["end_ms"],
            duration_ms=r["duration_ms"],
            locked=bool(r["locked"]),
            ready_at=r["ready_at"],
            checked_at=r["checked_at"],
            updated_at=r["updated_at"],
            canonical_path=r["canonical_path"] if "canonical_path" in r.keys() else "",  # noqa: SIM118
            episode_tvdb=r["episode_tvdb"],
            mapping=r["mapping"],
            tidb_tvdb=r["tidb_tvdb"],
            tidb_season=r["tidb_season"],
            tidb_episode=r["tidb_episode"],
        )

    def queue_share(
        self,
        file_id: int,
        mtype: MarkerType,
        *,
        ids: MediaIds,
        episode_tvdb: str | None,
        mapping: str | None,
        log_title: str,
        start_ms: int,
        end_ms: int | None,
        duration_ms: int | None,
        locked: bool,
        ready_at: str,
    ) -> None:
        """Queue a span to share, or refresh the queued one.

        No row: a waiting row is added. A sent row never changes. Changed times or a changed identity (ids, episode
        id or order) start over (waiting, a new ``ready_at``, the last answer cleared). Otherwise only ``locked``
        updates, and a waiting row keeps the earlier ``ready_at``, so locking a span makes it ready now.

        Args:
            file_id: The file.
            mtype: The span's type.
            ids: External ids to send it with.
            episode_tvdb: The server's TheTVDB id for the episode, None for a film.
            mapping: The episode order to send, None for the default.
            log_title: How the job log names the file.
            start_ms: Start of the span.
            end_ms: End of the span, None when it runs to the end of the file.
            duration_ms: The file's length.
            locked: Whether the user set the span.
            ready_at: ISO time from which it may be sent.
        """
        now = self._now()
        with self._tx() as conn:
            row = conn.execute(
                "SELECT status, start_ms, end_ms, ready_at, kind, tmdb, imdb, tvdb, season, episode, episode_tvdb, "
                "mapping FROM theintrodb_shares WHERE file_id=? AND type=?",
                (file_id, mtype.value),
            ).fetchone()
            if row is None:
                conn.execute(
                    "INSERT INTO theintrodb_shares (file_id, type, status, kind, tmdb, imdb, tvdb, season, episode, "
                    "episode_tvdb, mapping, log_title, start_ms, end_ms, duration_ms, locked, ready_at, updated_at) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (
                        file_id,
                        mtype.value,
                        SHARE_WAITING,
                        ids.kind,
                        ids.tmdb,
                        ids.imdb,
                        ids.tvdb,
                        ids.season,
                        ids.episode,
                        episode_tvdb,
                        mapping,
                        log_title,
                        start_ms,
                        end_ms,
                        duration_ms,
                        int(locked),
                        ready_at,
                        now,
                    ),
                )
                return
            if row["status"] == SHARE_SENT:
                return
            same_times = (row["start_ms"], row["end_ms"]) == (start_ms, end_ms)
            same_identity = (
                (row["kind"], row["tmdb"], row["imdb"], row["tvdb"], row["season"], row["episode"])
                == (ids.kind, ids.tmdb, ids.imdb, ids.tvdb, ids.season, ids.episode)
                and row["episode_tvdb"] == episode_tvdb
                and row["mapping"] == mapping
            )
            if not (same_times and same_identity):
                conn.execute(
                    "UPDATE theintrodb_shares SET status=?, detail='', checked_at=NULL, kind=?, tmdb=?, imdb=?, "
                    "tvdb=?, season=?, episode=?, episode_tvdb=?, mapping=?, log_title=?, "
                    "start_ms=?, end_ms=?, duration_ms=?, locked=?, ready_at=?, updated_at=? "
                    "WHERE file_id=? AND type=?",
                    (
                        SHARE_WAITING,
                        ids.kind,
                        ids.tmdb,
                        ids.imdb,
                        ids.tvdb,
                        ids.season,
                        ids.episode,
                        episode_tvdb,
                        mapping,
                        log_title,
                        start_ms,
                        end_ms,
                        duration_ms,
                        int(locked),
                        ready_at,
                        now,
                        file_id,
                        mtype.value,
                    ),
                )
                return
            keep_ready_at = min(row["ready_at"], ready_at) if row["status"] == SHARE_WAITING else row["ready_at"]
            conn.execute(
                "UPDATE theintrodb_shares SET locked=?, ready_at=?, updated_at=? WHERE file_id=? AND type=?",
                (int(locked), keep_ready_at, now, file_id, mtype.value),
            )

    def share_rows(self, file_id: int) -> dict[MarkerType, ShareRow]:
        """A file's share rows by type."""
        with self._reading() as conn:
            rows = conn.execute(
                "SELECT s.*, f.canonical_path FROM theintrodb_shares s JOIN files f ON f.id=s.file_id "
                "WHERE s.file_id=?",
                (file_id,),
            ).fetchall()
        shares = [self._share_row(r) for r in rows]
        return {share.type: share for share in shares}

    def share_identity(self, file_id: int) -> tuple[MediaIds, str | None, str | None] | None:
        """The ids, episode id and order a file's unsent share rows were queued with.

        None when it has no such row, or an episode row that holds no episode id (queued before it was kept).
        """
        with self._reading() as conn:
            row = conn.execute(
                "SELECT * FROM theintrodb_shares WHERE file_id=? AND status!=?"
                " AND (kind!='episode' OR (episode_tvdb IS NOT NULL AND episode_tvdb!=''"
                " AND episode_tvdb NOT GLOB '*[^0-9]*')) ORDER BY type LIMIT 1",
                (file_id, SHARE_SENT),
            ).fetchone()
        if row is None:
            return None
        share = self._share_row(row)
        if not share.identity_complete:
            return None
        return share.ids, share.episode_tvdb, share.mapping

    def sent_share_spans(
        self,
        *,
        tvdb: str | None = None,
        season: int | None = None,
        episode: int | None = None,
        tmdb: str | None = None,
        imdb: str | None = None,
        episode_tvdb: str | None = None,
    ) -> list[tuple[MarkerType, int, int | None]]:
        """The spans this app sent for one title, as ``(type, start, end)``.

        An episode asked by its TheTVDB id (``episode_tvdb``, digits only) is matched on that id. Otherwise it is
        matched on the series id and numbers TheIntroDB stored the span under (all three needed). A
        film is matched on the tmdb id, else the imdb id, the span was sent with. Nothing matches on missing values.
        """
        where: str
        args: tuple[Any, ...]
        if episode_tvdb is not None:
            if not episode_tvdb.isascii() or not episode_tvdb.isdigit():
                return []
            where, args = "kind='episode' AND episode_tvdb=?", (episode_tvdb,)
        elif tmdb or imdb:
            column, value = ("tmdb", tmdb) if tmdb else ("imdb", imdb)
            where, args = f"kind='movie' AND {column}=?", (value,)
        elif tvdb and season is not None and episode is not None:
            where, args = "tidb_tvdb=? AND tidb_season=? AND tidb_episode=?", (tvdb, season, episode)
        else:
            return []
        with self._reading() as conn:
            rows = conn.execute(
                f"SELECT type, start_ms, end_ms FROM theintrodb_shares WHERE status=? AND {where}",  # noqa: S608
                (SHARE_SENT, *args),
            ).fetchall()
        return [(MarkerType(r["type"]), r["start_ms"], r["end_ms"]) for r in rows]

    def ready_shares(
        self, *, now: datetime, recheck_before: datetime, limit: int, file_id: int | None = None
    ) -> list[ShareRow]:
        """Spans due to be sent or asked about again, locked first, then oldest ready time.

        Args:
            now: Waiting spans whose ready time has passed are due.
            recheck_before: "Already there" and "title doesn't match" spans last checked at or before this are due,
                unless postponed past ``now``.
            limit: Most rows to return.
            file_id: Only this file's spans.

        Returns:
            The spans; files marked missing are left out.
        """
        sql = (
            "SELECT s.*, f.canonical_path FROM theintrodb_shares s JOIN files f ON f.id=s.file_id "
            "WHERE f.missing_since IS NULL AND ((s.status=? AND s.ready_at<=?) OR (s.status IN (?,?) AND s.checked_at<=? AND s.ready_at<=?))"
        )
        args: list[object] = [
            SHARE_WAITING,
            now.isoformat(),
            SHARE_ALREADY_THERE,
            SHARE_EPISODE_MISMATCH,
            recheck_before.isoformat(),
            now.isoformat(),
        ]
        if file_id is not None:
            sql += " AND s.file_id=?"
            args.append(file_id)
        sql += " ORDER BY s.locked DESC, s.ready_at, s.file_id, s.type LIMIT ?"
        args.append(limit)
        with self._reading() as conn:
            rows = conn.execute(sql, args).fetchall()
        return [self._share_row(r) for r in rows]

    @staticmethod
    def _clear_unsent_shares(conn: sqlite3.Connection, file_id: int) -> None:
        """Forget a file's queued and answered spans; what was sent stays so it is never sent twice."""
        conn.execute("DELETE FROM theintrodb_shares WHERE file_id=? AND status!=?", (file_id, SHARE_SENT))
        conn.execute(
            "UPDATE theintrodb_shares SET log_title='' WHERE file_id=? AND status=?",
            (file_id, SHARE_SENT),
        )

    def record_share_result(
        self,
        file_id: int,
        mtype: MarkerType,
        status: str,
        detail: str = "",
        *,
        row: ShareRow | None = None,
        tidb: tuple[str | None, int | None, int | None] | None = None,
    ) -> bool:
        """Record what became of a span (sent, already there, ...) and when it was checked.

        Args:
            file_id: The file.
            mtype: The span's type.
            status: The status to record.
            detail: Why, for a refusal.
            row: The row that was sent. When given, only a row that still holds those times is updated: one queued
                again with new times meanwhile stays as it is. A sent row whose (file, type) row is gone (forgotten
                while it was being sent) is stored again, so the span is never sent twice.
            tidb: The series id, season and episode TheIntroDB stored a sent span under.

        Returns:
            Whether a row was updated.
        """
        now = self._now()
        sets = ["status=?", "detail=?", "checked_at=?", "updated_at=?"]
        values: list[Any] = [status, detail, now, now]
        if tidb is not None:
            sets = ["tidb_tvdb=?", "tidb_season=?", "tidb_episode=?", *sets]
            values = [*tidb, *values]
        where = "file_id=? AND type=?"
        args: list[Any] = [*values, file_id, mtype.value]
        if row is not None:
            where += " AND start_ms IS ? AND end_ms IS ?"
            args += [row.start_ms, row.end_ms]
        sql = f"UPDATE theintrodb_shares SET {', '.join(sets)} WHERE {where}"  # noqa: S608
        with self._tx() as conn:
            cur = conn.execute(sql, args)
            if cur.rowcount == 0 and row is not None and status == SHARE_SENT:
                gone = conn.execute(
                    "SELECT 1 FROM theintrodb_shares WHERE file_id=? AND type=?", (file_id, mtype.value)
                ).fetchone()
                if gone is None:
                    conn.execute(
                        "INSERT INTO theintrodb_shares (file_id, type, status, detail, kind, tmdb, imdb, tvdb, season, "
                        "episode, episode_tvdb, mapping, tidb_tvdb, tidb_season, tidb_episode, log_title, start_ms, "
                        "end_ms, duration_ms, locked, ready_at, checked_at, updated_at) "
                        "VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                        (
                            file_id,
                            mtype.value,
                            SHARE_SENT,
                            detail,
                            row.kind,
                            row.tmdb,
                            row.imdb,
                            row.tvdb,
                            row.season,
                            row.episode,
                            row.episode_tvdb,
                            row.mapping,
                            *(tidb or (None, None, None)),
                            row.log_title,
                            row.start_ms,
                            row.end_ms,
                            row.duration_ms,
                            int(row.locked),
                            row.ready_at,
                            now,
                            now,
                        ),
                    )
                    return True
        return cur.rowcount > 0

    def postpone_share(self, row: ShareRow, ready_at: str) -> None:
        """Keep a span not due before ``ready_at`` (after a failure that isn't its own).

        A waiting span stays waiting; an "already there" or "title doesn't match" span stays as it is and its
        re-check is held back, so neither blocks the spans behind it.
        """
        with self._tx() as conn:
            conn.execute(
                "UPDATE theintrodb_shares SET ready_at=?, updated_at=? "
                "WHERE file_id=? AND type=? AND status IN (?,?,?) AND start_ms IS ? AND end_ms IS ?",
                (
                    ready_at,
                    self._now(),
                    row.file_id,
                    row.type.value,
                    SHARE_WAITING,
                    SHARE_ALREADY_THERE,
                    SHARE_EPISODE_MISMATCH,
                    row.start_ms,
                    row.end_ms,
                ),
            )

    def drop_share(self, file_id: int, mtype: MarkerType) -> None:
        """Forget a span that is no longer to be shared."""
        with self._tx() as conn:
            conn.execute("DELETE FROM theintrodb_shares WHERE file_id=? AND type=?", (file_id, mtype.value))

    def share_counts(self, day: str) -> dict[str, int]:
        """Counts for Settings: spans sent on a UTC day (YYYY-MM-DD), waiting, and already on TheIntroDB."""
        with self._reading() as conn:
            row = conn.execute(
                "SELECT COALESCE(SUM(status=? AND substr(checked_at,1,10)=?),0) AS sent_today, "
                "COALESCE(SUM(status=?),0) AS waiting, COALESCE(SUM(status=?),0) AS already_there "
                "FROM theintrodb_shares",
                (SHARE_SENT, day, SHARE_WAITING, SHARE_ALREADY_THERE),
            ).fetchone()
        return {"sent_today": row["sent_today"], "waiting": row["waiting"], "already_there": row["already_there"]}

    def forget_file(self, file_id: int) -> None:
        """Drop everything this app found for a file, locked markers included, so the next job reads it from scratch.

        Kept: the file's row, what was last sent to each server (``publish_state``, needed to replace or remove it),
        the per-server item records, and the "use this app's markers" choice. A file that isn't stored does nothing.

        Args:
            file_id: The file.
        """
        with self._tx() as conn:
            row = conn.execute("SELECT canonical_path FROM files WHERE id=?", (file_id,)).fetchone()
            if row is None:
                return
            for table in (*_PER_FILE_ANSWER_TABLES, "markers", "replaced_decisions", "replaced_versions"):
                conn.execute(f"DELETE FROM {table} WHERE file_id=?", (file_id,))  # noqa: S608
            self._clear_unsent_shares(conn, file_id)
            for table in _PAIR_TABLES:
                conn.execute(f"DELETE FROM {table} WHERE file_a=? OR file_b=?", (file_id, file_id))  # noqa: S608
            for table in _IDENTITY_FAILURE_TABLES:
                conn.execute(f"DELETE FROM {table} WHERE canonical_path=?", (row["canonical_path"],))  # noqa: S608

    def _record_identity_failure(
        self, table: str, identity: FileIdentity, failed_at: datetime, forget_before: datetime
    ) -> None:
        """Remember a failure for a file with this identity (replaces the path's older entry).

        Entries that no longer hold a file back are forgotten in the same write: the tables aren't tied to file rows,
        and a path gone from disk is never tried or recorded again, so its entry would otherwise stay.
        """
        if table not in _IDENTITY_FAILURE_TABLES:
            raise ValueError(table)
        with self._tx() as conn:
            conn.execute(f"DELETE FROM {table} WHERE failed_at < ?", (forget_before.isoformat(),))  # noqa: S608
            conn.execute(
                f"INSERT OR REPLACE INTO {table} (canonical_path, size, mtime_ns, failed_at) VALUES (?,?,?,?)",  # noqa: S608
                (identity.canonical_path, identity.size, identity.mtime_ns, failed_at.isoformat()),
            )

    @read_memoised
    def _identity_failed_at(self, table: str, identity: FileIdentity) -> datetime | None:
        """When a failure with exactly this identity was last recorded, or None (never, or another identity)."""
        if table not in _IDENTITY_FAILURE_TABLES:
            raise ValueError(table)
        with self._reading() as conn:
            r = conn.execute(
                f"SELECT failed_at FROM {table} WHERE canonical_path=? AND size=? AND mtime_ns=?",  # noqa: S608
                (identity.canonical_path, identity.size, identity.mtime_ns),
            ).fetchone()
        return datetime.fromisoformat(r["failed_at"]) if r else None

    def record_member_probe_failure(
        self, identity: FileIdentity, failed_at: datetime, *, forget_before: datetime
    ) -> None:
        """Remember that a season member with this identity couldn't be probed.

        Args:
            identity: The file as it was when probing failed.
            failed_at: When (the job's clock).
            forget_before: Entries of any path that failed before this are removed.
        """
        self._record_identity_failure("member_probe_failures", identity, failed_at, forget_before)

    def member_probe_failed_at(self, identity: FileIdentity) -> datetime | None:
        """When probing a season member with exactly this identity last failed, or None (never, or another identity)."""
        return self._identity_failed_at("member_probe_failures", identity)

    def record_member_fingerprint_failure(
        self, identity: FileIdentity, failed_at: datetime, *, forget_before: datetime
    ) -> None:
        """Remember that a file with this identity couldn't be fingerprinted.

        Args:
            identity: The file as it was when ffmpeg failed.
            failed_at: When (the job's clock).
            forget_before: Entries of any path that failed before this are removed.
        """
        self._record_identity_failure("member_fingerprint_failures", identity, failed_at, forget_before)

    def member_fingerprint_failed_at(self, identity: FileIdentity) -> datetime | None:
        """When fingerprinting a file with exactly this identity last failed, or None (never, or another identity)."""
        return self._identity_failed_at("member_fingerprint_failures", identity)

    def record_end_picture_failure(
        self, identity: FileIdentity, failed_at: datetime, *, forget_before: datetime
    ) -> None:
        """Remember that season audio's end-picture check couldn't read a file with this identity.

        Args:
            identity: The file as it was when the read failed.
            failed_at: When (the job's clock).
            forget_before: Entries of any path that failed before this are removed.
        """
        self._record_identity_failure("end_picture_failures", identity, failed_at, forget_before)

    def end_picture_failed_at(self, identity: FileIdentity) -> datetime | None:
        """When the end-picture check last failed to read a file with exactly this identity, or None."""
        return self._identity_failed_at("end_picture_failures", identity)

    def record_credits_text_timeout(
        self, identity: FileIdentity, failed_at: datetime, *, forget_before: datetime
    ) -> None:
        """Remember that a file with this identity timed out decoding its credit text.

        Args:
            identity: The file as it was when the decode timed out.
            failed_at: When (the job's clock).
            forget_before: Entries of any path that timed out before this are removed.
        """
        self._record_identity_failure("credits_text_timeouts", identity, failed_at, forget_before)

    def credits_text_timed_out_at(self, identity: FileIdentity) -> datetime | None:
        """When decoding this identity's credit text last timed out, or None (never, or another identity)."""
        return self._identity_failed_at("credits_text_timeouts", identity)

    def get_item_publish_state(self, server_id: str, item_id: str) -> ItemPublishStateRow | None:
        """What this app last left on a server item, or None when it never published there."""
        with self._reading(snapshot=True) as conn:
            r = conn.execute(
                "SELECT * FROM item_publish_state WHERE server_id=? AND item_id=?", (server_id, item_id)
            ).fetchone()
            if r is None:
                return None
            kept = self._kept_types(conn, server_id, item_id)
            files_row = conn.execute(
                "SELECT files_json FROM item_versions WHERE server_id=? AND item_id=?", (server_id, item_id)
            ).fetchone()
        item_files = tuple(json.loads(files_row["files_json"])) if files_row else None
        return ItemPublishStateRow(
            r["server_id"],
            r["item_id"],
            self._markers_from_json(r["markers_json"]),
            r["status"],
            r["version"],
            r["updated_at"],
            kept,
            item_files,
        )

    @staticmethod
    def _kept_types(conn: sqlite3.Connection, server_id: str, item_id: str) -> frozenset[MarkerType]:
        rows = conn.execute(
            "SELECT type FROM item_kept_types WHERE server_id=? AND item_id=?", (server_id, item_id)
        ).fetchall()
        return frozenset(MarkerType(r["type"]) for r in rows)

    def set_item_publish_state(
        self,
        server_id: str,
        item_id: str,
        markers: list[Marker] | None,
        status: str,
        *,
        kept_types: Iterable[MarkerType] | None = None,
        item_files: Iterable[str] | None = None,
    ) -> int:
        """Record what is ours on a server item after a publish attempt.

        ``version`` goes up only when the status or what the server shows changes: markers compare by (type, start,
        end), so versions that agree on the times but were decided by different sources don't bump it for each other.
        The version doesn't stop two versions that show different times from rewriting the item in turn; the Plex
        publisher keeps the previous times when every version agrees with them.

        Args:
            server_id: The server.
            item_id: The server's item id.
            markers: Ours on the item now (sorted by start when stored); None keeps the markers recorded before (a
                failed write), or none for a new row.
            status: ``written``, ``failed``, or ``gone`` (the server no longer has the item; ``mark_item_gone``).
            kept_types: Types whose rows on the item are the server's own and kept there; None keeps the recorded
                ones. A change bumps the version like a change of markers.
            item_files: The item's version files the write computed the set for; None keeps the recorded ones.
                Recording them never bumps the version.

        Returns:
            The row's version.
        """
        now = self._now()
        with self._tx() as conn:
            if item_files is not None:
                conn.execute(
                    "INSERT OR REPLACE INTO item_versions (server_id, item_id, files_json) VALUES (?,?,?)",
                    (server_id, item_id, json.dumps(sorted(item_files))),
                )
            row = conn.execute(
                "SELECT markers_json, status, version FROM item_publish_state WHERE server_id=? AND item_id=?",
                (server_id, item_id),
            ).fetchone()
            if markers is None:
                markers_json = row["markers_json"] if row else "[]"
            else:
                markers_json = self._markers_to_json(sorted(markers, key=lambda m: (m.start_ms, m.type.value)))
            kept_before = self._kept_types(conn, server_id, item_id)
            kept = kept_before if kept_types is None else frozenset(kept_types)
            if (
                row is not None
                and row["status"] == status
                and self._shown(row["markers_json"]) == self._shown(markers_json)
                and kept == kept_before
            ):
                return int(row["version"])
            version = int(row["version"]) + 1 if row else 1
            conn.execute(
                "INSERT OR REPLACE INTO item_publish_state (server_id, item_id, markers_json, status, version, "
                "updated_at) VALUES (?,?,?,?,?,?)",
                (server_id, item_id, markers_json, status, version, now),
            )
            if kept != kept_before:
                conn.execute("DELETE FROM item_kept_types WHERE server_id=? AND item_id=?", (server_id, item_id))
                conn.executemany(
                    "INSERT INTO item_kept_types (server_id, item_id, type) VALUES (?,?,?)",
                    [(server_id, item_id, mtype.value) for mtype in sorted(kept, key=lambda t: t.value)],
                )
        return version

    def published_to_item(self, server_id: str, item_id: str) -> bool:
        """Whether our markers are (or may still be) on this server item, from any file's publish.

        Plex shows one marker set per item across all its versions, and its markers can't be told apart from ours, so
        a version that was never published itself must still not read them back as a second opinion. An item whose
        types are all kept as Plex's own counts too: a kept type can still hold a marker of ours.
        """
        row = self.get_item_publish_state(server_id, item_id)
        return bool(row and (row.markers or row.kept_types))

    def published_items(self, server_id: str) -> list[ItemPublishStateRow]:
        """Server items where this app's last write succeeded and left markers of ours, kept the server's own, or
        left a type to the server's own marker without deciding it (``ItemPublishStateRow.own_types``).

        Args:
            server_id: The server.

        Returns:
            The items' rows, by item id (text order).
        """
        with self._reading(snapshot=True) as conn:
            rows = conn.execute(
                "SELECT * FROM item_publish_state WHERE server_id=? AND status='written' ORDER BY item_id", (server_id,)
            ).fetchall()
            kept: dict[str, set[MarkerType]] = {}
            for r in conn.execute("SELECT item_id, type FROM item_kept_types WHERE server_id=?", (server_id,)):
                kept.setdefault(r["item_id"], set()).add(MarkerType(r["type"]))
            own: dict[str, set[MarkerType]] = {}
            kept_own_rows = [
                r
                for r in conn.execute(
                    "SELECT p.item_id, d.type, d.reason, f.canonical_path, f.size, f.mtime_ns FROM publish_state p "
                    "JOIN decisions d ON d.file_id = p.file_id JOIN files f ON f.id = p.file_id "
                    "WHERE p.server_id=? AND p.item_id IS NOT NULL AND d.status=?",
                    (server_id, DecisionStatus.DISABLED.value),
                )
                if is_kept_own(DecisionStatus.DISABLED, r["reason"])
            ]
        for r in kept_own_rows:
            # A file gone or replaced since its run says nothing about the item now (a deleted version's kept status
            # would list the item as missing on every run).
            if _same_identity_on_disk(r["canonical_path"], r["size"], r["mtime_ns"]):
                own.setdefault(r["item_id"], set()).add(MarkerType(r["type"]))
        with self._reading() as conn:
            files = {
                r["item_id"]: tuple(json.loads(r["files_json"]))
                for r in conn.execute("SELECT item_id, files_json FROM item_versions WHERE server_id=?", (server_id,))
            }
        out = []
        for r in rows:
            markers = self._markers_from_json(r["markers_json"])
            kept_types = frozenset(kept.get(r["item_id"], ()))
            own_types = frozenset(own.get(r["item_id"], ())) - {m.type for m in markers} - kept_types
            if markers or kept_types or own_types:
                out.append(
                    ItemPublishStateRow(
                        r["server_id"],
                        r["item_id"],
                        markers,
                        r["status"],
                        r["version"],
                        r["updated_at"],
                        kept_types,
                        files.get(r["item_id"]),
                        own_types,
                    )
                )
        return out

    def failed_items_due(
        self, server_ids: Iterable[str], *, now: datetime, after: Sequence[timedelta]
    ) -> list[tuple[str, str]]:
        """Server items whose last publish failed and whose next Check servers retry is due.

        The n-th retry is due once ``after[n]`` has passed since the failure or the retry before it; none after
        ``len(after)`` retries. A publish that succeeds, or fails again after one that did, starts the count over (the
        item row's version changes; a failure repeated on a retry doesn't change it).

        Args:
            server_ids: The servers.
            now: The current time.
            after: The backoff steps.

        Returns:
            ``(server_id, item_id)`` pairs, items never retried first, then the longest waiting.
        """
        ids = sorted(set(server_ids))
        if not ids or not after:
            return []
        marks = ",".join("?" * len(ids))
        with self._reading() as conn:
            rows = conn.execute(
                "SELECT i.server_id, i.item_id, i.updated_at, r.retries, r.retried_at FROM item_publish_state i "
                "LEFT JOIN failed_item_retries r ON r.server_id = i.server_id AND r.item_id = i.item_id "
                "AND r.item_version = i.version "
                f"WHERE i.status = 'failed' AND i.server_id IN ({marks})",  # noqa: S608 - placeholders only
                ids,
            ).fetchall()
        due = []
        for r in rows:
            retries = int(r["retries"] or 0)
            since = max(r["updated_at"], r["retried_at"] or "")
            if retries < len(after) and datetime.fromisoformat(since) < now - after[retries]:
                due.append((retries > 0, since, r["server_id"], r["item_id"]))
        return [(server_id, item_id) for _, _, server_id, item_id in sorted(due)]

    def record_failed_item_retries(self, pairs: Iterable[tuple[str, str]], *, listed_at: str | None = None) -> None:
        """Count one Check servers retry now for each of these ``(server_id, item_id)`` failed items.

        Args:
            pairs: The items.
            listed_at: When the Check servers run whose file ran listed them (ISO time): an item already counted since
                then isn't counted again (another of its files ran first, or a run revived after a restart ran the file
                again). None counts every item.
        """
        now = self._now()
        with self._tx() as conn:
            for server_id, item_id in pairs:
                conn.execute(
                    "INSERT INTO failed_item_retries (server_id, item_id, item_version, retries, retried_at) "
                    "SELECT server_id, item_id, version, 1, ? FROM item_publish_state WHERE server_id=? AND item_id=? "
                    "ON CONFLICT(server_id, item_id) DO UPDATE SET retries = CASE WHEN "
                    "failed_item_retries.item_version = excluded.item_version THEN failed_item_retries.retries + 1 "
                    "ELSE 1 END, item_version = excluded.item_version, retried_at = excluded.retried_at "
                    "WHERE ? IS NULL OR failed_item_retries.retried_at < ?",
                    (now, server_id, item_id, listed_at, listed_at),
                )

    def files_for_item(self, server_id: str, item_id: str) -> list[str]:
        """Local files whose last publish to this server went to this item.

        Args:
            server_id: The server.
            item_id: The server's item id.

        Returns:
            Their canonical paths, sorted.
        """
        with self._reading() as conn:
            rows = conn.execute(
                "SELECT f.canonical_path FROM publish_state p JOIN files f ON f.id = p.file_id "
                "WHERE p.server_id=? AND p.item_id=? ORDER BY f.canonical_path",
                (server_id, item_id),
            ).fetchall()
        return [r["canonical_path"] for r in rows]

    def files_with_undelivered_locks(self, server_ids: Iterable[str]) -> list[tuple[str, str]]:
        """Files with a marker the user locked whose last publish to one of these servers didn't land.

        ``failed`` (the write or the publish deadline failed) and ``skipped`` (the server couldn't take markers then:
        down, plugin missing) both mean the user's edit never reached the server. ``waiting`` is left out: it is a Plex
        item whose other versions haven't agreed yet, and publishing this file again can't make them agree.

        Args:
            server_ids: The servers to look at.

        Returns:
            ``(canonical_path, server_id)`` pairs, sorted by path then server.
        """
        ids = sorted(set(server_ids))
        if not ids:
            return []
        marks = ",".join("?" * len(ids))
        with self._reading() as conn:
            rows = conn.execute(
                "SELECT DISTINCT f.canonical_path, p.server_id FROM markers m "
                "JOIN files f ON f.id = m.file_id JOIN publish_state p ON p.file_id = m.file_id "
                f"WHERE m.locked=1 AND p.status IN ('failed','skipped') AND p.server_id IN ({marks}) "  # noqa: S608
                "AND f.missing_since IS NULL ORDER BY f.canonical_path, p.server_id",
                ids,
            ).fetchall()
        return [(r["canonical_path"], r["server_id"]) for r in rows]

    def server_rechecks_due(
        self, server_ids: Iterable[str], *, now: datetime, after: Sequence[timedelta], limit: int
    ) -> list[tuple[str, str]]:
        """Decided files due to have a server asked again for its own markers. Nothing is written: a Check servers run
        marks what it took once the file ran (``mark_server_rechecks_taken``), so a run that ends first leaves it due.

        A file qualifies for a server when its credits or preview are decided (the types a server's own markers can
        shorten), nothing of ours is on the server item it last published to, and that server's
        stored answer for it is empty (or unusable) and old enough: at least ``after[n]`` old after ``n`` re-reads
        without markers (counted from the last re-read that failed, when that is later), never once it was read again
        ``len(after)`` times. A file taken for a server in the last day
        isn't taken again for it. Pairs never taken come first, then the least recently taken, then the oldest answers.

        Args:
            server_ids: Servers whose answers count.
            now: The current time.
            after: How old the answer must be before each re-read (the backoff steps).
            limit: Most (file, server) pairs.

        Returns:
            ``(canonical_path, server_id)`` pairs in that order.
        """
        ids = sorted(set(server_ids))
        if not ids or limit <= 0 or not after:
            return []
        steps = " ".join("WHEN ? THEN ?" for _ in after)
        marks = ",".join("?" * len(ids))
        with self._reading() as conn:
            rows = conn.execute(
                "WITH answers AS ("
                "  SELECT file_id, origin AS server_id, MAX(fetched_at) AS fetched_at FROM evidence"
                f"  WHERE source IN (?, ?) AND origin IN ({marks})"  # noqa: S608 - placeholders only
                "  GROUP BY origin, file_id HAVING COUNT(type) = 0"
                ") "
                "SELECT a.file_id, a.server_id, f.canonical_path FROM answers a "
                "JOIN files f ON f.id = a.file_id "
                "LEFT JOIN server_marker_rereads r ON r.file_id = a.file_id AND r.server_id = a.server_id "
                "WHERE f.missing_since IS NULL AND MAX(a.fetched_at, COALESCE(r.failed_reread_at, '')) "
                f"< (CASE COALESCE(r.rereads, 0) {steps} END) "  # noqa: S608 - placeholders only
                "AND (r.taken_at IS NULL OR r.taken_at < ?) "
                "AND EXISTS (SELECT 1 FROM decisions d WHERE d.file_id = a.file_id AND d.status = ? "
                "            AND d.type IN (?, ?)) "
                "AND NOT EXISTS (SELECT 1 FROM publish_state p WHERE p.file_id = a.file_id "
                "                AND p.server_id = a.server_id AND p.markers_json != '[]') "
                "AND NOT EXISTS (SELECT 1 FROM publish_state p JOIN item_publish_state i "
                "                ON i.server_id = p.server_id AND i.item_id = p.item_id "
                "                WHERE p.file_id = a.file_id AND p.server_id = a.server_id "
                "                AND (i.markers_json != '[]' OR EXISTS (SELECT 1 FROM item_kept_types k "
                "                     WHERE k.server_id = i.server_id AND k.item_id = i.item_id))) "
                "ORDER BY r.taken_at IS NOT NULL, r.taken_at, a.fetched_at, f.canonical_path LIMIT ?",
                (
                    *_SERVER_SOURCE_VALUES,
                    *ids,
                    *(value for n, step in enumerate(after) for value in (n, (now - step).isoformat())),
                    (now - _RECHECK_TAKEN_AGAIN).isoformat(),
                    DecisionStatus.DECIDED.value,
                    MarkerType.CREDITS.value,
                    MarkerType.PREVIEW.value,
                    int(limit),
                ),
            ).fetchall()
        return [(r["canonical_path"], r["server_id"]) for r in rows]

    def mark_server_rechecks_taken(self, pairs: Iterable[tuple[str, str]]) -> None:
        """Remember that Check servers took these ``(canonical_path, server_id)`` pairs now (``server_rechecks_due``).

        After their file ran, or at once for a file no run can check (gone from disk, not in that server's library), so
        it takes its turn behind the rest. A pair whose server's answer has markers by now (the run's re-read found
        some) keeps nothing, like any answer with markers.
        """
        marks = ",".join("?" * len(SERVER_SOURCES))
        now = self._now()
        with self._tx() as conn:
            conn.executemany(
                "INSERT INTO server_marker_rereads (file_id, server_id, taken_at) "
                "SELECT f.id, ?, ? FROM files f WHERE f.canonical_path = ? AND ("
                "  SELECT COUNT(*) > 0 AND COUNT(e.type) = 0 FROM evidence e"
                f"  WHERE e.file_id = f.id AND e.origin = ? AND e.source IN ({marks})"  # noqa: S608 - placeholders only
                ") ON CONFLICT(file_id, server_id) DO UPDATE SET taken_at = excluded.taken_at",
                [(server_id, now, path, server_id, *_SERVER_SOURCE_VALUES) for path, server_id in pairs],
            )

    def server_recheck_due(self, file_id: int, server_id: str, *, now: datetime, after: Sequence[timedelta]) -> bool:
        """Whether a server's stored answer for a file is empty and due to be read again (``server_rechecks_due``).

        Args:
            file_id: The file.
            server_id: The server.
            now: The current time.
            after: The backoff steps.

        Returns:
            True when every stored row is empty and the answer (or the last failed re-read) is older than the step its
            re-reads so far reached.
        """
        marks = ",".join("?" * len(SERVER_SOURCES))
        with self._reading(snapshot=True) as conn:
            stored, typed, fetched = conn.execute(
                "SELECT COUNT(*), COUNT(type), MAX(fetched_at) FROM evidence "
                f"WHERE file_id=? AND origin=? AND source IN ({marks})",  # noqa: S608 - placeholders only
                (file_id, server_id, *_SERVER_SOURCE_VALUES),
            ).fetchone()
            row = conn.execute(
                "SELECT rereads, failed_reread_at FROM server_marker_rereads WHERE file_id=? AND server_id=?",
                (file_id, server_id),
            ).fetchone()
        rereads = int(row["rereads"]) if row else 0
        if not stored or typed or rereads >= len(after):
            return False
        answered = max(fetched, (row["failed_reread_at"] if row else None) or "")
        return datetime.fromisoformat(answered) < now - after[rereads]

    def mark_item_gone(self, server_id: str, item_id: str) -> None:
        """Take a server item that no longer exists there out of ``published_items`` until this app writes it again.

        Its row keeps what was ours on it; the status becomes ``gone`` (a new version, so the next publish of any file
        to that item writes instead of trusting its basis). Only a ``written`` row changes.
        """
        with self._tx() as conn:
            conn.execute(
                "UPDATE item_publish_state SET status='gone', version=version+1, updated_at=? "
                "WHERE server_id=? AND item_id=? AND status='written'",
                (self._now(), server_id, item_id),
            )

    def count_failed_server_reread(self, file_id: int, server_id: str) -> None:
        """Count a Check servers re-read of a stored answer that failed (an unreadable read, another cut on the item).

        The stored answer stays; the re-read moves the backoff on like one that stayed empty (``server_rechecks_due``).

        Args:
            file_id: The file.
            server_id: The server whose read failed.
        """
        now = self._now()
        with self._tx() as conn:
            conn.execute(
                "INSERT INTO server_marker_rereads (file_id, server_id, rereads, failed_reread_at) VALUES (?,?,1,?) "
                "ON CONFLICT(file_id, server_id) DO UPDATE SET rereads = rereads + 1, failed_reread_at = excluded.failed_reread_at",
                (file_id, server_id, now),
            )

    def drift_listed_at(self, server_id: str, item_ids: Iterable[str]) -> dict[str, str]:
        """When Check servers last listed each of these drifted items' files (items never listed are left out)."""
        wanted = set(item_ids)
        with self._reading() as conn:
            rows = conn.execute(
                "SELECT item_id, listed_at FROM drift_listings WHERE server_id=?", (server_id,)
            ).fetchall()
        return {r["item_id"]: r["listed_at"] for r in rows if r["item_id"] in wanted}

    def record_drift_listed(self, pairs: Iterable[tuple[str, str]]) -> None:
        """Remember that Check servers listed the files of these ``(server_id, item_id)`` drifted items now."""
        now = self._now()
        with self._tx() as conn:
            conn.executemany(
                "INSERT OR REPLACE INTO drift_listings (server_id, item_id, listed_at) VALUES (?,?,?)",
                [(server_id, item_id, now) for server_id, item_id in pairs],
            )

    def set_publish_basis(self, file_id: int, server_id: str, *, decided_hash: str, item_version: int) -> None:
        """Remember what a file's publish to a server was based on (cleared when the file changes)."""
        with self._tx() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO publish_basis (file_id, server_id, decided_hash, item_version) VALUES (?,?,?,?)",
                (file_id, server_id, decided_hash, item_version),
            )

    def clear_publish_basis(self, file_id: int, server_id: str) -> None:
        """Forget the basis after a publish attempt that didn't write, so the next run can't skip."""
        with self._tx() as conn:
            conn.execute("DELETE FROM publish_basis WHERE file_id=? AND server_id=?", (file_id, server_id))

    def get_publish_basis(self, file_id: int, server_id: str) -> tuple[str, int] | None:
        """``(decided_hash, item_version)`` of the file's last publish to the server, or None."""
        with self._reading() as conn:
            r = conn.execute(
                "SELECT decided_hash, item_version FROM publish_basis WHERE file_id=? AND server_id=?",
                (file_id, server_id),
            ).fetchone()
        return (r["decided_hash"], int(r["item_version"])) if r else None

    def record_source_usage(
        self, source_id: str, *, day: str, used: int | None, limit: int | None, remaining: int | None
    ) -> None:
        """Persist today's usage for a rate-limited source (shown in Settings)."""
        with self._tx() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO source_usage (source, day, used, limit_, remaining, updated_at) VALUES (?,?,?,?,?,?)",
                (source_id, day, used, limit, remaining, self._now()),
            )

    def source_usage(self, source_id: str, day: str) -> dict | None:
        """Usage for a source on a UTC day (YYYY-MM-DD)."""
        with self._reading() as conn:
            r = conn.execute("SELECT * FROM source_usage WHERE source=? AND day=?", (source_id, day)).fetchone()
        return {"used": r["used"], "limit": r["limit_"], "remaining": r["remaining"]} if r else None

    @staticmethod
    def _series_has_answers(conn: sqlite3.Connection, source: Source, show_folder: str) -> bool:
        """Whether any file under the show's folder has a stored answer from ``source`` with a marker in it (answers
        stored before ``series_lookups`` existed, or by a sibling folder's lookups, count too)."""
        folder = show_folder.rstrip("/")
        if not folder:
            return False
        # Every path under "<folder>/" sorts between "<folder>/" and "<folder>0" ("0" follows "/"): a range the
        # canonical_path index answers, unlike a LIKE prefix.
        row = conn.execute(
            "SELECT 1 FROM files f JOIN evidence e ON e.file_id = f.id "
            "WHERE f.canonical_path >= ? AND f.canonical_path < ? AND e.source = ? AND e.origin = '' "
            "AND e.type IS NOT NULL LIMIT 1",
            (f"{folder}/", f"{folder}0", source.value),
        ).fetchone()
        return row is not None

    def record_series_lookup(
        self,
        source: Source,
        series_key: str,
        episode: str,
        *,
        found: bool,
        misses: int,
        pause: timedelta,
        show_folder: str = "",
    ) -> datetime | None:
        """Remember an online source's answer for one episode of a series, and pause the series when it has none.

        The episode's older answer is replaced. An answer with something in it ends any pause. A "no entry" starts a
        pause once ``misses`` episodes answered "no entry" since the last pause ended (or ever, before the first),
        while no episode of the series has an answer: none recorded here, and none stored for any file under
        ``show_folder``. A "no entry" during a pause (a forced run's) doesn't extend it.

        Args:
            source: The online source.
            series_key: The series id the lookup was sent with, e.g. ``tmdb:12345``.
            episode: The episode, e.g. ``S01E02``.
            found: Whether the source had anything for it.
            misses: Episodes with "no entry" that start a pause.
            pause: How long a pause lasts.
            show_folder: The show's folder ("" skips the check of its files' stored answers).

        Returns:
            The end of the pause this answer started, else None.
        """
        now = self._clock()
        with self._tx() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO series_lookups (source, series_key, episode, found, answered_at) "
                "VALUES (?,?,?,?,?)",
                (source.value, series_key, episode, int(found), now.isoformat()),
            )
            if found:
                conn.execute("DELETE FROM series_pauses WHERE source=? AND series_key=?", (source.value, series_key))
                return None
            paused = conn.execute(
                "SELECT paused_at FROM series_pauses WHERE source=? AND series_key=?", (source.value, series_key)
            ).fetchone()
            counted_from = ""
            if paused is not None:
                last_end = datetime.fromisoformat(paused["paused_at"]) + pause
                if last_end > now:
                    return None
                counted_from = last_end.isoformat()
            r = conn.execute(
                "SELECT MAX(found) AS any_found, SUM(found = 0 AND answered_at >= ?) AS missed "
                "FROM series_lookups WHERE source=? AND series_key=?",
                (counted_from, source.value, series_key),
            ).fetchone()
            if r["any_found"] or (r["missed"] or 0) < misses or self._series_has_answers(conn, source, show_folder):
                return None
            conn.execute(
                "INSERT OR REPLACE INTO series_pauses (source, series_key, paused_at) VALUES (?,?,?)",
                (source.value, series_key, now.isoformat()),
            )
        return now + pause

    def series_lookups_paused_until(
        self, source: Source, series_key: str, *, pause: timedelta, show_folder: str = ""
    ) -> datetime | None:
        """Until when a source isn't asked about a series it has no entries for (``record_series_lookup``).

        A pause lasts ``pause`` from when it started, and ends early once any file under ``show_folder`` has a stored
        answer from the source with a marker in it.

        Args:
            source: The online source.
            series_key: The series id the lookups were sent with.
            pause: How long a pause lasts.
            show_folder: The show's folder ("" skips the check of its files' stored answers).

        Returns:
            The end of the pause, or None when the series may be asked now.
        """
        with self._reading(snapshot=True) as conn:
            paused = conn.execute(
                "SELECT paused_at FROM series_pauses WHERE source=? AND series_key=?", (source.value, series_key)
            ).fetchone()
            if paused is None:
                return None
            until = datetime.fromisoformat(paused["paused_at"]) + pause
            if until <= self._clock() or self._series_has_answers(conn, source, show_folder):
                return None
        return until

    def _count(self, table: str) -> int:
        with self._reading() as conn:
            return int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])

    @staticmethod
    def markers_hash(markers: Iterable[Marker]) -> str:
        """Stable hash of what a server should show (type + times only)."""
        payload = sorted((m.type.value, m.start_ms, m.end_ms) for m in markers)
        return hashlib.sha1(json.dumps(payload).encode(), usedforsecurity=False).hexdigest()


RESTORE_PENDING_SUFFIX = ".restore-pending"
PRE_RESTORE_SUFFIX = ".pre-restore.bak"


def backup_database(db_path: str, dest_path: str) -> None:
    """Copy a database to ``dest_path`` as one consistent snapshot, whatever is still in its WAL.

    Uses its own connection, so it never waits on the store's lock. The copy is written beside ``dest_path`` and
    renamed into place, so a failure leaves no half-written file there.

    Args:
        db_path: The database to copy; it must exist.
        dest_path: Where the copy goes.

    Raises:
        OSError: The copy couldn't be written or renamed.
        sqlite3.Error: The database couldn't be read.
    """
    partial = dest_path + ".partial"
    source = sqlite3.connect(db_path, timeout=30)
    try:
        target = sqlite3.connect(partial)
        try:
            source.backup(target)
        finally:
            target.close()
        os.replace(partial, dest_path)
    finally:
        source.close()
        if os.path.exists(partial):
            os.remove(partial)


def apply_pending_restore(db_path: str) -> bool:
    """Swap in a restored database left beside ``db_path``, keeping the live one as a snapshot.

    Run before the store opens: nothing holds the file then, so the swap can't race a job or a read connection.

    Args:
        db_path: The live ``markers.db`` path.

    Returns:
        True when the restored database went in. False when none was waiting, or when the snapshot of the live one
        failed (the live database and the waiting file stay, and the next start tries again).
    """
    pending = db_path + RESTORE_PENDING_SUFFIX
    if not os.path.exists(pending):
        return False
    try:
        if os.path.exists(db_path):
            backup_database(db_path, db_path + PRE_RESTORE_SUFFIX)
    except (OSError, sqlite3.Error) as exc:
        logger.error("Couldn't put the restored markers.db in place; the current one stays: {}", exc)
        return False
    # The live WAL and SHM belong to the database being replaced. They move aside first and go only once the swap
    # worked, so a failed swap leaves the live database whole.
    aside = [(db_path + s, f"{db_path}.pre-restore{s}") for s in ("-wal", "-shm") if os.path.exists(db_path + s)]
    try:
        for source, target in aside:
            os.replace(source, target)
        os.replace(pending, db_path)
    except OSError as exc:
        logger.error("Couldn't put the restored markers.db in place; the current one stays: {}", exc)
        for source, target in aside:
            if os.path.exists(target):
                os.replace(target, source)
        return False
    for _source, target in aside:
        os.remove(target)
    logger.info("Restored markers.db from a backup; the previous one is kept as {}", PRE_RESTORE_SUFFIX.lstrip("."))
    return True


_store: MarkerStore | None = None
_store_lock = threading.Lock()


def get_marker_store(config_dir: str | None = None) -> MarkerStore:
    """Process-wide store at ``<CONFIG_DIR>/markers.db``.

    Raises:
        MarkerStoreUnavailable: The database was made by a newer version, or is damaged.
    """
    global _store
    with _store_lock:
        if _store is None:
            base = config_dir or os.environ.get("CONFIG_DIR", "/config")
            db_path = os.path.join(base, "markers.db")
            apply_pending_restore(db_path)
            try:
                _store = MarkerStore(db_path)
            except sqlite3.DatabaseError as exc:
                # Only these two say the file itself is bad; a lock or a full disk passes.
                if not getattr(exc, "sqlite_errorname", "").startswith(("SQLITE_CORRUPT", "SQLITE_NOTADB")):
                    raise
                copy = _upgrade_copy(db_path)
                hint = f" {os.path.basename(copy)} is the copy made before an upgrade." if copy else ""
                raise MarkerStoreUnavailable(
                    f"markers.db is damaged ({exc}). Stop the app and put a backup back as markers.db.{hint}"
                ) from exc
        return _store


def reset_marker_store() -> None:
    """Close and forget the singleton (tests)."""
    global _store
    with _store_lock:
        if _store is not None:
            _store.close()
        _store = None
