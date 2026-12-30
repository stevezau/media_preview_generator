"""The marker store's connections, transactions and read memo, and opening the database."""

from __future__ import annotations

import functools
import os
import re
import sqlite3
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from datetime import UTC, datetime
from typing import cast

from loguru import logger

from ..marker_types import MarkerType
from ..sqlite_maintenance import add_missing_columns
from . import store_schema
from .decision_rules import Rule
from .store_rows import decision_said
from .store_schema import (
    ADDED_COLUMNS,
    IDENTITY_FAILURE_TABLES,
    MarkerStoreUnavailable,
    backup_database,
    backup_suffix,
    read_meta,
    recorded_schema_version,
    upgrade_copy,
    write_meta,
)

# Tables a check's cached reads come from (a file's row, its evidence, frame rate, fingerprints, decided and locked
# markers, detector runs and failures, the use-ours choice): a write to any of them moves
# ``MarkerStore.data_generation``.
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
        *IDENTITY_FAILURE_TABLES,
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
    def wrapper(self: StoreBase, *args: object, **kwargs: object) -> object:
        memo = self._current_memo()
        if memo is None:
            return method(self, *args, **kwargs)
        key = (method.__name__, args, tuple(sorted(kwargs.items())))
        if key not in memo:
            memo[key] = method(self, *args, **kwargs)
        value = memo[key]
        return value.copy() if isinstance(value, list | dict | set) else value

    return wrapper


class StoreBase:
    """The state every part of the marker store shares."""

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
        (idempotent) ``SCHEMA`` statements and the version write all run inside one transaction, so a
        migration statement that fails leaves both the schema and the recorded version exactly where
        they were.

        The version is read a *second* time as the first statement inside that transaction, and both
        the refusal and the migrations are decided from that read. Two processes opening the same store
        at once would otherwise both see the old version outside it: two of this build would both run
        ``MIGRATIONS``' bare ``ALTER TABLE`` and the second would die with "duplicate column name",
        and a build older than the one that won the race would open a schema it doesn't support.
        ``BEGIN IMMEDIATE`` serialises them, so the one that waited sees the version the other just
        wrote. Only the *first* refusal leaves the file untouched -- by the second, WAL has already
        rewritten it -- but a refused open closes the connection either way and writes nothing.

        Raises:
            MarkerStoreUnavailable: The database's ``schema_version`` is newer than this build supports.
        """
        before = recorded_schema_version(self._conn)
        self._refuse_newer(before)
        if before < store_schema.SCHEMA_VERSION:
            self._backup_before_migrating()
        self._conn.execute("PRAGMA journal_mode=WAL")
        with self._tx() as conn:
            current = recorded_schema_version(conn)
            self._refuse_newer(current)
            while current < store_schema.SCHEMA_VERSION:
                for stmt in store_schema.MIGRATIONS.get(current, ()):
                    conn.execute(stmt)
                current += 1
            for stmt in store_schema.SCHEMA:
                conn.execute(stmt)
            self._add_missing_columns(conn)
            write_meta(conn, "schema_version", current)

    @staticmethod
    def _add_missing_columns(conn: sqlite3.Connection) -> None:
        """Add the ``ADDED_COLUMNS`` a database made before them doesn't have, and what depends on them."""
        added: set[tuple[str, str]] = set()
        for table, column, declaration in ADDED_COLUMNS:
            added.update((table, name) for name in add_missing_columns(conn, table, {column: declaration}))
        conn.execute(
            "CREATE INDEX IF NOT EXISTS idx_theintrodb_shares_tidb "
            "ON theintrodb_shares(tidb_tvdb, tidb_season, tidb_episode)"
        )
        if ("decisions", "told_by_others") in added:
            # Until the column, only the start of the reason said it, so the stored decisions get it from there.
            intros = conn.execute("SELECT * FROM decisions WHERE type=?", (MarkerType.INTRO.value,)).fetchall()
            conn.executemany(
                "UPDATE decisions SET told_by_others=1 WHERE file_id=? AND type=?",
                [
                    (row["file_id"], row["type"])
                    for row in intros
                    if decision_said(row).rule in (Rule.KNOWN_TITLES, Rule.KNOWN_PICTURES)
                ],
            )

    def _backup_before_migrating(self) -> None:
        """Copy markers.db to ``<db>.pre-v<N>.bak`` once, before the migration to schema N runs.

        An existing copy is kept (the first one is the database before any schema-N build touched it). A copy that
        fails is logged, and the migration goes on: without it only a downgrade loses its way back.
        """
        backup = self.db_path + backup_suffix(store_schema.SCHEMA_VERSION)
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
        if current <= store_schema.SCHEMA_VERSION:
            return
        copy = upgrade_copy(self.db_path)
        way_back = (
            f"To go back to this version, stop the app and put {os.path.basename(copy)} back as markers.db. "
            "What Intro & Credits stored since that copy is lost."
            if copy
            else "Upgrade again, or stop the app and put back a markers.db backup made with this version."
        )
        raise MarkerStoreUnavailable(
            f"markers.db was created by a newer version (schema {current}, "
            f"this build supports {store_schema.SCHEMA_VERSION}). "
            f"{way_back}"
        )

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
                    self._local.writes = self.writes_by_this_thread() + 1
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

    def writes_by_this_thread(self) -> int:
        """How many transactions of this thread changed something a cached read returns. The same number twice: this
        thread stored nothing in between."""
        return getattr(self._local, "writes", 0)

    def _current_memo(self) -> dict | None:
        """This thread's read memo, emptied first when anything it read from may have changed since."""
        memo = getattr(self._local, "memo", None)
        if memo is None:
            return None
        tag = (self.data_generation, self.writes_by_this_thread())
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

    def _cursor_batch(self, conn: sqlite3.Connection, where: str, cursor_key: str, limit: int) -> list[sqlite3.Row]:
        """Up to ``limit`` rows of ``files`` matching ``where``, in id order from after the cursor, wrapping round."""
        if limit <= 0:
            return []
        # ``where`` is put into the SQL as it is: callers pass fixed clauses only.
        query = f"SELECT * FROM files WHERE {where} AND id {{}} ? ORDER BY id LIMIT ?"
        after = int(read_meta(conn, cursor_key) or 0)
        batch = conn.execute(query.format(">"), (after, limit)).fetchall()
        if len(batch) < limit:
            batch += conn.execute(query.format("<="), (after, limit - len(batch))).fetchall()
        return batch
