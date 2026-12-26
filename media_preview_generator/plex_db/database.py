"""Reads and writes of one Plex library database.

SQLite is only safe to share when both processes lock the very same file, so every write and every read-back first
prove that another process (Plex) holds the database open through the path this app sees; only then is it opened.
"""

from __future__ import annotations

import contextlib
import functools
import os
import sqlite3
import sys
import threading
import time
import urllib.parse
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterator

from loguru import logger

from ..filesystem import PROC_MOUNTINFO, filesystem_type, is_local_filesystem, is_network_filesystem
from ..marker_types import Marker, MarkerType
from ..utils import log_swallowed
from . import locks
from .codec import (
    PART_KEY,
    TYPE_TEXT,
    TaggingRow,
    check_marker_array,
    decode_extra_data,
    encode_extra_data,
    merge_part_extra_data,
    part_served,
    plex_quote,
    row_served,
    rows_served,
    rows_served_with_final,
    served_of,
    served_with_final,
    stored_row,
)
from .errors import (
    NEXT_RUN,
    Capability,
    CapabilityReport,
    DatabaseBusyError,
    PublishError,
    plex_busy_error,
    publish_error_from_sqlite,
    report_of_failure,
    unwritable_message,
)
from .locks import (
    WAIT_CANCELLED,
    db_lock,
    linux_plex_on_a_mac,
    load_winplatform,
    lock_key,
    thread_state,
    wait_cancelled,
)
from .plan import (
    ItemRead,
    Part,
    Plan,
    PlannedItem,
    RemoveOwnRequest,
    Shown,
    ShownAnswer,
    ShownAsk,
    ShownBatch,
    SiblingResult,
    WriteRequest,
    WriteResult,
    borrowed_markers,
    compare_shown,
    files_of_versions,
    fit_to_server_length,
    nothing_to_write,
    refresh_final_types,
    same_extra_data,
    same_files_listed,
    types_not_made_for_file,
    types_to_keep,
)

MARKER_TAG_TYPE = 12
# How long a read-only caller trusts a READY file check (database found, local, writable, held open by Plex). Writes and
# ``capability()`` prove it again; only a READY answer is kept.
LOCAL_CHECK_TRUST_S = 60.0
# When a read last found the tested schema, per database like the publisher's READY file checks. ``trust_guard`` guards
# both caches.
_schema_read_ok_at: dict[object, float] = {}
trust_guard = threading.Lock()
# Check servers reads Plex items back one read-only connection each, like a single file's read-back, and leaves this
# process's lock on the database free this long between them, so a write from another job waiting for it gets it.
READ_BACK_PAUSE_S = 0.001
# What a Plex database node advertises when it can run ``PlexDatabase.remove_own_rows``.
REMOVE_OWN_CAPABILITY = "remove_own_markers"
# What a Plex database node advertises when it can run the reads and writes below on Plex's machine.
LOUDNESS_CAPABILITY = "loudness_v1"
# What a Plex database node advertises when it can run the reads and writes below on Plex's machine.
VOICE_CAPABILITY = "voice_v1"
# What a Plex database node advertises when it can run these queries.
LIBRARY_HEALTH_CAPABILITY = "library_health_v1"
# The node build that first reads Plex's own part length (``Part.duration_ms``, ``size``) and sends it, so a publish
# clamps markers to the part of a cut-short file. An older node sends none, so no clamp happens there.
PART_LENGTH_AGENT_VERSION = "1.3.1"
_WRITTEN_TABLES = ("taggings", "media_parts")
_REQUIRED_COLUMNS = {
    "tags": {"id", "tag", "tag_type"},
    "taggings": {
        "id",
        "metadata_item_id",
        "tag_id",
        "index",
        "text",
        "time_offset",
        "end_time_offset",
        "thumb_url",
        "created_at",
        "extra_data",
    },
    "media_parts": {"id", "media_item_id", "file", "extra_data", "deleted_at", "updated_at", "size"},
    "media_items": {"id", "metadata_item_id", "deleted_at", "proxy_type", "duration"},
    "metadata_items": {"id", "library_section_id", "metadata_type", "deleted_at"},
}


class PlexDatabase(ABC):
    """Everything one Plex server's library database is asked for, wherever that file actually is.

    Two implementations: :class:`LocalPlexDb` opens the file this process can see, and
    ``plex_db.remote.RemotePlexDb`` asks the Plex database node to run :class:`LocalPlexDb` on Plex's own machine. The
    rules live in this module and run in one place either way — the schema guards, the marker tag row, the
    ``taggings`` + ``media_parts.extra_data`` pair, the ±2 s serving shifts, kept and locked types. A transport moves
    arguments and answers; it never decides anything, and it never takes a database path from its caller.
    """

    # True when a failed write is known to have changed nothing (one SQLite transaction, in this process). Over a
    # network an answer can be lost after the transaction committed, so the remote transport says False and the
    # publisher's record of what is ours is treated as unknown after a failure (``MarkerPublisher.atomic_writes``).
    atomic_writes: bool = True

    def trust_key(self) -> object | None:
        """What identifies this database for the read-side trust caches; None never caches (the default)."""
        return None

    @abstractmethod
    def file_checks(self, *, deadline: float) -> CapabilityReport:
        """Check the database file itself: found, on a local disk, writable, and open in Plex's process."""

    @abstractmethod
    def db_checks(self, *, deadline: float) -> CapabilityReport:
        """Check what is inside it: the tested schema, marker data this app knows, and Plex's one marker tag row."""

    @abstractmethod
    def read_item(self, rating_key: int, *, deadline: float) -> ItemRead:
        """Read one item's live parts (schema and tag row checked first), and ``stale_types``: the types whose
        marker rows were made for an earlier file at its path (``types_not_made_for_file``).

        Raises:
            PublishError: The database couldn't be read, or isn't the tested schema.
        """

    @abstractmethod
    def write_item(self, request: WriteRequest, *, deadline: float) -> WriteResult:
        """Make one item show ``request.wanted``, in one transaction.

        Raises:
            PublishError: Nothing was written.
        """

    @abstractmethod
    def remove_own_rows(self, request: RemoveOwnRequest, *, deadline: float) -> frozenset[MarkerType]:
        """Delete the item's rows of the asked types that aren't provably this app's, in one transaction.

        Rows serving what ``request.prior`` left stay, and so does a whole type that ``request.prior`` holds a locked
        marker of. The part's ``pv:`` key of a removed type goes too, unless it serves what we left.

        Returns:
            The types that had rows removed (empty: nothing changed, and Plex's write lock was never taken).

        Raises:
            PublishError: Nothing was removed.
        """

    @abstractmethod
    def shown_many(
        self, items: list[ShownAsk], *, timeout_s: float, cancel_check: Callable[[], bool] | None = None
    ) -> ShownBatch:
        """Read what items show of what this app left on them."""

    @abstractmethod
    def item_exists(self, rating_key: int, *, deadline: float) -> bool:
        """Whether the database has an item with this rating key.

        Raises:
            PublishError: The database couldn't be read.
        """


class LocalPlexDb(PlexDatabase):
    """Plex's database as a file this process can open — the only implementation that touches SQLite.

    The Plex database node runs this class on Plex's machine, so a remote write is the same code as a local one.
    """

    def __init__(
        self,
        path_provider: Callable[[], str | None],
        *,
        label: str = "",
        mountinfo_path: str = PROC_MOUNTINFO,
    ) -> None:
        """Create the local database.

        Args:
            path_provider: Returns the database file's path right now, or None when the Plex config folder isn't set.
            label: The server's name, for log lines.
            mountinfo_path: For tests.
        """
        self._path = path_provider
        self._label = label
        self._mountinfo_path = mountinfo_path

    def database_path(self) -> str | None:
        """The database file's path right now; None when the Plex config folder isn't set."""
        return self._path()

    def trust_key(self) -> object | None:
        """The database file's identity (``lock_key``), shared by every publisher of it; None without a folder."""
        db = self._path()
        return ("local", lock_key(db)) if db else None

    def _check_schema_for_read(self, conn: sqlite3.Connection) -> None:
        """:meth:`_check_schema` for a read, skipped while a read found the tested schema in the last
        ``LOCAL_CHECK_TRUST_S``. Writes and ``db_checks`` always check."""
        key = self.trust_key()
        now = locks.monotonic()
        if key is not None:
            with trust_guard:
                checked_at = _schema_read_ok_at.get(key)
            if checked_at is not None and now - checked_at < LOCAL_CHECK_TRUST_S:
                return
        self._check_schema(conn)
        if key is not None:
            with trust_guard:
                _schema_read_ok_at[key] = now

    def _connect(self, *, read_only: bool, timeout: float) -> sqlite3.Connection:
        mode = "ro" if read_only else "rw"
        # Quoted: SQLite reads "?", "#" and "%" in a file: URI as query, fragment and escapes, which would open a
        # different path for folders named like "Plex #2". mode=rw never creates a missing file. The same on Windows:
        # SQLite decodes the quoted drive colon and backslashes of a D:\ path back (windows-node.yml).
        uri = f"file:{urllib.parse.quote(os.path.abspath(self._path() or ''))}?mode={mode}"
        return sqlite3.connect(uri, uri=True, timeout=timeout, isolation_level=None)

    @contextlib.contextmanager
    def database(self, *, read_only: bool, deadline: float) -> Iterator[sqlite3.Connection]:
        """A connection that lives entirely under the database's process lock (see ``db_lock``).

        Read-only connections hold it shared and may overlap; read-write ones hold it exclusively.

        Raises:
            PublishError: UNREACHABLE when the lock isn't free before ``deadline``; MISCONFIGURED without a folder.
        """
        db = self._path()
        if not db:
            raise PublishError("The Plex config folder isn't set", state=Capability.MISCONFIGURED)
        key = lock_key(db)
        with locks.holding_db_lock(db, deadline, shared=read_only):
            # SQLite's own busy wait gets only what is left of the same deadline.
            conn = self._connect(read_only=read_only, timeout=max(0.0, deadline - locks.monotonic()))
            open_keys = thread_state.__dict__.setdefault("open", set())
            open_keys.add(key)
            try:
                yield conn
            finally:
                open_keys.discard(key)
                conn.close()

    @staticmethod
    def _check_schema(conn: sqlite3.Connection) -> None:
        for table, required in _REQUIRED_COLUMNS.items():
            cols = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}  # fixed table names
            missing = required - cols
            if missing:
                raise PublishError(
                    f"Plex database looks different from the tested version (table {table} lacks {sorted(missing)}); "
                    "not writing markers.",
                    state=Capability.UNSUPPORTED_SCHEMA,
                )
        triggers = conn.execute(
            "SELECT name, tbl_name FROM sqlite_master WHERE type='trigger' AND tbl_name IN (?, ?) ORDER BY name",
            _WRITTEN_TABLES,
        ).fetchall()
        if triggers:
            found = ", ".join(f"{name} on {table}" for name, table in triggers)
            raise PublishError(
                f"Plex database has triggers on tables we write ({found}), unlike the tested version; "
                "not writing markers.",
                state=Capability.UNSUPPORTED_SCHEMA,
            )

    @staticmethod
    def _check_library_marker_versions(conn: sqlite3.Connection) -> None:
        # Two LIKE scans of media_parts per key: run from capability() (cached per job, for a few seconds only while
        # Plex Pass doesn't answer), never per write. Each write still validates the parts it touches in
        # merge_part_extra_data. Newest rows first, and each form its own window: Plex's credits final migration
        # rewrites parts where they are, so a URL-encoded part keeps its old id and a shared window of the newest 50
        # rows could hold none (see encode_extra_data).
        for key in PART_KEY.values():
            url_form_like = "%" + plex_quote(key).replace("%", r"\%") + r"=\%7B%"  # pv%3Aintros=%7B...
            rows = conn.execute(
                "SELECT extra_data FROM (SELECT extra_data FROM media_parts WHERE extra_data LIKE ? "
                "ORDER BY id DESC LIMIT 50) UNION ALL "
                "SELECT extra_data FROM (SELECT extra_data FROM media_parts WHERE extra_data LIKE ? ESCAPE '\\' "
                "ORDER BY id DESC LIMIT 50)",
                (f'%"{key}":"{{%', url_form_like),
            ).fetchall()
            for (extra,) in rows:
                try:
                    value = decode_extra_data(extra)[0][key]
                except (PublishError, KeyError):
                    continue
                check_marker_array(key, value)

    @staticmethod
    def _item_parts(conn: sqlite3.Connection, rating_key: int) -> list[Part]:
        rows = conn.execute(
            "SELECT mp.id, mp.media_item_id, mp.file, mp.extra_data, mi.proxy_type, mp.updated_at, mi.duration, mp.size "
            "FROM media_parts mp "
            "JOIN media_items mi ON mi.id = mp.media_item_id "
            "WHERE mi.metadata_item_id=? AND mp.deleted_at IS NULL AND mi.deleted_at IS NULL ORDER BY mp.id",
            (rating_key,),
        ).fetchall()
        return [Part(*row) for row in rows]

    @classmethod
    def _sibling_items(
        cls, conn: sqlite3.Connection, rating_key: int, parts: list[Part]
    ) -> list[tuple[int, list[Part]]]:
        """The other items in this item's library that hold exactly its version files, each with its live parts.

        Plex gives each episode of a multi-episode file ("S03E01-E02") its own item, with its own copy of the file's
        parts, and serves each item only its own marker rows, so every one of them needs the file's markers. An item
        that also holds a version this one doesn't is left out: its marker set is agreed across versions this item
        doesn't have.
        """
        files = files_of_versions(parts)
        if not files:
            return []
        marks = ",".join("?" * len(files))
        keys = [
            row[0]
            for row in conn.execute(
                "SELECT DISTINCT mi.metadata_item_id FROM media_parts mp JOIN media_items mi ON mi.id = mp.media_item_id "
                "JOIN metadata_items md ON md.id = mi.metadata_item_id "
                "JOIN metadata_items own ON own.id = ? AND own.library_section_id IS md.library_section_id "
                "AND own.metadata_type IS md.metadata_type "
                f"WHERE mp.file IN ({marks}) AND mp.deleted_at IS NULL AND mi.deleted_at IS NULL "
                "AND md.deleted_at IS NULL AND md.id != own.id ORDER BY 1",
                (rating_key, *files),
            )
        ]
        siblings = []
        for key in keys:
            sibling_parts = cls._item_parts(conn, key)
            if files_of_versions(sibling_parts) == files:
                siblings.append((key, sibling_parts))
        return siblings

    @staticmethod
    def _item_rows(conn: sqlite3.Connection, rating_key: int, tag_id: int) -> list[TaggingRow]:
        # "+tag_id" keeps SQLite off the tag_id index: the marker tag is on every marker row in the library, so
        # searching by it reads them all (25 ms a file on a real server) where the item's own rows take 0.03 ms.
        return [
            TaggingRow(*row)
            for row in conn.execute(
                "SELECT id, [index], text, time_offset, end_time_offset, thumb_url, extra_data, created_at "
                "FROM taggings WHERE metadata_item_id=? AND +tag_id=? ORDER BY [index], id",
                (rating_key, tag_id),
            )
        ]

    @staticmethod
    def _item_exists(conn: sqlite3.Connection, rating_key: int) -> bool:
        return conn.execute("SELECT 1 FROM metadata_items WHERE id=?", (rating_key,)).fetchone() is not None

    @staticmethod
    def _marker_tag_id(conn: sqlite3.Connection) -> int:
        rows = conn.execute(
            "SELECT id FROM tags WHERE tag_type=? AND tag='' ORDER BY id LIMIT 2", (MARKER_TAG_TYPE,)
        ).fetchall()
        if not rows:
            raise PublishError(
                "Plex hasn't created its marker tag yet. Run Plex's own intro or credits detection once on any "
                "item, then try again.",
                state=Capability.NEEDS_PLEX_DETECTION_ONCE,
            )
        if len(rows) > 1:
            raise PublishError(
                "Plex's database has more than one marker tag row, so it's unclear which one Plex serves; "
                "not writing markers.",
                state=Capability.UNSUPPORTED_SCHEMA,
            )
        return int(rows[0][0])

    @staticmethod
    def _unwritable_paths(db: str) -> list[str]:
        if sys.platform == "win32":
            # os.access only reads the read-only attribute on Windows; the ACL decides who may write.
            can_write = load_winplatform().same_user_can_write
            files = [p for p in (db, f"{db}-wal", f"{db}-shm") if os.path.exists(p) and not can_write(p)]
            return files if can_write(os.path.dirname(db)) else [*files, os.path.dirname(db)]
        paths = [p for p in (db, f"{db}-wal", f"{db}-shm") if os.path.exists(p) and not os.access(p, os.W_OK)]
        folder = os.path.dirname(db)
        if not os.access(folder, os.W_OK | os.X_OK):
            paths.append(folder)
        return paths

    def file_checks(self, *, deadline: float) -> CapabilityReport:
        """The database file: found, on a local disk, writable, and held open by another process (Plex).

        Every feature that writes to Plex's database shows these messages.

        Args:
            deadline: When to stop waiting for this process's lock on the database.

        Returns:
            READY when all pass. A missing lock holder is reported as UNREACHABLE with ``details["lock_holder"]``
            False, so ``capability()`` can tell "Plex stopped" from "different file".
        """
        db = self._path()
        if not db or not os.path.isfile(db):
            return CapabilityReport(
                Capability.MISCONFIGURED,
                f"Plex database not found at {db or '(Plex config folder not set)'}",
                {"missing_db_path": db} if db else {},
            )
        # realpath: a symlinked config folder or DB file must be judged by where SQLite actually locks it.
        real = os.path.realpath(db)
        if sys.platform == "win32":
            fs_type, local = load_winplatform().filesystem_label(real), load_winplatform().is_local_drive(real)
        else:
            fs_type = filesystem_type(real, mountinfo_path=self._mountinfo_path)
            local = is_local_filesystem(fs_type)
        details: dict = {"db_path": db, "fs_type": fs_type}
        if is_network_filesystem(fs_type):
            return CapabilityReport(
                Capability.NEEDS_LOCAL_DB,
                f"Plex's database is on a network share ({fs_type}). This app must run on the same machine as Plex to "
                "write to it; Plex stays read-only.",
                details,
            )
        if not local:
            return CapabilityReport(
                Capability.NEEDS_LOCAL_DB,
                f"Plex's database is on a filesystem this app doesn't recognise as a local disk ({fs_type or 'unknown'}); "
                "Plex stays read-only.",
                details,
            )
        linux_prefs = linux_plex_on_a_mac(real)
        if linux_prefs:
            details["linux_plex_prefs"] = linux_prefs
            return CapabilityReport(
                Capability.MISCONFIGURED,
                f"Plex's config folder holds {linux_prefs}, which Plex for macOS never writes: this Plex runs in Linux "
                "(Docker or a virtual machine on this Mac), and macOS can't see its database locks. Plex stays "
                "read-only. Run the Plex database node's Docker image beside that Plex instead. If Plex for macOS "
                "runs here and the file is left from another machine, rename it.",
                details,
            )
        unwritable = self._unwritable_paths(db)
        if unwritable:
            owner, writer = locks.file_owner(db), locks.this_user()
            # The facts as well as the sentence: with a node this ran on Plex's machine, and ``capability()``
            # rebuilds the sentence around the node rather than around this app.
            details.update({"unwritable": list(unwritable), "writer_uid": writer, "db_owner_uid": owner})
            return CapabilityReport(Capability.MISCONFIGURED, unwritable_message(details), details)
        try:
            held = locks.shm_lock_held_elsewhere(db, deadline=deadline)
        except PublishError as exc:
            return report_of_failure(exc, Capability.UNREACHABLE, details)
        details["lock_holder"] = held
        if not held:
            return CapabilityReport(
                Capability.UNREACHABLE,
                "Plex doesn't have its database open through this folder right now (Plex is stopped, or this app "
                "sees a different path to the file). Plex's database is only written while Plex is running.",
                details,
            )
        return CapabilityReport(Capability.READY, "", details)

    def db_checks(self, *, deadline: float) -> CapabilityReport:
        """The schema, the marker data this app knows how to read, and Plex's single marker tag row.

        Args:
            deadline: When to stop waiting for the database locks.

        Returns:
            READY, or the problem's own capability state and message (never raises).
        """
        try:
            with self.database(read_only=True, deadline=deadline) as conn:
                self._check_schema(conn)
                self._check_library_marker_versions(conn)
                self._marker_tag_id(conn)
        except PublishError as exc:
            return report_of_failure(exc, Capability.MISCONFIGURED)
        except sqlite3.Error as exc:
            return report_of_failure(publish_error_from_sqlite(exc), Capability.MISCONFIGURED)
        return CapabilityReport(Capability.READY, "")

    def read_item(self, rating_key: int, *, deadline: float) -> ItemRead:
        """One item's live parts, with the schema and the marker tag row checked on the same connection.

        Args:
            rating_key: Plex's metadata item id.
            deadline: When to stop waiting for the database locks.

        Returns:
            Whether the database knows the item, its live parts, and which types' rows were made for an earlier
            file at this path.

        Raises:
            PublishError: The database couldn't be read, or isn't the tested schema.
        """
        try:
            with self.database(read_only=True, deadline=deadline) as conn:
                self._check_schema_for_read(conn)
                tag_id = self._marker_tag_id(conn)
                parts = self._item_parts(conn, rating_key)
                stale = types_not_made_for_file(self._item_rows(conn, rating_key, tag_id), parts)
                siblings = tuple(key for key, _parts in self._sibling_items(conn, rating_key, parts))
                return ItemRead(bool(parts) or self._item_exists(conn, rating_key), parts, stale, siblings)
        except sqlite3.Error as exc:
            raise publish_error_from_sqlite(exc) from exc

    def write_item(self, request: WriteRequest, *, deadline: float) -> WriteResult:
        """Plan the item on a read-only snapshot first, and take Plex's write lock only for a real change.

        Every other item holding the same files (``_sibling_items``: the other episodes of a multi-episode file) is
        written the same markers in the same transaction, each planned from its own rows, parts and record
        (``_plans``), so "Keep Plex's" keeps Plex's own rows per item. ``changed`` counts them too; ``siblings`` says
        what each was left with, and the rest of the result is the item's own.

        Args:
            request: The item, the parts its markers were decided for, and those markers.
            deadline: When to stop waiting for the database locks.

        Returns:
            Whether the database changed, and what the item shows as ours.

        Raises:
            PublishError: Nothing was written (one transaction).
        """
        try:
            with self.database(read_only=True, deadline=deadline) as conn:
                snapshot = self._item_parts(conn, request.rating_key)
                same_files = same_files_listed(snapshot, request.parts)
                if same_files:
                    plan, siblings = self._plans(conn, self._marker_tag_id(conn), request, snapshot)
            if same_files and all(nothing_to_write(p) for p in (plan, *(p for _key, p in siblings))):
                changed = False
                written: set[int] = set()
            else:
                with self.database(read_only=False, deadline=deadline) as conn:
                    changed, plan, siblings, written = self._write_item(conn, deadline, request)
        except sqlite3.Error as exc:
            raise publish_error_from_sqlite(exc) from exc
        return WriteResult(
            changed,
            plan.ours,
            plan.kept_types,
            plan.replaced_own,
            plan.replaced_stale,
            tuple(SiblingResult(key, key in written, p.ours, p.kept_types) for key, p in siblings),
        )

    def remove_own_rows(self, request: RemoveOwnRequest, *, deadline: float) -> frozenset[MarkerType]:
        """Delete Plex's own rows of the asked types, planned on a read-only snapshot, and under Plex's write lock only
        when there is something to delete (see ``PlexDatabase.remove_own_rows``).

        Args:
            request: The item, the parts the caller read, the types, and what this app left on it.
            deadline: When to stop waiting for the database locks.

        Returns:
            The types that had rows removed.

        Raises:
            PublishError: Nothing was removed (one transaction), the item's files changed since the caller read it,
                or ``request.prior`` is None (no record, so nothing is provably this app's). An empty list is a record
                that this app sent nothing: every row of the asked types is Plex's.
        """
        if request.prior is None:
            raise PublishError(
                "This app has no record of what it sent Plex for this file, so it can't tell its markers from "
                "Plex's. Nothing was removed."
            )
        try:
            with self.database(read_only=True, deadline=deadline) as conn:
                snapshot = self._item_parts(conn, request.rating_key)
                if same_files_listed(snapshot, request.parts):
                    plan, removed = self._removal_plan(conn, request, snapshot)
                    if not removed:
                        return frozenset()
            with self.database(read_only=False, deadline=deadline) as conn:
                self.begin_write(conn, deadline)
                try:
                    self._check_schema(conn)
                    fresh = self._item_parts(conn, request.rating_key)
                    if not same_files_listed(fresh, request.parts):
                        raise PublishError(
                            "Plex changed this item's files while this app was removing its markers; try again"
                        )
                    plan, removed = self._removal_plan(conn, request, fresh)
                    if not removed:
                        conn.execute("ROLLBACK")
                        return frozenset()
                    self._apply_plan(conn, request.rating_key, self._marker_tag_id(conn), plan, 0)
                    conn.execute("COMMIT")
                except BaseException:
                    if conn.in_transaction:
                        conn.execute("ROLLBACK")
                    raise
        except sqlite3.Error as exc:
            raise publish_error_from_sqlite(exc) from exc
        return removed

    def _removal_plan(
        self, conn: sqlite3.Connection, request: RemoveOwnRequest, parts: list[Part]
    ) -> tuple[Plan, frozenset[MarkerType]]:
        """What ``remove_own_rows`` deletes: the asked types' rows that aren't ours, and the keys that served them.

        A type this app holds a locked marker of is skipped whole. The others lose every row not serving one of
        ``prior``'s times; the item's rows are then numbered again and each part's ``pv:`` key of a removed type is
        dropped unless it serves what we left.
        """
        prior = request.prior or []
        tag_id = self._marker_tag_id(conn)
        rows = self._item_rows(conn, request.rating_key, tag_id)
        removed: set[MarkerType] = set()
        gone: set[int] = set()
        for mtype, text in TYPE_TEXT.items():
            if mtype not in request.types or any(m.locked and m.type is mtype for m in prior):
                continue
            ours = set(served_of(prior, mtype))
            foreign = [r.id for r in rows if r.text == text and row_served(r, mtype)[:2] not in ours]
            if foreign:
                removed.add(mtype)
                gone.update(foreign)
        kept = sorted((r for r in rows if r.id not in gone), key=lambda r: (r.text, r.time_offset, r.end_time_offset))
        reindex = [(index, r.id) for index, r in enumerate(kept) if r.index != index]
        part_updates = []
        for part in parts:
            fields, url_form = decode_extra_data(part.extra_data)
            changed = False
            for mtype in removed:
                key = PART_KEY[mtype]
                if key not in fields:
                    continue
                check_marker_array(key, fields[key])
                if part_served(mtype, fields[key]) != served_of(prior, mtype):
                    del fields[key]
                    changed = True
            if changed:
                part_updates.append((encode_extra_data(fields, url_form=url_form), part.id))
        plan = Plan([], [], reindex, part_updates, [], frozenset(), frozenset(), deleted_ids=tuple(sorted(gone)))
        return plan, frozenset(removed)

    def shown_many(
        self, items: list[ShownAsk], *, timeout_s: float, cancel_check: Callable[[], bool] | None = None
    ) -> ShownBatch:
        """Read items back one read-only connection each (the schema checked on the first), the lock free for a
        moment between them, so a write from another job waiting for it gets it.

        Args:
            items: What to ask about each item.
            timeout_s: The longest one item's read waits for the database locks.
            cancel_check: True once the job is cancelled; checked before each item.

        Returns:
            One answer per item read, in order (``shown`` None for an item whose own read failed), and whether the
            database stopped being readable at all.
        """
        answers: list[ShownAnswer] = []
        tag_id: int | None = None
        opened = False
        for position, ask in enumerate(items):
            if cancel_check and cancel_check():
                break
            if opened:
                time.sleep(READ_BACK_PAUSE_S)  # the lock was just released: a waiting write takes it now
            opened = True
            try:
                with self.database(read_only=True, deadline=locks.monotonic() + timeout_s) as conn:
                    if tag_id is None:
                        self._check_schema_for_read(conn)
                        tag_id = self._marker_tag_id(conn)
                    shown, parts = self._shown_in(
                        conn, tag_id, ask.rating_key, ask.ours, ask.kept_types, ask.item_files
                    )
                    siblings = tuple(key for key, _parts in self._sibling_items(conn, ask.rating_key, parts))
                answers.append(ShownAnswer(shown, files_of_versions(parts), siblings))
            except PublishError as exc:
                logger.debug("Plex {}: couldn't read {} item(s) back: {}", self._label, len(items) - position,
                             type(exc).__name__)  # fmt: skip
                return ShownBatch(answers, True)
            except Exception as exc:
                # One unreadable item (SQLite busy, a row with a NULL offset) mustn't stop the others.
                log_swallowed(
                    "DEBUG", "Plex {}: couldn't read item {} back: {!r}", self._label, ask.rating_key, exc, exc=exc
                )
                answers.append(ShownAnswer(None, ()))
        return ShownBatch(answers, False)

    def item_exists(self, rating_key: int, *, deadline: float) -> bool:
        """Whether the database has this rating key, read like a read-back (lock proof, read-only).

        Args:
            rating_key: Plex's metadata item id.
            deadline: When to stop waiting for the database locks.

        Returns:
            True when the item is there.

        Raises:
            PublishError: The database couldn't be read.
        """
        try:
            with self.database(read_only=True, deadline=deadline) as conn:
                return self._item_exists(conn, rating_key)
        except sqlite3.Error as exc:
            raise publish_error_from_sqlite(exc) from exc

    def _plans(
        self, conn: sqlite3.Connection, tag_id: int, request: WriteRequest, parts: list[Part]
    ) -> tuple[Plan, list[tuple[int, Plan]]]:
        """The item's plan, and one per item sharing its files (``_sibling_items``), each from its own rows and parts.

        A type the item keeps as Plex's own (not detected by us) is copied to each item holding the file that has none
        of it, whichever is written, so every episode of the file shows the intro or credits Plex found
        (``borrowed_markers``).

        A sibling is planned from its own record (``request.siblings``): what this app last left on it and the types it
        kept there, so its own rows tell ours from Plex's. One without a record (never written since this app wrote
        siblings, or an app older than that) counts what this app left on the item as its own, since they are
        written together, and nothing as kept. Its own copies of the calling parts are its calling parts.

        Args:
            conn: An open connection to Plex's database.
            tag_id: Plex's marker tag.
            request: What to write.
            parts: The item's parts as this connection reads them (``request.parts`` is the caller's older read).

        Returns:
            The item's plan, and ``(rating key, plan)`` per item sharing its files.
        """
        states = {state.rating_key: state for state in request.siblings}
        calling_ids = frozenset(request.calling_part_ids)
        calling_files = {p.file for p in parts if p.id in calling_ids}
        items = [PlannedItem(request.rating_key, parts, request.prior, calling_ids, request.kept_types)]
        for key, sibling_parts in self._sibling_items(conn, request.rating_key, parts):
            state = states.get(key)
            items.append(
                PlannedItem(
                    rating_key=key,
                    parts=sibling_parts,
                    prior=state.prior if state else request.prior,
                    calling_part_ids=frozenset(p.id for p in sibling_parts if p.file in calling_files),
                    kept_before=state.kept_types if state else frozenset(),
                )
            )

        plans = [self._plan(conn, tag_id, request, item, request.wanted) for item in items]
        plex_markers = self._plex_markers_kept(conn, tag_id, items, plans, request.wanted)
        for index, item in enumerate(items):
            rows = self._item_rows(conn, item.rating_key, tag_id)
            borrowed = borrowed_markers(plex_markers, rows, item.prior, plans[index].kept_types)
            if borrowed:
                plans[index] = self._plan(conn, tag_id, request, item, request.wanted + borrowed)
        return plans[0], [(item.rating_key, plan) for item, plan in zip(items[1:], plans[1:], strict=True)]

    def _plex_markers_kept(
        self,
        conn: sqlite3.Connection,
        tag_id: int,
        items: list[PlannedItem],
        plans: list[Plan],
        wanted: list[Marker],
    ) -> list[Marker]:
        """Plex's own rows of the types we have no answer of our own for: kept ones, and ones we never wrote at all.

        Plex's intro on one episode with none decided by us is never "kept" (``types_to_keep`` keeps only a type we'd
        show), but it stays on that episode all the same. Rows we left on an item (its ``prior``, a copy made here
        included) are never a source. One item's rows per type: the first (the written item's) that has them.
        """
        have = {m.type for m in wanted}
        source: dict[MarkerType, int] = {}
        for item, plan in zip(items, plans, strict=True):
            rows = self._item_rows(conn, item.rating_key, tag_id)
            ours = {m.type for m in item.prior}
            plex_own = {mtype for mtype, text in TYPE_TEXT.items() if any(r.text == text for r in rows)} - ours
            for mtype in (plan.kept_types | plex_own) - have:
                source.setdefault(mtype, item.rating_key)
        out: list[Marker] = []
        for mtype, key in source.items():
            rows = self._item_rows(conn, key, tag_id)
            out.extend(
                Marker(mtype, start, end, ("plex",)) for start, end, _final in rows_served_with_final(rows, mtype)
            )
        return out

    def _plan(
        self,
        conn: sqlite3.Connection,
        tag_id: int,
        request: WriteRequest,
        item: PlannedItem,
        wanted: list[Marker],
    ) -> Plan:
        """What the write changes on one item.

        Args:
            conn: An open connection to Plex's database.
            tag_id: Plex's marker tag.
            request: The write this item is part of.
            item: The item, with its own parts and record.
            wanted: The markers this item should show: the request's, plus Plex's own of a type it borrows from
                another item holding the same file.
        """
        parts, duration_ms, limits = item.parts, request.duration_ms, request.limits
        wanted = fit_to_server_length(
            wanted, parts, item.calling_part_ids, duration_ms, limits.size if limits else None
        )
        rows = self._item_rows(conn, item.rating_key, tag_id)
        # A marker the user adjusted or locked wins over "Keep Plex's", so a locked type is written even where the
        # setting would have left Plex's own rows in place.
        locked = frozenset(m.type for m in wanted if m.locked)
        stale = types_not_made_for_file(rows, parts)
        setting_keeps = functools.partial(
            types_to_keep,
            rows,
            wanted,
            item.prior,
            request.own_prior,
            item.kept_before,
            request.keep_plex,
            limits=limits,
        )
        would_keep = setting_keeps(stale=stale)
        # What the setting would have kept were Plex's rows made for this file: those ours replace because they weren't.
        replaced_stale = setting_keeps() - would_keep - locked if stale else frozenset()
        kept_types = would_keep - locked
        # Plex's rows of a kept type, and the pv: key it rebuilds them from, are left exactly as they are.
        wanted = [m for m in wanted if m.type not in kept_types]
        prior = [m for m in item.prior if m.type not in kept_types]
        wanted_types = {m.type for m in wanted}
        refresh_final = refresh_final_types(parts, wanted, duration_ms, request.keep_plex)
        replaced: set[str] = set()
        for mtype in wanted_types:
            # Rows already serving exactly the wanted times stay as they are, unless only their final flag is stale.
            if rows_served(rows, mtype) != served_of(wanted, mtype) or (
                mtype in refresh_final
                and rows_served_with_final(rows, mtype) != served_with_final(wanted, mtype, duration_ms)
            ):
                replaced.add(TYPE_TEXT[mtype])
        for mtype in {m.type for m in prior} - wanted_types:
            # A type we no longer show: its rows go only while they still serve exactly what we published. Compared
            # in served time (each row with its own pv:final), so a file whose duration changed since still matches.
            if rows_served(rows, mtype) == served_of(prior, mtype):
                replaced.add(TYPE_TEXT[mtype])
        ours = [(TYPE_TEXT[m.type], *stored_row(m, duration_ms)) for m in wanted if TYPE_TEXT[m.type] in replaced]
        kept = [r for r in rows if r.text not in replaced]
        # Plex numbers all marker rows of an item by text, then start (as every native row does).
        entries = [(r.text, r.time_offset, r.end_time_offset, r) for r in kept] + [(*o[:3], o) for o in ours]
        entries.sort(key=lambda e: (e[0], e[1], e[2]))
        inserts, reindex = [], []
        for index, (_text, _start, _end, entry) in enumerate(entries):
            if isinstance(entry, TaggingRow):
                if entry.index != index:
                    reindex.append((index, entry.id))
            else:
                inserts.append((index, *entry))
        managed = wanted_types | {m.type for m in prior}
        # Types the calling file published to the item it belonged to before a merge or split, not desired here.
        own_types = {m.type for m in request.own_prior} - wanted_types
        part_updates = []
        for part in parts:
            extra = merge_part_extra_data(
                part.extra_data, wanted, managed, duration_ms, previous=prior, refresh_final=refresh_final
            )
            if own_types and part.id in item.calling_part_ids:
                extra = merge_part_extra_data(extra, [], own_types, duration_ms, previous=request.own_prior)
            if not same_extra_data(extra, part.extra_data):
                part_updates.append((extra, part.id))
        return Plan(
            replaced_texts=sorted(replaced),
            inserts=inserts,
            reindex=reindex,
            part_updates=part_updates,
            ours=wanted,
            kept_types=kept_types,
            # Only the types whose rows this write really rewrites: a locked type the setting would have kept whose
            # rows already serve the wanted times takes nothing off Plex, so the row mustn't say it did.
            replaced_own=frozenset(t for t in would_keep & locked if TYPE_TEXT[t] in replaced),
            replaced_stale=frozenset(t for t in replaced_stale if TYPE_TEXT[t] in replaced),
        )

    def locked_begin_write(self, conn: sqlite3.Connection, deadline: float) -> None:
        """``begin_write`` on a connection to this database, naming this database's lock as the one waiting for Plex.

        A caller holding a second database open (``blobs.db``, opened after the library) would otherwise mark that
        one, and another task's busy message would not name Plex.
        """
        held_before = getattr(thread_state, "holding", None)
        thread_state.holding = db_lock(self._path() or "")  # the database is open, so its path is known
        try:
            self.begin_write(conn, deadline)
        finally:
            thread_state.holding = held_before

    @staticmethod
    def begin_write(conn: sqlite3.Connection, deadline: float) -> None:
        """``BEGIN IMMEDIATE``, with this process's database lock marked as waiting for another program's write lock
        meanwhile (``_DatabaseLock``).

        Our own connections take turns under that lock, so only another program (Plex, a tool writing to its database)
        can make this wait. SQLite's own busy wait is set to ``WAIT_SLICE_S`` at a time, asking between slices whether
        the job was cancelled; once the write lock is taken, statements get what is left of ``deadline`` again.

        Raises:
            DatabaseBusyError: That program kept its write lock past ``deadline`` (``plex_busy_error``).
            PublishError: The job was cancelled while waiting.
            sqlite3.Error: Any other failure.
        """
        lock = getattr(thread_state, "holding", None)
        since = lock.start_waiting_for_plex() if lock is not None else locks.monotonic()
        gave_up = True
        try:
            while True:
                remaining = deadline - locks.monotonic()
                conn.execute(f"PRAGMA busy_timeout = {int(max(0.0, min(locks.WAIT_SLICE_S, remaining)) * 1000)}")
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    break
                except sqlite3.Error as exc:
                    if not isinstance(publish_error_from_sqlite(exc), DatabaseBusyError):
                        gave_up = False
                        raise
                    if locks.monotonic() >= deadline:
                        raise plex_busy_error(locks.monotonic() - since) from exc
                    if wait_cancelled():
                        raise PublishError(WAIT_CANCELLED) from exc
            gave_up = False
            conn.execute(f"PRAGMA busy_timeout = {int(max(0.0, deadline - locks.monotonic()) * 1000)}")
        finally:
            if lock is not None:
                lock.stop_waiting_for_plex(gave_up=gave_up)

    def _write_item(
        self, conn: sqlite3.Connection, deadline: float, request: WriteRequest
    ) -> tuple[bool, Plan, list[tuple[int, Plan]], set[int]]:
        """Write one item, and the items sharing its files (``_plans``), in one transaction.

        Returns:
            Whether anything changed (False when everything already matched), the item's plan and its siblings' made
            under the lock, and the rating keys whose plan was written.
        """
        # BEGIN IMMEDIATE can wait the rest of the call's deadline — exactly while Plex is writing, often to this item.
        # Everything we merge is re-read after it, or Plex's fresh extra_data keys would be overwritten from a stale
        # read.
        self.begin_write(conn, deadline)
        try:
            self._check_schema(conn)
            tag_id = self._marker_tag_id(conn)
            fresh = self._item_parts(conn, request.rating_key)
            if not same_files_listed(fresh, request.parts):
                raise PublishError(f"Plex changed this item's files while this app was writing; {NEXT_RUN}")
            plan, siblings = self._plans(conn, tag_id, request, fresh)
            to_write = [(key, p) for key, p in ((request.rating_key, plan), *siblings) if not nothing_to_write(p)]
            if not to_write:
                conn.execute("ROLLBACK")
                return False, plan, siblings, set()
            created_at = int(time.time())
            for key, item_plan in to_write:
                self._apply_plan(conn, key, tag_id, item_plan, created_at)
            conn.execute("COMMIT")
            also = [key for key, _plan in to_write if key != request.rating_key]
            if also:
                logger.info(
                    "Plex {}: item(s) {} hold the same file as item {} (one file, several episodes); "
                    "wrote their markers too",
                    self._label, ", ".join(map(str, also)), request.rating_key,
                )  # fmt: skip
            return True, plan, siblings, {key for key, _plan in to_write}
        except BaseException:
            if conn.in_transaction:
                conn.execute("ROLLBACK")
            raise

    @staticmethod
    def _apply_plan(conn: sqlite3.Connection, rating_key: int, tag_id: int, plan: Plan, created_at: int) -> None:
        """Run one item's plan inside the open write transaction."""
        if plan.replaced_texts:
            placeholders = ",".join("?" * len(plan.replaced_texts))
            conn.execute(
                f"DELETE FROM taggings WHERE metadata_item_id=? AND +tag_id=? AND text IN ({placeholders})",
                (rating_key, tag_id, *plan.replaced_texts),
            )
        conn.executemany(
            "DELETE FROM taggings WHERE id=? AND metadata_item_id=? AND +tag_id=?",
            [(row_id, rating_key, tag_id) for row_id in plan.deleted_ids],
        )
        for index, text, start, end, extra in plan.inserts:
            conn.execute(
                "INSERT INTO taggings (metadata_item_id, tag_id, [index], text, time_offset, end_time_offset, "
                "thumb_url, created_at, extra_data) VALUES (?,?,?,?,?,?,'',?,?)",
                (rating_key, tag_id, index, text, start, end, created_at, extra),
            )
        conn.executemany("UPDATE taggings SET [index]=? WHERE id=?", plan.reindex)
        conn.executemany("UPDATE media_parts SET extra_data=? WHERE id=?", plan.part_updates)

    def _shown_in(
        self,
        conn: sqlite3.Connection,
        tag_id: int,
        rating_key: int,
        ours: list[Marker],
        kept_types: frozenset[MarkerType],
        item_files: tuple[str, ...] | None,
    ) -> tuple[Shown, list[Part]]:
        """One item's rows compared with ``ours`` on an open connection, and the item's live parts.

        ``ours`` is already projected to the types this publisher writes (``ShownAsk``).
        """
        if not self._item_exists(conn, rating_key):
            return Shown.GONE, []
        rows = self._item_rows(conn, rating_key, tag_id)
        served = {mtype: rows_served(rows, mtype) for mtype in TYPE_TEXT}
        parts = self._item_parts(conn, rating_key)
        if item_files is not None and files_of_versions(parts) != tuple(item_files):
            return Shown.VERSIONS_CHANGED, parts
        if any(not served.get(mtype) for mtype in kept_types):
            return Shown.MISSING, parts
        return compare_shown(ours, served, others_alongside=False), parts
