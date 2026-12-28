"""The tables of ``markers.db``, its version steps, and the copies and restore of the file."""

from __future__ import annotations

import glob
import os
import sqlite3

from loguru import logger

from ..sqlite_maintenance import open_readonly

SCHEMA_VERSION = 4


IDENTITY_FAILURE_TABLES = (
    "member_probe_failures",
    "member_fingerprint_failures",
    "credits_text_timeouts",
    "end_picture_failures",
)


# Tables keyed by two files (a matched pair), cleared for either.
PAIR_TABLES = ("season_pair_runs", "season_end_pictures")


def read_meta(conn: sqlite3.Connection, key: str) -> str | None:
    """The ``meta`` value stored under ``key``, None when there is none."""
    row = conn.execute("SELECT value FROM meta WHERE key=?", (key,)).fetchone()
    return row["value"] if row else None


def write_meta(conn: sqlite3.Connection, key: str, value: int) -> None:
    conn.execute(
        "INSERT INTO meta(key, value) VALUES (?, ?) ON CONFLICT(key) DO UPDATE SET value=excluded.value",
        (key, str(value)),
    )


def _identity_failures_table(table: str) -> str:
    """The CREATE TABLE statement of one of the ``IDENTITY_FAILURE_TABLES``.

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


def recorded_schema_version(conn: sqlite3.Connection) -> int:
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
    stored = read_meta(conn, "schema_version")
    return SCHEMA_VERSION if stored is None else int(stored)


SCHEMA = (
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
    """CREATE TABLE IF NOT EXISTS publish_state (
        file_id INTEGER NOT NULL REFERENCES files(id) ON DELETE CASCADE,
        server_id TEXT NOT NULL,
        item_id TEXT,
        markers_json TEXT NOT NULL DEFAULT '[]',
        status TEXT NOT NULL,
        message TEXT NOT NULL DEFAULT '',
        updated_at TEXT NOT NULL,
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
    # ``[]``: none decided) and the sources that decided them, the replaced file's length and when it was last stored.
    # A new identity clears the file's decisions; the carry-over (``carry_over``) reads this instead. Migration 3
    # creates it for a markers.db from before it.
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
    *(_identity_failures_table(table) for table in IDENTITY_FAILURE_TABLES),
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


# Ordered migrations: MIGRATIONS[v] holds the statements that take an existing database from schema version v to
# v+1. Only a change an older build can't live with takes a version: it refuses the newer database. A plain new column
# goes in ADDED_COLUMNS instead, and a new table only in SCHEMA.
# Policy for a version: markers.db is always copied before the bump (``StoreBase._backup_before_migrating``), and a step
# keeps every row and column a ``:dev`` user still needs: earlier versions are never folded away just because no release
# wrote them.
MIGRATIONS: dict[int, tuple[str, ...]] = {
    1: (
        "ALTER TABLE markers ADD COLUMN locked_at TEXT",
        "ALTER TABLE decisions ADD COLUMN decided_by TEXT NOT NULL DEFAULT '[]'",
    ),
    2: ("ALTER TABLE files ADD COLUMN missing_since TEXT",),
    # A type's answer is a list of spans: ``markers`` is keyed by start too, ``replaced_decisions`` keeps its spans as
    # JSON. SQLite can't change a primary key in place, so both tables are rebuilt and their rows (locks included) are
    # copied. ``replaced_decisions`` joined schema 3 without a version bump, through ``SCHEMA`` (which runs after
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


# Columns added to a table after it shipped, as ``(table, column, declaration)``. `SCHEMA` is CREATE TABLE IF NOT
# EXISTS only, so an existing database gains them on open; an older build ignores them.
ADDED_COLUMNS: tuple[tuple[str, str, str], ...] = (
    ("files", "original_title", "TEXT"),
    ("season_end_pictures", "card_ends", "TEXT"),
    ("theintrodb_shares", "episode_tvdb", "TEXT"),
    ("theintrodb_shares", "mapping", "TEXT"),
    ("theintrodb_shares", "tidb_tvdb", "TEXT"),
    ("theintrodb_shares", "tidb_season", "INTEGER"),
    ("theintrodb_shares", "tidb_episode", "INTEGER"),
    ("decisions", "told_by_others", "INTEGER NOT NULL DEFAULT 0"),
    ("decisions", "answers", "TEXT NOT NULL DEFAULT '[]'"),
    # What the reason says, for code to ask (``decision_rules``); NULL rule: a row from a build before these.
    ("decisions", "rule", "TEXT"),
    ("decisions", "notes", "TEXT NOT NULL DEFAULT '[]'"),
    ("decisions", "shortening_servers", "TEXT NOT NULL DEFAULT '[]'"),
    ("evidence", "state", "TEXT"),
    # The steps a detector's answer went through (``changes.Step``), separated by commas; NULL: saved before they were.
    ("detector_runs", "steps", "TEXT"),
)


def backup_suffix(version: int | str) -> str:
    """The suffix of the copy made of markers.db before it is upgraded to schema ``version``."""
    return f".pre-v{version}.bak"


class MarkerStoreUnavailable(RuntimeError):
    """markers.db can't be opened (made by a newer version, or damaged). The message says what to do."""


def upgrade_copy(db_path: str) -> str | None:
    """The copy made before an upgrade that this build can open, the highest schema first; None when there is none."""
    openable: list[tuple[int, str]] = []
    for path in glob.glob(glob.escape(db_path) + backup_suffix("*")):
        try:
            # immutable: a copy nothing writes is read without creating -wal or -shm files beside it.
            conn = open_readonly(path, immutable=True)
            conn.row_factory = sqlite3.Row
            try:
                version = recorded_schema_version(conn)
            finally:
                conn.close()
        except (sqlite3.Error, ValueError):
            continue
        if version <= SCHEMA_VERSION:
            openable.append((version, path))
    return max(openable)[1] if openable else None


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
    kept = ""
    try:
        if os.path.exists(db_path):
            backup_database(db_path, db_path + PRE_RESTORE_SUFFIX)
            kept = f"; the previous one is kept as {os.path.basename(db_path + PRE_RESTORE_SUFFIX)}"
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
    logger.info("Restored markers.db from a backup{}", kept)
    return True
