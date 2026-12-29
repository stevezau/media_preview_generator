"""Jobs saved to and read from jobs.db."""

import json
import os
import sqlite3
import threading

from loguru import logger

from ..job_kinds import (
    JOB_KIND_PREVIEWS,
)
from ..sqlite_maintenance import add_missing_columns, ensure_incremental_autovacuum, reclaim_space
from .job_models import Job

# The row of ``totals`` that adds up what removed preview jobs made.
_REMOVED_JOBS_PREVIEWS = "removed_jobs_previews"


class JobStorage:
    """SQLite-backed persistence for jobs.

    One table, one connection (gunicorn runs a single worker, so no
    multi-process write contention). Free-form data — JobProgress, the
    per-job config dict, the publishers list — lives in JSON-text columns
    so adding a field inside any of those structures is a no-op at the
    schema level, and schema drift on those fields can't wipe history.
    """

    # Columns added after the table's first release.
    _ADDED_COLUMNS = {
        "parent_schedule_id": "TEXT NOT NULL DEFAULT ''",
        "kind": "TEXT NOT NULL DEFAULT 'previews'",
    }

    _SCHEMA_SQL = (
        """
        CREATE TABLE IF NOT EXISTS jobs (
            id                  TEXT PRIMARY KEY,
            status              TEXT NOT NULL,
            created_at          TEXT NOT NULL,
            started_at          TEXT,
            completed_at        TEXT,
            library_id          TEXT,
            library_name        TEXT,
            server_id           TEXT,
            server_name         TEXT,
            server_type         TEXT,
            priority            INTEGER NOT NULL DEFAULT 2,
            paused              INTEGER NOT NULL DEFAULT 0,
            error               TEXT,
            progress_json       TEXT NOT NULL DEFAULT '{}',
            config_json         TEXT NOT NULL DEFAULT '{}',
            publishers_json     TEXT NOT NULL DEFAULT '[]',
            parent_schedule_id  TEXT NOT NULL DEFAULT '',
            kind                TEXT NOT NULL DEFAULT 'previews'
        );
        """,
        # Counts that outlive the jobs they came from.
        "CREATE TABLE IF NOT EXISTS totals (name TEXT PRIMARY KEY, value INTEGER NOT NULL);",
        "CREATE INDEX IF NOT EXISTS idx_jobs_status ON jobs(status);",
        "CREATE INDEX IF NOT EXISTS idx_jobs_created_at ON jobs(created_at);",
    )

    def __init__(self, db_path: str):
        self.db_path = db_path
        parent = os.path.dirname(db_path) or "."
        os.makedirs(parent, exist_ok=True)
        # check_same_thread=False so worker threads can persist progress
        # without going through the main thread; isolation_level=None puts
        # us in autocommit mode (we want every UPSERT durable immediately).
        # 30 s busy timeout, as the other stores use: a start must wait out another connection's write.
        self._conn = sqlite3.connect(db_path, timeout=30, check_same_thread=False, isolation_level=None)
        self._lock = threading.RLock()
        # Ids of rows the last all_jobs() couldn't decode. Their rows and files are left alone.
        self.unreadable_ids: set[str] = set()
        try:
            self._conn.row_factory = sqlite3.Row
            # WAL: concurrent reads + a single writer with no fsync stalls on
            # every commit. Safe with one gunicorn worker (project default).
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute("PRAGMA synchronous=NORMAL")
            for stmt in self._SCHEMA_SQL:
                self._conn.execute(stmt)
            self._migrate_schema()
            ensure_incremental_autovacuum(self._conn, "Jobs DB")
        except BaseException:
            self._conn.close()
            raise

    def reclaim_space(self) -> None:
        """Shrink the file after bulk deletes, serialised with every other use of the shared connection."""
        with self._lock:
            reclaim_space(self._conn, "Jobs DB")

    def _migrate_schema(self) -> None:
        """Add the columns an older jobs.db lacks, and the index on one of them.

        Raises:
            sqlite3.Error: The database couldn't be changed (locked, full or read-only).
        """
        with self._lock:
            add_missing_columns(self._conn, "jobs", self._ADDED_COLUMNS)
            self._conn.execute("CREATE INDEX IF NOT EXISTS idx_jobs_parent_schedule_id ON jobs(parent_schedule_id)")

    def upsert(self, job: "Job") -> None:
        d = job.to_dict()
        with self._lock:
            self._conn.execute(
                """
                INSERT INTO jobs (id, status, created_at, started_at, completed_at,
                                  library_id, library_name, server_id, server_name, server_type,
                                  priority, paused, error,
                                  progress_json, config_json, publishers_json,
                                  parent_schedule_id, kind)
                VALUES (?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)
                ON CONFLICT(id) DO UPDATE SET
                    status=excluded.status,
                    started_at=excluded.started_at,
                    completed_at=excluded.completed_at,
                    library_id=excluded.library_id,
                    library_name=excluded.library_name,
                    server_id=excluded.server_id,
                    server_name=excluded.server_name,
                    server_type=excluded.server_type,
                    priority=excluded.priority,
                    paused=excluded.paused,
                    error=excluded.error,
                    progress_json=excluded.progress_json,
                    config_json=excluded.config_json,
                    publishers_json=excluded.publishers_json,
                    parent_schedule_id=excluded.parent_schedule_id,
                    kind=excluded.kind
                """,
                (
                    d["id"],
                    d["status"],
                    d["created_at"],
                    d["started_at"],
                    d["completed_at"],
                    d["library_id"],
                    d["library_name"],
                    d["server_id"],
                    d["server_name"],
                    d["server_type"],
                    int(d["priority"]),
                    1 if d["paused"] else 0,
                    d["error"],
                    json.dumps(job.progress.to_dict()),
                    json.dumps(d["config"]),
                    json.dumps(d["publishers"]),
                    d.get("parent_schedule_id") or "",
                    d.get("kind") or JOB_KIND_PREVIEWS,
                ),
            )

    def delete(self, job_id: str, previews_made: int = 0) -> None:
        """Delete a job and keep its previews in the total, both or neither.

        Args:
            job_id: The job.
            previews_made: How many files it made previews for.
        """
        with self._lock, self._conn:  # the connection commits, or rolls back on an error
            self._conn.execute("BEGIN IMMEDIATE")
            removed = self._conn.execute("DELETE FROM jobs WHERE id = ?", (job_id,)).rowcount
            if removed and previews_made:
                self._conn.execute(
                    "INSERT INTO totals (name, value) VALUES (?, ?) "
                    "ON CONFLICT(name) DO UPDATE SET value = value + excluded.value",
                    (_REMOVED_JOBS_PREVIEWS, previews_made),
                )

    def removed_jobs_previews(self) -> int:
        """How many files the jobs deleted so far made previews for."""
        with self._lock:
            row = self._conn.execute("SELECT value FROM totals WHERE name = ?", (_REMOVED_JOBS_PREVIEWS,)).fetchone()
        return int(row["value"]) if row else 0

    def references_file_input(self, reference: str) -> bool:
        """Keep inputs used by durable records even if an earlier deletion failed."""
        with self._lock:
            return (
                self._conn.execute(
                    "SELECT 1 FROM jobs WHERE json_extract(config_json, '$.file_paths_ref') = ? LIMIT 1",
                    (reference,),
                ).fetchone()
                is not None
            )

    def all_jobs(self) -> list["Job"]:
        """Every job that can be read, oldest first; the ids of the others are left in ``unreadable_ids``."""
        with self._lock:
            rows = self._conn.execute("SELECT * FROM jobs ORDER BY created_at ASC").fetchall()
        jobs: list[Job] = []
        self.unreadable_ids = set()
        for row in rows:
            try:
                jobs.append(self._row_to_job(row))
            except (TypeError, ValueError, KeyError) as exc:
                self.unreadable_ids.add(row["id"])
                logger.warning(
                    "Couldn't read saved job {}: {}: {}. It is not shown, and it is left in {}.",
                    row["id"],
                    type(exc).__name__,
                    exc,
                    self.db_path,
                )
        return jobs

    def row_count(self) -> int:
        with self._lock:
            row = self._conn.execute("SELECT COUNT(*) AS c FROM jobs").fetchone()
        return int(row["c"]) if row else 0

    def close(self) -> None:
        with self._lock:
            try:
                self._conn.close()
            except sqlite3.Error:
                pass

    @staticmethod
    def _row_to_job(row) -> "Job":
        def _safe_json(blob, fallback):
            """Parse JSON blob, falling back to ``fallback`` on parse error
            OR when the parsed value's type doesn't match the fallback's
            type. Without the type guard a row with e.g. progress_json='[]'
            (list) would deserialize to a list and trip Job.to_dict() later
            because JobProgress.to_dict() only works on dicts.
            """
            if not blob:
                return fallback
            try:
                parsed = json.loads(blob)
            except (json.JSONDecodeError, TypeError):
                return fallback
            if not isinstance(parsed, type(fallback)):
                return fallback
            return parsed

        # parent_schedule_id was added post-launch via _migrate_schema;
        # row.keys() may not include it on a fresh-built dataclass row
        # in tests, so guard the access.
        _psi = ""
        try:
            _psi = row["parent_schedule_id"] or ""
        except (IndexError, KeyError):
            pass
        # What limits the job to its files and server: without it, the job would run as a scan of everything.
        config = json.loads(row["config_json"] or "{}")
        if not isinstance(config, dict):
            raise ValueError("its saved config isn't an object")
        _kind = JOB_KIND_PREVIEWS
        try:
            _kind = row["kind"] or JOB_KIND_PREVIEWS
        except (IndexError, KeyError):
            pass
        return Job(
            id=row["id"],
            status=row["status"],
            created_at=row["created_at"],
            started_at=row["started_at"],
            completed_at=row["completed_at"],
            library_id=row["library_id"],
            library_name=row["library_name"] or "",
            server_id=row["server_id"],
            server_name=row["server_name"],
            server_type=row["server_type"],
            priority=row["priority"],
            paused=bool(row["paused"]),
            error=row["error"],
            progress=_safe_json(row["progress_json"], {}),
            config=config,
            publishers=_safe_json(row["publishers_json"], []),
            parent_schedule_id=_psi,
            kind=_kind,
        )


def chapter_artifact_statuses(servers: list[dict] | None) -> set[str]:
    """Collect the chapter artifact statuses a file row's servers reported.

    Args:
        servers: The row's per-server attribution list.

    Returns:
        Statuses such as ``failed``, ``waiting`` or ``skipped``; empty when no server reported chapters.
    """
    statuses: set[str] = set()
    for server in servers or []:
        artifacts = server.get("artifacts") if isinstance(server, dict) else None
        chapters = artifacts.get("chapters") if isinstance(artifacts, dict) else None
        status = chapters.get("status") if isinstance(chapters, dict) else None
        if isinstance(status, str):
            statuses.add(status)
    return statuses
