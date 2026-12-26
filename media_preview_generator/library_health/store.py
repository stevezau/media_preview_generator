"""SQLite store for the latest health check result per server."""

from __future__ import annotations

import json
import os
import sqlite3
import threading
import time
from collections.abc import Iterable, Iterator
from contextlib import contextmanager

from loguru import logger

from ..sqlite_maintenance import ensure_incremental_autovacuum, reclaim_space, set_aside_if_corrupt
from ..utils import get_config_dir
from .markers_db import nfc_path
from .models import Feature, ServerResult, TodoFile, known_value

_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS servers (server_id TEXT PRIMARY KEY, json TEXT NOT NULL, checked_at REAL NOT NULL)",
    """CREATE TABLE IF NOT EXISTS todo (
        server_id TEXT NOT NULL,
        library_id TEXT NOT NULL,
        feature TEXT NOT NULL,
        path TEXT NOT NULL,
        title TEXT NOT NULL,
        item_id TEXT NOT NULL,
        not_showing INTEGER NOT NULL)""",
    "CREATE INDEX IF NOT EXISTS idx_todo_lookup ON todo(server_id, library_id, feature, path)",
    # Review & fix finds and clears the "not showing" rows by item; without this each one scanned every
    # to-do row, and clearing 1,661 items among 225,000 rows held the store lock for many minutes.
    "CREATE INDEX IF NOT EXISTS idx_todo_not_showing ON todo(server_id, not_showing, item_id)",
    # Files a feature failed on in a way no retry fixes; kept apart from ``todo`` because a check replaces that.
    """CREATE TABLE IF NOT EXISTS permanent_failures (
        feature TEXT NOT NULL,
        path TEXT NOT NULL,
        size INTEGER NOT NULL,
        mtime_ns INTEGER NOT NULL,
        reason TEXT NOT NULL,
        recorded_at REAL NOT NULL,
        PRIMARY KEY (feature, path))""",
)

_MAX_LIMIT = 500


def _escape_like(text: str) -> str:
    return text.replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _fold(text: str) -> str:
    """The form search compares in: SQLite's LOWER only lowers ASCII, and accents come composed or decomposed."""
    return nfc_path(text).casefold()


class HealthStore:
    """Holds one row per server plus its to-do files.

    One shared connection (``check_same_thread=False``) guarded by a lock, so the background runner and
    Flask request threads can call it at once.
    """

    def __init__(self, db_path: str) -> None:
        """Open (creating if needed) the database at ``db_path``."""
        self._lock = threading.Lock()
        set_aside_if_corrupt(db_path, "Library Health DB")
        self._conn = sqlite3.connect(db_path, check_same_thread=False, timeout=10)
        self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.create_function("fold", 1, _fold, deterministic=True)
        ensure_incremental_autovacuum(self._conn, "Library Health DB")
        with self._lock, self._conn:
            for statement in _SCHEMA:
                self._conn.execute(statement)
            # A job clears a failure after every file that works and nearly none has a record, so those calls check
            # this copy under their own lock: never a database write, and never a wait behind a check's long writes.
            self._failure_keys = {
                (r[0], r[1]) for r in self._conn.execute("SELECT feature, path FROM permanent_failures")
            }
        self._failure_lock = threading.Lock()
        self._unreadable_rows: set[str] = set()  # server ids whose stored row has been warned about

    @contextmanager
    def _locked(self) -> Iterator[sqlite3.Connection]:
        with self._lock:
            yield self._conn

    def replace_server(self, result: ServerResult) -> None:
        """Swap in a server's new result (summary and to-do files) in one transaction."""
        with self._locked() as conn, conn:
            conn.execute("DELETE FROM todo WHERE server_id = ?", (result.server_id,))
            conn.execute("DELETE FROM servers WHERE server_id = ?", (result.server_id,))
            conn.execute(
                "INSERT INTO servers (server_id, json, checked_at) VALUES (?, ?, ?)",
                (result.server_id, json.dumps(result.to_dict()), result.checked_at),
            )
            conn.executemany(
                "INSERT INTO todo (server_id, library_id, feature, path, title, item_id, not_showing) "
                "VALUES (?, ?, ?, ?, ?, ?, ?)",
                [
                    (
                        result.server_id,
                        entry.library_id,
                        entry.feature.value,
                        entry.path,
                        entry.title,
                        entry.item_id,
                        int(entry.not_showing),
                    )
                    for entry in result.todo
                ],
            )
        # Each replace deletes and reinserts every to-do row; without this the file and its WAL only ever grow.
        with self._locked() as conn:
            reclaim_space(conn, "Library Health DB")

    def remove_missing_servers(self, keep_ids: set[str]) -> None:
        """Forget servers that are no longer configured."""
        with self._locked() as conn, conn:
            stored = [row[0] for row in conn.execute("SELECT server_id FROM servers")]
            for server_id in stored:
                if server_id not in keep_ids:
                    conn.execute("DELETE FROM todo WHERE server_id = ?", (server_id,))
                    conn.execute("DELETE FROM servers WHERE server_id = ?", (server_id,))

    def remove_not_showing(self, server_id: str, item_ids: list[str]) -> None:
        """Drop the "not showing" rows of the given items and lower the stored counts to match."""
        with self._locked() as conn, conn:
            conn.executemany(
                "DELETE FROM todo WHERE server_id = ? AND not_showing = 1 AND item_id = ?",
                [(server_id, item_id) for item_id in item_ids],
            )
            row = conn.execute("SELECT json FROM servers WHERE server_id = ?", (server_id,)).fetchone()
            if row is None:
                return
            remaining = dict(
                conn.execute(
                    "SELECT library_id, COUNT(*) FROM todo WHERE server_id = ? AND not_showing = 1 AND feature = ? "
                    "GROUP BY library_id",
                    (server_id, Feature.PREVIEWS.value),
                ).fetchall()
            )
            data = json.loads(row[0])
            for library in data["libraries"]:
                cell = library["cells"].get(Feature.PREVIEWS.value)
                if cell is not None:
                    cell["not_showing"] = remaining.get(library["library_id"], 0)
            conn.execute("UPDATE servers SET json = ? WHERE server_id = ?", (json.dumps(data), server_id))

    def record_failure(self, feature: Feature, path: str, size: int, mtime_ns: int, reason: str) -> None:
        """Remember that ``feature`` can't be done for this file as it is now (its size and mtime)."""
        with self._locked() as conn, conn:
            conn.execute(
                "INSERT OR REPLACE INTO permanent_failures (feature, path, size, mtime_ns, reason, recorded_at) "
                "VALUES (?, ?, ?, ?, ?, ?)",
                (feature.value, path, size, mtime_ns, reason, time.time()),
            )
            with self._failure_lock:
                self._failure_keys.add((feature.value, path))

    def clear_failure(self, feature: Feature, path: str) -> None:
        """Forget a recorded failure, as when the feature has since worked for the file."""
        key = (feature.value, path)
        with self._failure_lock:
            if key not in self._failure_keys:
                return
        with self._locked() as conn, conn:
            conn.execute("DELETE FROM permanent_failures WHERE feature = ? AND path = ?", key)
            with self._failure_lock:
                self._failure_keys.discard(key)

    def remove_stale_failures(self, records: Iterable[tuple[Feature, str, int, int]]) -> None:
        """Delete ``(feature, path, size, mtime_ns)`` records whose file is gone or has changed.

        A record a job has since written again, with another size or mtime, stays.
        """
        with self._locked() as conn, conn:
            for feature, path, size, mtime_ns in records:
                deleted = conn.execute(
                    "DELETE FROM permanent_failures WHERE feature = ? AND path = ? AND size = ? AND mtime_ns = ?",
                    (feature.value, path, size, mtime_ns),
                ).rowcount
                if deleted:
                    with self._failure_lock:
                        self._failure_keys.discard((feature.value, path))

    def failures(self) -> dict[tuple[Feature, str], tuple[int, int]]:
        """Every recorded failure as ``(feature, path) -> (size, mtime_ns)``."""
        with self._locked() as conn:
            rows = conn.execute("SELECT feature, path, size, mtime_ns FROM permanent_failures").fetchall()
        records = ((known_value(Feature, r[0]), r[1], (r[2], r[3])) for r in rows)
        return {(feature, path): seen for feature, path, seen in records if feature is not None}

    def load(self) -> list[ServerResult]:
        """All stored servers, oldest-inserted first; their ``todo`` lists are left empty.

        A row that can't be read is left out, so the next check writes it again.
        """
        with self._locked() as conn:
            rows = conn.execute("SELECT server_id, json FROM servers ORDER BY rowid").fetchall()
        results = []
        for server_id, text in rows:
            try:
                results.append(ServerResult.from_dict(json.loads(text)))
            except (AttributeError, KeyError, TypeError, ValueError) as exc:
                if server_id not in self._unreadable_rows:
                    self._unreadable_rows.add(server_id)
                    logger.warning(
                        "Library Health: leaving out the saved result of server {}, which can't be read ({}: {}). "
                        "The next check replaces it.",
                        server_id,
                        type(exc).__name__,
                        exc,
                    )
        return results

    def list_todo(
        self,
        server_id: str,
        library_id: str,
        feature: Feature,
        *,
        q: str = "",
        offset: int = 0,
        limit: int = 100,
        not_showing: bool = False,
    ) -> tuple[int, list[TodoFile]]:
        """One page of a library's to-do files for a feature.

        Args:
            server_id: Server to look in.
            library_id: Library to look in.
            feature: Feature the files are missing.
            q: Case-insensitive substring to match against the path.
            offset: Rows to skip.
            limit: Page size, clamped to 1..500.
            not_showing: List the Plex "BIF exists but not showing" files instead of the plain to-do ones.

        Returns:
            (total matching, the page of files ordered by path).
        """
        limit = max(1, min(limit, _MAX_LIMIT))
        offset = max(offset, 0)
        where = "server_id = ? AND library_id = ? AND feature = ? AND not_showing = ?"
        params: list[object] = [server_id, library_id, feature.value, int(not_showing)]
        if q:
            where += " AND fold(path) LIKE ? ESCAPE '\\'"
            params.append(f"%{_escape_like(_fold(q))}%")
        with self._locked() as conn:
            total = conn.execute(f"SELECT COUNT(*) FROM todo WHERE {where}", params).fetchone()[0]
            rows = conn.execute(
                f"SELECT feature, path, title, item_id, not_showing, library_id FROM todo WHERE {where} "
                "ORDER BY path LIMIT ? OFFSET ?",
                [*params, limit, offset],
            ).fetchall()
        return total, [TodoFile(Feature(r[0]), r[1], r[2], r[3], bool(r[4]), r[5]) for r in rows]

    def todo_for(self, server_id: str, library_id: str, feature: Feature) -> list[TodoFile]:
        """Every stored to-do row (including "not showing" ones) of one library and feature."""
        with self._locked() as conn:
            rows = conn.execute(
                "SELECT feature, path, title, item_id, not_showing, library_id FROM todo "
                "WHERE server_id = ? AND library_id = ? AND feature = ?",
                (server_id, library_id, feature.value),
            ).fetchall()
        return [TodoFile(Feature(r[0]), r[1], r[2], r[3], bool(r[4]), r[5]) for r in rows]

    def reread_items(self, server_id: str) -> list[tuple[str, str]]:
        """Distinct (item_id, library_id) pairs whose preview exists but isn't showing."""
        with self._locked() as conn:
            rows = conn.execute(
                "SELECT DISTINCT item_id, library_id FROM todo WHERE server_id = ? AND not_showing = 1 "
                "AND item_id != '' ORDER BY library_id, item_id",
                (server_id,),
            ).fetchall()
        return [(r[0], r[1]) for r in rows]

    def reread_paths(self, server_id: str) -> dict[str, list[str]]:
        """Item id -> the paths of its files whose preview exists but isn't showing."""
        with self._locked() as conn:
            rows = conn.execute(
                "SELECT DISTINCT item_id, path FROM todo WHERE server_id = ? AND not_showing = 1 AND item_id != '' "
                "ORDER BY item_id, path",
                (server_id,),
            ).fetchall()
        paths: dict[str, list[str]] = {}
        for item_id, path in rows:
            paths.setdefault(item_id, []).append(path)
        return paths


_default: HealthStore | None = None
_default_lock = threading.Lock()


def reset_health_store() -> None:
    """Close and forget the process-wide store (tests and the test reset route)."""
    global _default
    with _default_lock:
        if _default is not None:
            _default._conn.close()
            _default = None


def default_store() -> HealthStore:
    """The process-wide store at ``<CONFIG_DIR>/library_health.db``, opened on first use."""
    global _default
    with _default_lock:
        if _default is None:
            _default = HealthStore(os.path.join(get_config_dir(), "library_health.db"))
        return _default
