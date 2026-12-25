"""Plex publisher: direct writes into Plex's library database.

Plex has no API for intro/credits markers. It serves markers from ``taggings`` rows on its single
``tags(tag_type=12, tag='')`` row, and rebuilds those rows from ``media_parts.extra_data`` when it re-detects, so
both places are written in one short transaction. Proven on PMS 1.43.4 (1.43.5 and 1.43.6: same schema,
see ``MIN_PMS_VERSION``); anything unexpected stops writes.

SQLite is only safe to share when both processes lock the very same file, so ``capability()``, every write and every
read-back first prove that another process (Plex) holds the database open through the path this app sees; only then
is the database opened. Markers read as evidence come over Plex's HTTP API (``sources.server_markers``); only the
read-back of what this app left on an item (``shows``) reads the database.
"""

from __future__ import annotations

import contextlib
import functools
import json
import os
import re
import sqlite3
import struct
import sys
import threading
import time
import urllib.parse
from abc import ABC, abstractmethod
from collections.abc import Callable, Iterable, Iterator
from dataclasses import replace
from types import ModuleType
from typing import TYPE_CHECKING, NamedTuple, cast

from defusedxml import ElementTree as ET
from defusedxml.common import DefusedXmlException
from loguru import logger

from ...media_length import is_cut_short
from ...nodes.protocol import relayed_text
from ...rating_key import bare_rating_key
from ...utils import log_swallowed
from ..decide import FileLimits, fit_markers_to_end, unusable_server_marker
from ..fs import PROC_MOUNTINFO, filesystem_type, is_local_filesystem, is_network_filesystem
from ..models import Candidate, Marker, MarkerType, Source
from .base import (
    NEXT_RUN,
    SERVER_MARKERS_OFF,
    UNREADABLE_IN_A_ROW,
    Capability,
    CapabilityReport,
    DatabaseBusyError,
    ItemNotFoundError,
    MarkerPublisher,
    PublishError,
    PublishResult,
    ReadBackItem,
    Shown,
    StaleAnswer,
    agreed_across_versions,
    compare_shown,
    wait_cancelled,
)

# Windows has no fcntl: there the Plex database role asks ``nodes.server.winplatform`` instead (``_winplatform``).
if sys.platform != "win32":
    import fcntl

# Plex on Windows keeps its preferences in the registry and never writes a Preferences.xml.
_PLEX_PREFS_IN_REGISTRY = sys.platform == "win32"
# Plex on macOS keeps them in a property list in the user's Library/Preferences, and never writes a Preferences.xml.
_PLEX_PREFS_IN_PLIST = sys.platform == "darwin"
# ``struct flock`` for F_GETLK. Linux: l_type, l_whence, l_start, l_len, l_pid. macOS (BSD) puts l_start, l_len and
# l_pid first, and the Linux layout there reads as lock type 0, which F_GETLK refuses.
_FLOCK_FORMAT = "qqihh" if sys.platform == "darwin" else "hhqqi"

if TYPE_CHECKING:
    from ...servers.base import ServerConfig
    from ...servers.plex import PlexServer
    from ..settings import ServerMarkersSettings

MARKER_TAG_TYPE = 12
# Plex serves credits starting 2 s later than stored and non-final credits ending 2 s earlier (``shown_by_plex``).
CREDITS_SERVE_SHIFT_MS = 2_000
FINAL_TOLERANCE_MS = 2_000
INTRO_JSON_VERSION = 5
CREDITS_JSON_VERSION = 4
SAME_HOST_PATH_ADVICE = (
    "Mount the exact folder Plex uses, on the same machine "
    "(on unRAID, the same /mnt/cache or /mnt/user path Plex uses)."
)
# The default for how long one write() waits for locks in total (this process's lock on the database, then Plex's
# write lock) before giving up; a job then tries the file again a few minutes later. capability() allows this twice:
# once for the lock probe, once for its read-only checks after the Plex calls. It is a job's wait: another program
# writing to Plex's database (a Kometa-style tool) was observed holding its write lock 30.8 s, past the 30 s this was.
# A caller that must answer sooner passes its own ``db_timeout_s`` (the Inspector's publish).
BUSY_TIMEOUT_S = 120.0

# The oldest Plex release the direct database writers (loudness, chapter registration) were proven on. There is no
# upper limit: each writer checks the exact tables and columns it uses before writing and reads its result back through
# Plex's API afterwards, which is what catches a newer Plex storing things differently (Intro & Credits has always
# written without a version limit). 1.43.5 and 1.43.6 were compared against 1.43.4 and match.
MIN_PMS_VERSION = (1, 43, 4)
MIN_PMS_LABEL = ".".join(map(str, MIN_PMS_VERSION))
# Plex's /identity version: four numbers and an optional build hash, e.g. ``1.43.6.11212-fa660d0cd``.
_PMS_VERSION_RE = re.compile(r"([0-9]+)\.([0-9]+)\.([0-9]+)\.[0-9]+(?:-[A-Za-z0-9]+)?")


def _pms_release(version: object) -> tuple[int, int, int] | None:
    """The ``(major, minor, patch)`` of a version as Plex's ``/identity`` reports it, or None when it doesn't parse."""
    match = _PMS_VERSION_RE.fullmatch(version) if isinstance(version, str) else None
    return (int(match[1]), int(match[2]), int(match[3])) if match else None


# Added to a refusal because Plex's database differs from what a writer uses: the likely cause is a newer Plex.
NEWER_PLEX_HINT = "If Plex was updated recently, check for a newer version of this app."


def pms_version_refusal(feature: str, version: object) -> str:
    """The message refusing ``feature`` on a Plex that fails :func:`is_supported_pms_version`.

    Args:
        feature: What is refused, as a sentence's subject, e.g. ``"Loudness analysis"``.
        version: Plex's version as ``/identity`` reported it.

    Returns:
        A user-facing sentence naming what to do.
    """
    if _pms_release(version) is None:
        return f"{feature} couldn't read Plex's version. Check the Plex connection, then try again."
    return f"{feature} needs Plex {MIN_PMS_LABEL} or newer. Update Plex."


def is_supported_pms_version(version: object) -> bool:
    """Whether ``version`` (as Plex's ``/identity`` reports it) is ``MIN_PMS_VERSION`` or newer."""
    release = _pms_release(version)
    return release is not None and release >= MIN_PMS_VERSION


# The first Plex database node build that accepts Plex releases from this one on. Nodes before 1.2.2 refuse any Plex
# newer than the ones they were built for (1.2.1 stops at 1.43.6), with their own "only verified" message, so the app
# names the update instead.
NODE_FOR_PMS = {(1, 43, 5): "1.1.2", (1, 43, 6): "1.2.1", (1, 43, 7): "1.2.2"}


def node_needed_for_pms(version: object) -> tuple[str, str]:
    """The Plex release ``version`` belongs to and the node version that accepts it, or ``("", "")`` for any node.

    Args:
        version: Plex's version as ``/identity`` reports it, e.g. ``1.43.6.11212-fa660d0cd``.

    Returns:
        ``(release, node_version)``, e.g. ``("1.44.0", "1.2.2")``.
    """
    release = _pms_release(version)
    if release is None:
        return "", ""
    needed = ""
    for first, node_version in sorted(NODE_FOR_PMS.items()):
        if release >= first:
            needed = node_version
    return (".".join(map(str, release)), needed) if needed else ("", "")


# A job's worker holds a GPU or CPU worker previews need, so its publish waits this long instead, when the job retries a
# write the database refused a few minutes later (the checking stage, which holds no worker, keeps BUSY_TIMEOUT_S).
WORKER_BUSY_TIMEOUT_S = 10.0
# A write whose wait for another program's write lock begins this soon after the previous one gave up waiting for it
# counts the time Plex's database has been busy from where that one started (``_DatabaseLock``).
BUSY_STRETCH_GAP_S = 5.0
# Lock waits run in slices this long, asking between them whether the job was cancelled (``base.cancellable_waits``).
WAIT_SLICE_S = 1.0
WAIT_CANCELLED = "Stopped waiting for Plex's database: the job was cancelled"
# How long the read before detection (``types_not_made_for_file``) waits for the database locks. Asked for every file
# Plex keeps its own markers of, so a busy database means "can't tell" (asked again next run), never a writer's wait.
STALE_READ_WAIT_S = 5.0
# How long a read-only caller trusts a READY file check (database found, local, writable, held open by Plex). Writes and
# ``capability()`` prove it again; only a READY answer is kept.
LOCAL_CHECK_TRUST_S = 60.0
# Per database (``PlexDatabase.trust_key``), not per publisher: a publisher is built for every file, so a cache on it
# never hit. When a READY file check was made, and when a read last found the tested schema.
_ready_file_checks: dict[object, tuple[float, CapabilityReport]] = {}
_schema_read_ok_at: dict[object, float] = {}
_trust_guard = threading.Lock()
# Check servers reads Plex items back one read-only connection each, like a single file's read-back, and leaves this
# process's lock on the database free this long between them, so a write from another job waiting for it gets it.
READ_BACK_PAUSE_S = 0.001
# SQLite's WAL "dead-man switch": every process with the database open holds a read lock on this byte of <db>-shm.
_SHM_DMS_BYTE = 128
# What a Plex database node advertises when it can run ``PlexDatabase.remove_own_rows``, and the node build that
# first does; named in the "update the node" message.
REMOVE_OWN_CAPABILITY = "remove_own_markers"
REMOVE_OWN_AGENT_VERSION = "1.2.3"
# The node build that first reads Plex's own part length (``Part.duration_ms``, ``size``) and sends it, so a publish
# clamps markers to the part of a cut-short file. An older node sends none, so no clamp happens there.
PART_LENGTH_AGENT_VERSION = "1.3.1"
_TYPE_TEXT = {MarkerType.INTRO: "intro", MarkerType.CREDITS: "credits"}
_PART_KEY = {MarkerType.INTRO: "pv:intros", MarkerType.CREDITS: "pv:credits"}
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
# SQLite primary result codes (sqlite3.h): BUSY, LOCKED, PROTOCOL (a transient WAL race) / PERM, IOERR,
# READONLY, CANTOPEN, AUTH, NOTADB / FULL / CORRUPT.
_SQLITE_BUSY_CODES = frozenset({5, 6, 15})
_SQLITE_ACCESS_CODES = frozenset({3, 8, 10, 14, 23, 26})
_SQLITE_FULL = 13
_SQLITE_CORRUPT = 11


class _DatabaseLock:
    """This process's reader/writer lock on one database file, and how long another program has kept its writer waiting.

    Read-only connections hold it shared, so they overlap: SQLite's unix VFS keeps one set of POSIX locks per inode,
    shared by every connection of this process, so one connection closing doesn't drop another's locks. Only the
    ``-shm`` lock probe (``shm_lock_held_elsewhere``) opens and closes a file SQLite doesn't know about, which drops
    them all, and a read-write connection must not run beside a reader; both take it exclusive. Once an exclusive holder
    is waiting (``queue_exclusive``) new shared holders wait behind it, so writers don't starve.

    While an exclusive holder's ``BEGIN IMMEDIATE`` waits for another program's write lock (Plex itself, or a tool
    writing to Plex's database), the lock knows since when. A task of ours that gives up waiting behind that holder
    names the real cause, not the holder. When the holder gives up too, the next write that starts waiting within
    ``BUSY_STRETCH_GAP_S`` counts on from the same start, so every file of one busy stretch says how long it has lasted.
    Only the thread holding the lock exclusively writes these fields; a waiter reads them to word its error.
    """

    def __init__(self) -> None:
        self._cond = threading.Condition(threading.Lock())
        self._readers = 0
        self._writer = False
        self._writers_waiting = 0
        self._busy_since: float | None = None
        self._waiting = False
        self._gave_up_at: float | None = None

    def _can_enter(self, shared: bool) -> bool:
        if self._writer:
            return False
        return self._writers_waiting == 0 if shared else self._readers == 0

    def acquire(self, blocking: bool = True, timeout: float = -1, *, shared: bool = False) -> bool:
        """Take the lock, shared or exclusive; ``threading.Lock.acquire`` for the blocking and timeout arguments."""
        with self._cond:
            if not blocking:
                entered = self._can_enter(shared)
            else:
                entered = self._cond.wait_for(lambda: self._can_enter(shared), None if timeout < 0 else timeout)
            if entered:
                if shared:
                    self._readers += 1
                else:
                    self._writer = True
            return entered

    def release(self, *, shared: bool = False) -> None:
        """Give back what ``acquire`` took."""
        with self._cond:
            if shared:
                self._readers -= 1
            else:
                self._writer = False
            self._cond.notify_all()

    def queue_exclusive(self) -> None:
        """An exclusive holder starts waiting: new shared holders wait behind it until ``dequeue_exclusive``."""
        with self._cond:
            self._writers_waiting += 1

    def dequeue_exclusive(self) -> None:
        """The exclusive holder stopped waiting (it got the lock or gave up)."""
        with self._cond:
            self._writers_waiting -= 1
            self._cond.notify_all()

    def locked(self) -> bool:
        """Whether anyone holds the lock, shared or exclusive."""
        with self._cond:
            return self._writer or self._readers > 0

    def plex_busy_for(self, now: float) -> float | None:
        """Seconds another program has kept this database's writes waiting, while it still does (or just did).

        Args:
            now: ``time.monotonic()``.

        Returns:
            None when no write of ours is waiting for another program's write lock, and none gave up on it within the
            last ``BUSY_STRETCH_GAP_S``.
        """
        since, waiting, gave_up_at = self._busy_since, self._waiting, self._gave_up_at
        if since is None:
            return None
        if waiting or (gave_up_at is not None and now - gave_up_at <= BUSY_STRETCH_GAP_S):
            return now - since
        return None

    def start_waiting_for_plex(self) -> float:
        """Mark the holder as waiting for another program's write lock.

        Returns:
            When the busy stretch this wait belongs to began (``time.monotonic()``).
        """
        now = time.monotonic()
        if self.plex_busy_for(now) is None:
            self._busy_since = now
        self._waiting = True
        return self._busy_since if self._busy_since is not None else now

    def stop_waiting_for_plex(self, *, gave_up: bool) -> None:
        """The holder's wait ended: it got the write lock (the stretch is over), or gave up on it."""
        self._waiting = False
        if gave_up:
            self._gave_up_at = time.monotonic()
        else:
            self._busy_since = self._gave_up_at = None


_path_locks: dict[object, _DatabaseLock] = {}
_path_locks_guard = threading.Lock()
# Per thread: lock keys of databases this thread has a connection open to (see shm_lock_held_elsewhere), and the
# database lock it holds (``holding``, see ``begin_write``).
_thread_state = threading.local()


# How :func:`plex_busy_error` starts, so a caller that waited in several requests can tell it from "another task".
PLEX_BUSY_PREFIX = "Plex's database was busy (held by another program)"


def plex_busy_error(seconds: float) -> DatabaseBusyError:
    """The failure of a write that gave up because another program kept Plex's database locked.

    Args:
        seconds: How long that program has kept this app's writes waiting.

    Returns:
        The error, UNREACHABLE like any lock wait that ran out.
    """
    return DatabaseBusyError(
        f"{PLEX_BUSY_PREFIX} for {max(1, round(seconds))} s; {NEXT_RUN}",
        state=Capability.UNREACHABLE,
    )


def unwritable_message(details: dict, *, node: bool = False) -> str:
    """Why Plex's database can't be written, from the file check's facts: the user to run as, or a read-only folder.

    A writer that already is the database's owner gets "read-only": telling it to run as that user would send the
    user after a fix that is already in place (a ``:ro`` mount, a read-only folder).

    Args:
        details: The file check's ``unwritable``, ``writer_uid`` and ``db_owner_uid``.
        node: Whether the Plex database node ran the check (it, not this app, is the writer).

    Returns:
        The sentence the file check reports.
    """
    who = "The Plex database node" if node else "This app"
    paths = ", ".join(str(p) for p in details.get("unwritable") or ())
    writer = str(details.get("writer_uid") or "unknown")
    owner = str(details.get("db_owner_uid") or "unknown")
    if writer == owner and writer != "unknown":
        return (
            f"{who} (user {writer}) can't write {paths}, though it runs as the user that owns Plex's database: the "
            "folder is read-only. Make it writable (in Docker, mount Plex's config folder without :ro)."
        )
    run = "Run the node as" if node else "Run it with"
    return f"{who} (user {writer}) can't write {paths}. {run} the user that owns Plex's database (user {owner})."


def node_wording(report: CapabilityReport) -> CapabilityReport:
    """The database file check's refusal, said about the Plex database node that ran it rather than about this app.

    ``LocalPlexDb.file_checks`` runs wherever the database is, but its wording is written from this app's side ("This
    app must run on the same machine as Plex", "This app (user N) can't write ..."). Through a node that side is the
    node, so the untouched wording tells the user to change or move the app: the one thing the node exists to avoid.

    Args:
        report: What the node's file check answered.

    Returns:
        The same state and details with the node's wording; ``report`` itself when its wording names nobody.
    """
    details = report.details
    # The facts below are whatever the node sent: each sentence stays one line of relayed length however many paths
    # or characters came.
    if report.state is Capability.NEEDS_LOCAL_DB and "fs_type" in details:
        fs_type = relayed_text(str(details.get("fs_type") or ""))
        where = (
            f"Plex's database is on a network share ({fs_type}) where the Plex database node runs."
            if is_network_filesystem(fs_type)
            else "Plex's database is on a filesystem the Plex database node doesn't recognise as a local disk "
            f"({fs_type or 'unknown'})."
        )
        return CapabilityReport(
            report.state,
            f"{where} Give the node Plex's config folder from a local disk of the Plex machine (in Docker, mount "
            "it from one); Plex stays read-only.",
            details,
        )
    if report.state is Capability.MISCONFIGURED and details.get("unwritable"):
        return CapabilityReport(report.state, relayed_text(unwritable_message(details, node=True)), details)
    if report.state is Capability.MISCONFIGURED and details.get("missing_db_path"):
        # The path is the node's, not this app's: said bare, it reads as a folder to fix on this app's side.
        agent_info = details.get("agent")
        agent: dict = agent_info if isinstance(agent_info, dict) else {}
        who = str(agent.get("name") or "") or (f"at {agent['url']}" if agent.get("url") else "")
        node = f"The Plex database node {who}" if who else "The Plex database node"
        return CapabilityReport(
            report.state,
            relayed_text(
                f"{node} doesn't find Plex's database at {details['missing_db_path']} on its machine. Give the node "
                "Plex's own config folder."
            ),
            details,
        )
    if report.state is Capability.UNREACHABLE and details.get("lock_holder") is False:
        return CapabilityReport(
            report.state,
            "Plex doesn't have its database open through the folder the Plex database node was given (Plex is "
            "stopped, or the node sees a different path to the file). Nothing is written while Plex isn't running.",
            details,
        )
    return report


def report_of_failure(exc: PublishError, default: Capability, details: dict | None = None) -> CapabilityReport:
    """The capability report of a check that failed with ``exc``.

    A busy database stays one through the report (``details["db_busy"]``): ``write()`` raises it again as a
    ``DatabaseBusyError`` and the pipeline treats a busy capability check like a busy write, so the job retries the file
    instead of skipping it, and the answer isn't reused for the job's next files.

    Args:
        exc: The failure.
        default: The state when ``exc`` carries none.
        details: The report's details so far.

    Returns:
        The report.
    """
    busy = {"db_busy": True} if isinstance(exc, DatabaseBusyError) else {}
    return CapabilityReport(exc.state or default, str(exc), {**(details or {}), **busy})


def raise_unless_ready(report: CapabilityReport) -> None:
    """Raise a failed check's report as the failure it stands for: the inverse of :func:`report_of_failure`.

    Args:
        report: What the check found.

    Raises:
        DatabaseBusyError: The check gave up on a busy database, so the caller tries again later.
        PublishError: The check found another problem, whose state it carries.
    """
    if not report.ready:
        failure = DatabaseBusyError if report.details.get("db_busy") else PublishError
        raise failure(report.message, state=report.state)


def beside_another_plex(url: str, server_name: str, written: str, name: str = "") -> str:
    """The refusal of a Plex database node beside a different Plex than the server (a mistyped address).

    Args:
        url: The node's address.
        server_name: The server's name.
        written: What would have gone into the wrong database ("markers").
        name: The node's name ("" for one without).
    """
    where = f"at {url or 'this address'}"
    return (
        f"The Plex database node {f'{name} {where}' if name else where} is next to a different Plex server than "
        f"{server_name or 'this one'}. Check the address: {written} would have gone into the wrong database."
    )


def plex_db_path(plex_config_folder: str) -> str:
    """Library DB path under the "Plex Media Server" folder the app already uses for previews."""
    return os.path.join(plex_config_folder, "Plug-in Support", "Databases", "com.plexapp.plugins.library.db")


def plex_blobs_db_path(plex_config_folder: str) -> str:
    """Plex's blobs database (where voice activity is stored), beside the library database."""
    return os.path.join(plex_config_folder, "Plug-in Support", "Databases", "com.plexapp.plugins.library.blobs.db")


def plex_machine_identifier(plex_config_folder: str) -> str:
    """Plex's own server id (``ProcessedMachineIdentifier``) for the Plex whose config folder this is, or "".

    Plex writes it into ``Preferences.xml`` in that folder; Plex on Windows keeps it in the registry instead
    (``winplatform.plex_machine_identifier``), and Plex on macOS in a property list
    (``macplatform.plex_machine_identifier``). No database is opened.

    Args:
        plex_config_folder: The "Plex Media Server" folder as this process sees it.

    Returns:
        The identifier, or "" when it can't be read.
    """
    if _PLEX_PREFS_IN_REGISTRY:
        found = _winplatform().plex_machine_identifier(plex_config_folder)
        if found:
            return found
    if _PLEX_PREFS_IN_PLIST:
        found = _macplatform().plex_machine_identifier(plex_config_folder)
        if found:
            return found
    try:
        root = ET.parse(
            os.path.join(plex_config_folder, "Preferences.xml"),
            forbid_dtd=True,
            forbid_entities=True,
            forbid_external=True,
        ).getroot()
    except (OSError, ET.ParseError, DefusedXmlException):
        return ""
    return str(root.get("ProcessedMachineIdentifier") or "")


def _lock_key(db_path: str) -> object:
    # The file's identity, so bind-mount aliases and symlinks share one lock; realpath when it can't be stat'ed.
    try:
        st = os.stat(db_path)
    except OSError:
        return os.path.realpath(db_path)
    return (st.st_dev, st.st_ino)


def _db_lock(db_path: str) -> _DatabaseLock:
    """This process's lock for one database file.

    Closing any descriptor on a file drops every POSIX lock the process holds on it, including the locks of our own
    open SQLite connection. The lock probe opens and closes ``<db>-shm``, so it holds this lock exclusively, and every
    connection to the database holds it for its whole life: read-only ones shared, read-write ones exclusive.
    Concurrent read-only connections are safe: each connection has its own descriptor, but SQLite shares the lock
    bookkeeping per inode and defers closing a descriptor while another connection holds a lock.
    """
    key = _lock_key(db_path)
    with _path_locks_guard:
        return _path_locks.setdefault(key, _DatabaseLock())


@contextlib.contextmanager
def _holding_db_lock(db_path: str, deadline: float, *, shared: bool = False) -> Iterator[None]:
    """Hold this process's lock on the database until ``deadline`` at the latest.

    Waits in ``WAIT_SLICE_S`` slices, so a cancelled job (``base.cancellable_waits``) stops within one.

    Args:
        db_path: The database file.
        deadline: ``time.monotonic()`` value to stop waiting at.
        shared: Hold it beside other shared holders (a read-only connection) instead of alone.

    Raises:
        DatabaseBusyError: The lock wasn't free in time. When its holder was itself waiting for another program's write
            lock, the error says so and for how long (``plex_busy_error``): that, not our own task, is the cause.
        PublishError: The job was cancelled while waiting (no state: nothing about the server).
        RuntimeError: This thread already holds this database's lock (in any mode); nesting would deadlock a writer
            and let a lock probe drop the outer connection's POSIX locks.
    """
    lock = _db_lock(db_path)
    held_locks = _thread_state.__dict__.setdefault("held", set())
    if lock in held_locks:
        raise RuntimeError("This thread already holds this Plex database's lock; do not nest database connections")
    if not shared:
        lock.queue_exclusive()
    try:
        while not lock.acquire(timeout=max(0.0, min(WAIT_SLICE_S, deadline - time.monotonic())), shared=shared):
            if time.monotonic() >= deadline:
                busy_for = lock.plex_busy_for(time.monotonic())
                if busy_for is not None:
                    raise plex_busy_error(busy_for)
                raise DatabaseBusyError(
                    f"Another task is still using this Plex database; {NEXT_RUN}",
                    state=Capability.UNREACHABLE,
                )
            if wait_cancelled():
                raise PublishError(WAIT_CANCELLED)
    finally:
        if not shared:
            lock.dequeue_exclusive()
    held_before = getattr(_thread_state, "holding", None)
    _thread_state.holding = lock
    held_locks.add(lock)
    try:
        yield
    finally:
        held_locks.discard(lock)
        _thread_state.holding = held_before
        lock.release(shared=shared)


def shm_lock_held_elsewhere(db_path: str, *, deadline: float | None = None) -> bool:
    """Whether another process has ``db_path`` open in WAL mode through this very file.

    Takes this process's lock on the database, so it never runs while one of our connections to it is open.

    Args:
        db_path: The database file.
        deadline: ``time.monotonic()`` value to stop waiting for that lock at (default: ``BUSY_TIMEOUT_S`` from now).

    Returns:
        True when some other process holds SQLite's dead-man-switch read lock on ``<db>-shm``.

    Raises:
        PublishError: UNREACHABLE when the lock wasn't free before the deadline.
        RuntimeError: Called while this thread has a connection to the database open.
    """
    if _lock_key(db_path) in getattr(_thread_state, "open", set()):
        raise RuntimeError("Lock probe inside an open connection to the same database would drop its locks")
    with _holding_db_lock(db_path, time.monotonic() + BUSY_TIMEOUT_S if deadline is None else deadline):
        return _shm_dms_locked_elsewhere(db_path)


def _winplatform() -> ModuleType:
    # Imported on Windows only: the node server package never loads in the app's (Linux) web process.
    from ...nodes.server import winplatform

    return winplatform


def _macplatform() -> ModuleType:
    # Imported on macOS only, like _winplatform.
    from ...nodes.server import macplatform

    return macplatform


def _flock_request(lock_type: int, start: int, length: int) -> bytes:
    """A ``struct flock`` asking about ``length`` bytes from ``start`` in the file, in this platform's layout."""
    if _FLOCK_FORMAT == "qqihh":
        return struct.pack(_FLOCK_FORMAT, start, length, 0, lock_type, os.SEEK_SET)
    return struct.pack(_FLOCK_FORMAT, lock_type, os.SEEK_SET, start, length, 0)


def _flock_type(answer: bytes) -> int:
    """The ``l_type`` of a ``struct flock`` F_GETLK filled in."""
    fields = struct.unpack(_FLOCK_FORMAT, answer)
    return fields[3] if _FLOCK_FORMAT == "qqihh" else fields[0]


def _shm_dms_locked_elsewhere(db_path: str) -> bool:
    if sys.platform == "win32":
        # None (neither Restart Manager nor the lock could tell) proves nothing, like a failed F_GETLK below.
        return _winplatform().plex_holds_db(db_path) is True
    try:
        fd = os.open(f"{db_path}-shm", os.O_RDONLY | os.O_CLOEXEC)
    except OSError:
        return False
    try:
        lock_type = _flock_type(fcntl.fcntl(fd, fcntl.F_GETLK, _flock_request(fcntl.F_WRLCK, _SHM_DMS_BYTE, 1)))
    except OSError:
        return False
    finally:
        os.close(fd)
    return lock_type != fcntl.F_UNLCK


def _linux_plex_on_a_mac(db_path: str) -> str:
    """On macOS, the Preferences.xml in the Plex folder holding ``db_path``, or "".

    Plex for macOS keeps its preferences in a property list. A Preferences.xml means a Linux Plex (in Docker Desktop,
    OrbStack or a VM) whose folder is shared into macOS: its SQLite locks live in the VM, where this node's lock probe
    can't be trusted to see them.
    """
    if not _PLEX_PREFS_IN_PLIST:
        return ""
    folder = os.path.dirname(os.path.dirname(os.path.dirname(db_path)))
    prefs = os.path.join(folder, "Preferences.xml")
    return prefs if os.path.isfile(prefs) else ""


def _this_user() -> str:
    """Who this process writes as: the uid, or the Windows user name (a Windows file has no owner uid)."""
    return _winplatform().current_user() if sys.platform == "win32" else str(os.geteuid())


def _file_owner(path: str) -> str:
    """Who owns ``path``, in :func:`_this_user`'s terms; "unknown" when it can't be read."""
    if sys.platform == "win32":
        return _winplatform().file_owner(path) or "unknown"
    with contextlib.suppress(OSError):
        return str(os.stat(path).st_uid)
    return "unknown"


def publish_error_from_sqlite(exc: sqlite3.Error) -> PublishError:
    """Map a SQLite failure to a ``PublishError`` whose state the UI can explain.

    Intro & Credits, loudness, chapters and Library Health all get these, in this app or on a Plex database node, so
    none names a feature, nor this app as what opened the file.

    Args:
        exc: The SQLite exception.

    Returns:
        UNREACHABLE for busy/locked (a ``DatabaseBusyError``, which a job tries again a few minutes later),
        MISCONFIGURED for files we can't open or write, UNSUPPORTED_SCHEMA otherwise.
    """
    code = getattr(exc, "sqlite_errorcode", None)  # Python 3.11+
    text = str(exc)
    if isinstance(code, int):
        primary = code & 0xFF
        busy, full, damaged = primary in _SQLITE_BUSY_CODES, primary == _SQLITE_FULL, primary == _SQLITE_CORRUPT
        access = primary in _SQLITE_ACCESS_CODES
    else:
        lowered = text.lower()
        busy = any(w in lowered for w in ("locked", "busy", "locking protocol"))
        full, damaged = "disk is full" in lowered, "malformed" in lowered
        access = any(w in lowered for w in ("readonly", "unable to open", "permission", "not a database", "i/o"))
    if busy:
        return DatabaseBusyError(
            f"Plex is busy writing its database; {NEXT_RUN} ({text})", state=Capability.UNREACHABLE
        )
    if full:
        return PublishError(
            f"Disk full: Plex's database can't take any writes ({text})", state=Capability.MISCONFIGURED
        )
    if damaged:
        return PublishError(
            f"Database damaged: Plex's database needs repairing before this app can use it ({text})",
            state=Capability.MISCONFIGURED,
        )
    if access:
        return PublishError(f"Plex's database file can't be opened or written ({text})", state=Capability.MISCONFIGURED)
    return PublishError(
        f"Plex's database returned an unexpected error ({text})",
        state=Capability.UNSUPPORTED_SCHEMA,
    )


def _plex_quote(value: str) -> str:
    # Matches Plex's own encoder: everything but alphanumerics and -_~ is %-escaped, including "." (verified
    # byte-for-byte against every extra_data row of media_parts, media_items, metadata_items, media_streams and
    # taggings in a Plex 1.43.4 DB, and of media_parts, media_items and marker taggings in a production DB: 517,476
    # rows).
    return urllib.parse.quote(value, safe="").replace(".", "%2E")


def _url_form(d: dict[str, str]) -> str:
    # With no fields left this is "", which is what Plex's own rollback of an emptied JSON part
    # (extra_data ->> 'url' of {"url":""}) writes, and reads back as no fields in either form. Plex itself leaves an
    # empty part NULL (production: 55 of them, no "" anywhere), but nothing reads the form of an empty part: the next
    # write that puts a key back writes JSON, exactly as it does over NULL.
    return "&".join(f"{_plex_quote(k)}={_plex_quote(d[k])}" for k in sorted(d) if k != "url")


def encode_extra_data(d: dict[str, str], *, url_form: bool = False) -> str:
    """Serialise an extra_data dict the way Plex does, in either of the two forms Plex stores.

    The JSON form, Plex's usual one since its 2023-09 schema migration, is compact JSON with sorted keys and a trailing
    ``url`` field holding the URL-encoded form of the other fields. The URL-encoded form alone (``k=v&k=v``, sorted
    keys, no ``url`` field) is the format before that migration, and what its rollback (``extra_data ->> 'url'``)
    turns a row back into. PMS 1.43.4 still writes it: its one-time credits ``final`` migration, run at a new
    database's first weekly optimize, rewrote the 24 parts it changed in this form.

    Args:
        d: The fields; a ``url`` field is ignored and rebuilt.
        url_form: Write the URL-encoded form instead of JSON.

    Returns:
        The extra_data text.
    """
    if url_form:
        return _url_form(d)
    ordered = {k: d[k] for k in sorted(d) if k != "url"}
    ordered["url"] = _url_form(ordered)
    return json.dumps(ordered, separators=(",", ":"), ensure_ascii=False)


def _unique_extra_fields(pairs: list[tuple[str, object]]) -> dict[str, object]:
    fields = {}
    for key, value in pairs:
        if key in fields:
            raise ValueError("Duplicate Plex extra_data key")
        fields[key] = value
    return fields


_JSON_STRING = re.compile(r'"(?:[^"\\]|\\[\s\S])*"')
_JSON_KEY_END = re.compile(r"[ \t\r\n]*:")


def _escape_native_title_controls(extra: str) -> str:
    """Escape only Plex's observed raw title characters; leave JSON validation strict."""
    current_key = None
    repaired = False

    def escape(match: re.Match[str]) -> str:
        nonlocal current_key, repaired
        token = match.group()
        if _JSON_KEY_END.match(extra, match.end()):
            current_key = json.loads(token)
            return token
        if not any(ord(char) < 32 for char in token):
            return token
        if current_key != "ma:title":
            raise ValueError("Raw control outside Plex title")
        result = []
        index = 0
        while index < len(token):
            char = token[index]
            if char == "\\":
                if index + 1 == len(token) or ord(token[index + 1]) < 32:
                    raise ValueError("Invalid JSON escape in Plex title")
                result.append(token[index : index + 2])
                index += 2
                continue
            result.append(f"\\u{ord(char):04x}" if ord(char) < 32 else char)
            index += 1
        repaired = True
        return "".join(result)

    escaped = _JSON_STRING.sub(escape, extra)
    if not repaired:
        raise ValueError("No compatible raw Plex title character")
    return escaped


def decode_extra_data(extra: str | None) -> tuple[dict[str, str], bool]:
    """Read extra_data in either form Plex stores (see ``encode_extra_data``).

    Markers, loudness and voice activity all read it here, so no refusal names a feature.

    Plex sometimes leaves literal control characters in ``ma:title``. That one
    compatibility case requires an agreeing URL mirror before preserving the
    characters as canonical JSON escapes; other malformed JSON remains refused.

    Args:
        extra: The stored text; None or "" is no fields.

    Returns:
        The fields (the JSON form's ``url`` field included) and whether ``extra`` is the URL-encoded form.

    Raises:
        PublishError: UNSUPPORTED_SCHEMA when ``extra`` is JSON but not an object of text values, or is not text
            ``encode_extra_data`` writes back byte for byte in the URL-encoded form (so a part is only ever rewritten
            in a form Plex itself wrote).
    """
    if not extra:
        return {}, False
    if extra.startswith("{"):
        repaired = False
        try:
            try:
                parsed = json.loads(extra, object_pairs_hook=_unique_extra_fields)
            except json.JSONDecodeError:
                parsed = json.loads(_escape_native_title_controls(extra), object_pairs_hook=_unique_extra_fields)
                repaired = True
        except ValueError as exc:
            raise PublishError("Plex extra_data is not valid JSON", state=Capability.UNSUPPORTED_SCHEMA) from exc
        if not isinstance(parsed, dict):
            raise PublishError("Plex extra_data is not a JSON object", state=Capability.UNSUPPORTED_SCHEMA)
        if any(not isinstance(v, str) for v in parsed.values()):
            raise PublishError("Plex extra_data holds a non-text value", state=Capability.UNSUPPORTED_SCHEMA)
        if repaired:
            try:
                if any(not key or any(ord(char) < 32 for char in key) for key in parsed):
                    raise ValueError("Invalid Plex extra_data key")
                # A second independently encoded copy must prove the compatibility
                # read preserved every value, including the literal title character.
                if parsed.get("url") != _url_form(parsed) or json.loads(encode_extra_data(parsed)) != parsed:
                    raise ValueError("Plex extra_data URL mirror disagrees")
            except ValueError as exc:
                raise PublishError(
                    "Plex extra_data title cannot be read losslessly",
                    state=Capability.UNSUPPORTED_SCHEMA,
                ) from exc
        return parsed, False
    fields: dict[str, str] | None
    try:
        parsed_fields: dict[str, str] = {}
        for pair in extra.split("&"):
            key, equals, value = pair.partition("=")
            if not equals:
                raise ValueError(pair)
            parsed_fields[urllib.parse.unquote(key, errors="strict")] = urllib.parse.unquote(value, errors="strict")
        fields = parsed_fields
    except ValueError:  # UnicodeDecodeError included
        fields = None
    # Unsorted or repeated keys, another escaping, a url field: not what Plex writes, so not what we'd write back.
    if fields is None or _url_form(fields) != extra:
        raise PublishError(
            "Plex extra_data is in a form this app doesn't know",
            state=Capability.UNSUPPORTED_SCHEMA,
        )
    return fields, True


def shown_by_plex(markers: Iterable[Marker]) -> list[Marker]:
    """The markers as Plex can show them: no credits in the first ``CREDITS_SERVE_SHIFT_MS``.

    Plex plays credits that much later than their stored start, and stores none before 0. Compared with the times
    decided, credits typed at 1 s would read back at 2 s, and be rewritten on every job as somebody else's.

    Args:
        markers: Decided markers of any type.

    Returns:
        The markers in the same order: credits starting sooner start there, and credits over by then are left out.
    """
    shown = []
    for marker in markers:
        if marker.type is MarkerType.CREDITS and marker.start_ms < CREDITS_SERVE_SHIFT_MS:
            if marker.end_ms <= CREDITS_SERVE_SHIFT_MS:
                continue
            marker = replace(marker, start_ms=CREDITS_SERVE_SHIFT_MS)
        shown.append(marker)
    return shown


def _is_final(marker: Marker, duration_ms: int) -> bool:
    return marker.end_ms >= duration_ms - FINAL_TOLERANCE_MS


def _stored_times(marker: Marker, duration_ms: int | None) -> tuple[int, int, bool]:
    if marker.type is not MarkerType.CREDITS:
        return marker.start_ms, marker.end_ms, False
    if duration_ms is None or duration_ms <= 0:
        # Without a duration every credits marker would look "final", and Plex would skip straight past the end.
        raise PublishError("The file's duration is unknown, so credits markers can't be written to Plex")
    final = _is_final(marker, duration_ms)
    start = max(0, marker.start_ms - CREDITS_SERVE_SHIFT_MS)
    end = marker.end_ms if final else marker.end_ms + CREDITS_SERVE_SHIFT_MS
    return start, end, final


def _tagging_extra(marker: Marker, final: bool) -> str:
    if marker.type is MarkerType.INTRO:
        return encode_extra_data({"pv:version": str(INTRO_JSON_VERSION)})
    fields = {"pv:version": str(CREDITS_JSON_VERSION)}
    if final:
        fields["pv:final"] = "1"
    return encode_extra_data(fields)


def _served_times(mtype: MarkerType, start: int, end: int, final: bool) -> tuple[int, int]:
    """What Plex serves for a stored marker: the inverse of ``_stored_times``, needing no file duration."""
    if mtype is not MarkerType.CREDITS:
        return start, end
    return start + CREDITS_SERVE_SHIFT_MS, end if final else end - CREDITS_SERVE_SHIFT_MS


def _row_is_final(extra_data: str | None) -> bool:
    try:
        fields = decode_extra_data(extra_data)[0]
    except PublishError:
        return False  # never seen in a Plex database so far: read as not final
    return fields.get("pv:final") == "1"


def _is_final_entry(entry: dict) -> bool:
    # Plex's JSON writer stores true; its credits final migration stores 1.
    final = entry.get("final")
    return final is True or (type(final) is int and final == 1)


def _row_served(row: _TaggingRow, mtype: MarkerType) -> tuple[int, int, bool]:
    """``(start, end, final)`` of one taggings row of a type, in served times."""
    final = _row_is_final(row.extra_data)
    return *_served_times(mtype, row.time_offset, row.end_time_offset, final), final


def _rows_served_with_final(rows: list[_TaggingRow], mtype: MarkerType) -> list[tuple[int, int, bool]]:
    """``(start, end, final)`` per taggings row of a type, in served times."""
    return sorted(_row_served(r, mtype) for r in rows if r.text == _TYPE_TEXT[mtype])


def _rows_served(rows: list[_TaggingRow], mtype: MarkerType) -> list[tuple[int, int]]:
    """``(start, end)`` per taggings row of a type, in served times."""
    return [(start, end) for start, end, _final in _rows_served_with_final(rows, mtype)]


def _served_of(markers: list[Marker] | tuple[Marker, ...], mtype: MarkerType) -> list[tuple[int, int]]:
    return sorted((m.start_ms, m.end_ms) for m in markers if m.type is mtype)


def _served_with_final(
    markers: list[Marker] | tuple[Marker, ...], mtype: MarkerType, duration_ms: int | None
) -> list[tuple[int, int, bool]]:
    """``(start, end, final)`` per marker of a type, in served times, with the ``final`` flag this duration gives."""
    return sorted((m.start_ms, m.end_ms, _stored_times(m, duration_ms)[2]) for m in markers if m.type is mtype)


def _part_entries(mtype: MarkerType, value: str | None) -> list[tuple[int, int, bool]] | None:
    """``(start, end, final)`` per entry of a stored ``pv:intros``/``pv:credits`` value, in served times; None if
    unreadable."""
    try:
        entries = json.loads(cast(str, value))["MediaPartMarkersArray"]["MediaPartMarker"]
        out = []
        for e in entries:
            final = _is_final_entry(e)
            out.append((*_served_times(mtype, int(e["startTimeOffset"]), int(e["endTimeOffset"]), final), final))
        return sorted(out)
    except (ValueError, KeyError, TypeError, AttributeError):
        return None


def _part_served(mtype: MarkerType, value: str | None) -> list[tuple[int, int]] | None:
    """Served times in a stored ``pv:intros``/``pv:credits`` value, each with its own ``final``; None if unreadable."""
    entries = _part_entries(mtype, value)
    return None if entries is None else [(start, end) for start, end, _final in entries]


def _stored_row(marker: Marker, duration_ms: int | None) -> tuple[int, int, str]:
    """``(time_offset, end_time_offset, extra_data)`` of the taggings row we write for a marker."""
    start, end, final = _stored_times(marker, duration_ms)
    return start, end, _tagging_extra(marker, final)


def _part_payload(mtype: MarkerType, markers: list[Marker], duration_ms: int | None) -> str:
    """The ``pv:intros``/``pv:credits`` value we write for a type."""
    entries = []
    for m in markers:
        start, end, final = _stored_times(m, duration_ms)
        entry: dict[str, object] = {"startTimeOffset": start, "endTimeOffset": end}
        if final:
            entry["final"] = True
        entries.append(entry)
    payload = {
        "MediaPartMarkersArray": {
            "attributeName": "intros" if mtype is MarkerType.INTRO else "credits",
            "version": INTRO_JSON_VERSION if mtype is MarkerType.INTRO else CREDITS_JSON_VERSION,
            "MediaPartMarker": entries,
        }
    }
    return json.dumps(payload, separators=(",", ":"))


def _check_marker_array(key: str, value: object) -> None:
    """Raise unless a stored ``pv:intros``/``pv:credits`` value is the tested shape and version (empty = cleared)."""
    if value == "":
        return
    attribute, version = ("intros", INTRO_JSON_VERSION) if key == "pv:intros" else ("credits", CREDITS_JSON_VERSION)
    try:
        arr = json.loads(cast(str, value))["MediaPartMarkersArray"]
        found_attribute, found_version = arr.get("attributeName"), arr.get("version")
    except (ValueError, KeyError, TypeError, AttributeError) as exc:
        raise PublishError(
            f"Plex {key} data has an unknown shape; not writing markers.", state=Capability.UNSUPPORTED_SCHEMA
        ) from exc
    if found_attribute != attribute or found_version != version:
        raise PublishError(
            f"Plex stores {attribute} markers as {found_attribute} version {found_version} (tested: {version}); "
            "not writing markers.",
            state=Capability.UNSUPPORTED_SCHEMA,
        )


def merge_part_extra_data(
    existing: str | None,
    wanted: list[Marker],
    managed: set[MarkerType],
    duration_ms: int | None,
    *,
    previous: list[Marker] | tuple[Marker, ...] = (),
    refresh_final: frozenset[MarkerType] = frozenset(),
) -> str:
    """Rewrite ``pv:intros``/``pv:credits`` for managed types, keep every other key and the part's form.

    Args:
        existing: The part's current ``extra_data`` in either of Plex's forms (see ``encode_extra_data``), written back
            in the same form (JSON, with a rebuilt ``url``, when None or empty).
        wanted: Markers to show, in served times.
        managed: Types we set or remove on this item.
        duration_ms: File duration, for credits' "runs to the end" flag.
        previous: Markers we published before. A managed type without wanted markers loses its key only while the
            key still serves exactly these times (compared in served time, so a changed duration doesn't matter); a
            value Plex re-detected since stays.
        refresh_final: Types whose value is also rewritten when it serves the wanted times with another ``final``
            flag than ``duration_ms`` gives (see ``_refresh_final_types``). Other values serving the wanted times
            stay byte for byte.

    Returns:
        The new ``extra_data`` string.

    Raises:
        PublishError: existing extra_data is in neither of Plex's forms (see ``decode_extra_data``), or holds marker
            data of an untested shape/version.
    """
    d, url_form = decode_extra_data(existing)
    for key in _PART_KEY.values():
        if key in d:
            _check_marker_array(key, d[key])
    for mtype in (MarkerType.INTRO, MarkerType.CREDITS):
        if mtype not in managed:
            continue
        key = _PART_KEY[mtype]
        of_type = [m for m in wanted if m.type is mtype]
        if of_type:
            stale_final = mtype in refresh_final and _part_entries(mtype, d.get(key)) != _served_with_final(
                of_type, mtype, duration_ms
            )
            if _part_served(mtype, d.get(key)) != _served_of(of_type, mtype) or stale_final:
                d[key] = _part_payload(mtype, of_type, duration_ms)
            continue
        ours_before = [m for m in previous if m.type is mtype]
        # Removing the key (not writing "") lets Plex's own non-forced detection analyse the part again.
        if ours_before and _part_served(mtype, d.get(key)) == _served_of(ours_before, mtype):
            del d[key]
    return encode_extra_data(d, url_form=url_form)


def _rating_key(item_id: str) -> int:
    bare = bare_rating_key(item_id)
    if bare is None:
        raise ItemNotFoundError(f"{item_id!r} is not a Plex item id")
    return int(bare)


class Part(NamedTuple):
    id: int
    media_item_id: int
    file: str
    extra_data: str | None
    proxy_type: int | None
    # When the part last changed, in seconds since the epoch: the file's mtime (Plex leaves ``created_at`` empty).
    updated_at: int | None = None
    # How long Plex measured the part's file to be, in ms (``media_items.duration``); None or 0 when it has no length.
    duration_ms: int | None = None
    # The size of the file Plex measured, in bytes (``media_parts.size``); None or 0 when unknown.
    size: int | None = None


def _fit_to_server_length(
    wanted: list[Marker],
    parts: list[Part],
    calling_part_ids: frozenset[int],
    file_duration_ms: int | None,
    file_size: int | None,
) -> list[Marker]:
    """The markers Plex can show for an item whose file it measured much shorter than the length the file states (a
    cut-short download): credits past Plex's end are left out, and those running past it end there. Plex's end is the
    longest length among the parts being published, and only where that part's size is the file's size now (Plex's
    length of a file since replaced is stale). Nothing changes when Plex has no length, can't say which file it
    measured, or agrees.
    """
    if not file_size:
        return wanted
    server_ms = max((p.duration_ms or 0 for p in parts if p.id in calling_part_ids and p.size == file_size), default=0)
    if not server_ms or not is_cut_short(server_ms / 1000.0, (file_duration_ms or 0) / 1000.0):
        return wanted
    fitted = fit_markers_to_end([m for m in wanted if m.type is MarkerType.CREDITS], server_ms)
    return [m for m in wanted if m.type is not MarkerType.CREDITS] + fitted


def same_extra_data(a: str | None, b: str | None) -> bool:
    """Same keys and values, ignoring the derived ``url`` field (no rewrite for a byte difference)."""
    if a == b:
        return True
    try:
        da, db = decode_extra_data(a)[0], decode_extra_data(b)[0]
    except PublishError:
        return False
    return {k: v for k, v in da.items() if k != "url"} == {k: v for k, v in db.items() if k != "url"}


def _is_optimized_copy(part: Part) -> bool:
    # Plex's "Optimize" transcodes carry media_items.proxy_type and live under a "Plex Versions" folder. Both must hold:
    # an unknown proxy_type on an ordinary file still takes part in the version agreement.
    return bool(part.proxy_type) and "Plex Versions" in part.file.replace("\\", "/").split("/")


def _version_files(parts: list[Part]) -> tuple[str, ...]:
    """The item's versions as sorted part files, without Plex's optimized copies (they take no part in agreement)."""
    return tuple(sorted(p.file for p in parts if not _is_optimized_copy(p)))


def _same_files(a: list[Part], b: list[Part]) -> bool:
    """The same parts, files and versions (extra_data, the time a part changed, and the length and size Plex measured
    aside: an app older than this code sends none of them)."""

    def blanked(parts: list[Part]) -> list[Part]:
        return [p._replace(extra_data=None, updated_at=None, duration_ms=None, size=None) for p in parts]

    return blanked(a) == blanked(b)


class _TaggingRow(NamedTuple):
    id: int
    index: int  # type: ignore[assignment]  # shadows tuple.index; the column name is the Plex schema's
    text: str
    time_offset: int
    end_time_offset: int
    thumb_url: str | None
    extra_data: str | None
    created_at: int | None = None  # when the row was tagged, in seconds since the epoch


class _Plan(NamedTuple):
    """What one write changes; empty lists mean nothing to do."""

    replaced_texts: list[str]
    inserts: list[tuple[int, str, int, int, str]]  # (index, text, time_offset, end_time_offset, extra_data)
    reindex: list[tuple[int, int]]  # (index, taggings id)
    part_updates: list[tuple[str, int]]  # (extra_data, media_parts id)
    ours: list[Marker]  # the desired markers the item shows as ours after the write (kept types left out)
    kept_types: frozenset[MarkerType]  # types whose rows are Plex's own and stay untouched
    replaced_own: frozenset[MarkerType]  # locked types whose Plex rows this write replaces under "Keep Plex's"
    # Types "Keep Plex's" would have kept but whose Plex rows were made for an earlier file, so ours replace them
    replaced_stale: frozenset[MarkerType] = frozenset()
    deleted_ids: tuple[
        int, ...
    ] = ()  # taggings rows removed one by one (``remove_own_rows``), the rest of their text stays

    @property
    def is_noop(self) -> bool:
        return not (self.replaced_texts or self.deleted_ids or self.reindex or self.part_updates)


def _nothing_to_write(plan: _Plan) -> bool:
    # With nothing of ours to show, other rows (Plex's own) are only renumbered around rows we actually remove.
    return plan.is_noop or not (plan.ours or plan.replaced_texts or plan.part_updates)


def _refresh_final_types(
    parts: list[Part], wanted: list[Marker], duration_ms: int | None, keep_plex: bool
) -> frozenset[MarkerType]:
    """The types whose rows and ``pv:`` key are rewritten when they serve the wanted times with a stale ``final`` flag.

    The flag says whether credits run to the end of the file, and Plex's docs say some apps open their post-play screen
    at the final credits, so a flag left from a version since deleted is put right. Only on an item with one version:
    with several, each version's runtime can give another flag for the same times, and rewriting would flip it back
    on the other version's next run. Only with the file's duration known. Under "Keep Plex's" only for a type the user
    locked: rows serving the wanted times can be Plex's own even when our record lists those times (a write that
    changed nothing still records them), and those rows are never touched — but a locked type's rows are ours whatever
    the setting says. Under "Use ours", Plex's rows with identical times get our flag.
    """
    if not duration_ms or duration_ms <= 0 or len(_version_files(parts)) != 1:
        return frozenset()
    return frozenset(m.type for m in wanted if m.locked or not keep_plex)


def _kept_types(
    rows: list[_TaggingRow],
    wanted: list[Marker],
    prior: list[Marker],
    own_prior: list[Marker],
    kept_before: frozenset[MarkerType],
    keep_plex: bool,
    *,
    limits: FileLimits | None = None,
    stale: frozenset[MarkerType] = frozenset(),
) -> frozenset[MarkerType]:
    """The types whose rows on the item are Plex's own and must stay ("Keep Plex's", ``on_plex_redetect``).

    A type this write would show becomes kept when Plex has rows of it that aren't provably ours: not what we'd write,
    not what we left there (``prior``), not what the calling file left on its item before a merge (``own_prior``).
    That covers Plex's own detection replacing ours, filling a type we removed, and markers already on an item we have
    no record of (a first publish, a reset markers.db, a re-added server): those can't be told from Plex's. Rows that
    already show what we'd write are treated as ours. A kept type stays kept, whatever gets written for the item,
    until Plex has no rows of it left or the server is set to restore ours.

    Never kept: a type whose every row besides ours can't be right for this file (``unusable_server_marker`` against
    ``limits``, e.g. credits that start after the file ends). Plex hasn't really processed this file for it, so ours
    is written. One of Plex's rows that can be right keeps the type, rows and all. Without ``limits`` (an older app
    talking to this node) nothing is checked.

    Not kept either: a type ``stale`` names (its rows were made for an earlier file at this path,
    ``_types_not_made_for_file``) when this write has an answer of ours for it. Without one, Plex's rows stay: close
    is better than nothing.

    Locks are not read here: this answers only what the **setting** would keep. ``_plan`` takes the types the user
    locked back out of the answer, since a locked marker wins over "Keep Plex's", and reports them
    as replaced instead.
    """
    if not keep_plex:
        return frozenset()
    kept = set()
    for mtype in _TYPE_TEXT:
        current = _rows_served(rows, mtype)
        if not current:
            continue
        would_show = _served_of(wanted, mtype)
        provably_ours = (would_show, _served_of(prior, mtype), _served_of(own_prior, mtype))
        if limits is not None and _plex_rows_cant_be_right(mtype, current, provably_ours, limits):
            continue
        if mtype in stale and would_show:
            continue
        if mtype in kept_before or (would_show and current not in provably_ours):
            kept.add(mtype)
    return frozenset(kept)


def _borrowed_markers(
    plex_markers: list[Marker], rows: list[_TaggingRow], prior: list[Marker], kept: frozenset[MarkerType]
) -> list[Marker]:
    """The Plex markers (of items keeping them) an item should show: its type has no rows, or only ones we left.

    An item keeping the type itself (``kept``), or with a row of its own (Plex's), is left alone; rows we left are
    included so the next run rewrites nothing, follows a changed Plex marker, and removes the copy once the item's Plex
    marker is gone.
    """
    borrowed: list[Marker] = []
    for mtype in {m.type for m in plex_markers} - kept:
        current = _rows_served(rows, mtype)
        if not current or current == _served_of(prior, mtype):
            borrowed.extend(m for m in plex_markers if m.type is mtype)
    return borrowed


def _plex_rows_cant_be_right(
    mtype: MarkerType,
    current: list[tuple[int, int]],
    provably_ours: tuple[list[tuple[int, int]], ...],
    limits: FileLimits,
) -> bool:
    """Whether the item has rows of a type besides ours, and every one of them can't be right for the file."""
    ours = {times for served in provably_ours for times in served}
    plex_rows = [times for times in current if times not in ours]
    return bool(plex_rows) and all(
        unusable_server_marker(Candidate(mtype, start, end, Source.SERVER_MARKERS), limits) for start, end in plex_rows
    )


# A row tagged within this long before its file last changed can't be told from one tagged for the file: the rule was
# validated with a clear minute between the two.
STALE_MARGIN_S = 60


def _epoch(value: object) -> int | None:
    """A Plex timestamp column (seconds since the epoch); None when empty, not a number, or not after 1970."""
    try:
        seconds = int(value)  # type: ignore[call-overload]
    except (TypeError, ValueError):
        return None
    return seconds if seconds > 0 else None


def _types_not_made_for_file(rows: list[_TaggingRow], parts: list[Part]) -> frozenset[MarkerType]:
    """The types whose marker rows were made for an earlier file at this path (stale).

    Plex's markers belong to the metadata item, so they outlive a file replacement (a show's markers detected against
    old Blu-ray files stayed after Sonarr replaced them with 25 fps files, leaving intros 9-17 s late and credits past
    the end). A type counts only when both hold — the rule validated against Sonarr's imports, with no false positive
    among 5,493 re-detected files:

    * no live part carries Plex's own detection record of the rows (its ``pv:intros`` / ``pv:credits`` holding
      those times), which Plex writes with them when it analyses the file it has now;
    * every row was tagged more than :data:`STALE_MARGIN_S` before every live part last changed
      (``media_parts.updated_at``, the file's mtime).

    Anything that can't be read counts as made for the file.
    """
    changed = [_epoch(p.updated_at) for p in parts]
    if not changed or any(t is None for t in changed):
        return frozenset()
    file_changed = min(t for t in changed if t is not None)
    stale = set()
    for mtype, text in _TYPE_TEXT.items():
        of_type = [r for r in rows if r.text == text]
        tagged = [_epoch(r.created_at) for r in of_type]
        if not of_type or any(t is None for t in tagged):
            continue
        if max(t for t in tagged if t is not None) + STALE_MARGIN_S >= file_changed:
            continue
        if _a_part_records(mtype, of_type, parts) is False:
            stale.add(mtype)
    return frozenset(stale)


def _a_part_records(mtype: MarkerType, rows: list[_TaggingRow], parts: list[Part]) -> bool | None:
    """Whether a live part's ``pv:`` key holds these rows' times; None when a part's key can't be read.

    Compared as stored (``time_offset``/``end_time_offset`` against ``startTimeOffset``/``endTimeOffset``), which Plex
    writes alike, so a ``final`` flag that differs between the row and the entry doesn't hide the record.
    """
    times = {(r.time_offset, r.end_time_offset) for r in rows}
    for part in parts:
        try:
            value = decode_extra_data(part.extra_data)[0].get(_PART_KEY[mtype])
        except PublishError:
            return None
        if value is None:
            continue
        try:
            entries = json.loads(value)["MediaPartMarkersArray"]["MediaPartMarker"]
            recorded = {(int(e["startTimeOffset"]), int(e["endTimeOffset"])) for e in entries}
        except (ValueError, KeyError, TypeError, AttributeError):
            return None
        if times <= recorded:
            return True
    return False


class ItemRead(NamedTuple):
    """One item as Plex's database has it right now."""

    exists: bool  # the database knows this rating key at all
    parts: list[Part]  # its live files (deleted parts and items in Plex's trash left out)
    # Types whose rows were made for an earlier file at this path (``_types_not_made_for_file``); None when not read
    # (a node older than this field).
    stale_types: frozenset[MarkerType] | None = None
    # The other items holding exactly its files (``LocalPlexDb._sibling_items``); None from a node older than this.
    siblings: tuple[int, ...] | None = None


class SiblingState(NamedTuple):
    """What this app last left on an item sharing the written item's files (its own markers.db item record)."""

    rating_key: int
    prior: list[Marker]
    kept_types: frozenset[MarkerType]


class SiblingResult(NamedTuple):
    """What one write left on an item sharing the written item's files."""

    rating_key: int
    changed: bool
    ours: list[Marker]
    kept_types: frozenset[MarkerType]


class ItemRecord(NamedTuple):
    """markers.db's record of a Plex item this app last wrote (``item_publish_state``), as a publisher reads it."""

    markers: list[Marker]
    kept_types: frozenset[MarkerType]
    item_files: tuple[str, ...] | None


class WriteRequest(NamedTuple):
    """One item's write: everything the decision half worked out, and the parts it worked it out for."""

    rating_key: int
    parts: list[Part]  # the item's parts when ``wanted`` was decided; a different set now stops the write
    wanted: list[Marker]  # the markers the item should show, this server's types only
    prior: list[Marker]  # what this app last left on the item
    duration_ms: int | None
    own_prior: list[Marker]  # what the calling file left on the item it belonged to before a merge or split
    calling_part_ids: tuple[int, ...]  # the parts that are the calling file
    kept_types: frozenset[MarkerType]  # types the last write kept as Plex's own
    keep_plex: bool  # "Keep Plex's" is on for this server
    limits: FileLimits | None = None  # the file's limits a kept Plex marker must fit (None: not checked)
    # The records of the items sharing its files this app has (``LocalPlexDb._plans`` says how one without is written)
    siblings: tuple[SiblingState, ...] = ()


class _PlannedItem(NamedTuple):
    """One item a write plans: the written item, or another one holding its files."""

    rating_key: int
    parts: list[Part]
    prior: list[Marker]  # what this app last left on it
    calling_part_ids: frozenset[int]  # its parts that are the calling file
    kept_before: frozenset[MarkerType]  # types the last write kept as Plex's own on it


class RemoveOwnRequest(NamedTuple):
    """Remove Plex's own rows of some types from one item (``PlexDatabase.remove_own_rows``)."""

    rating_key: int
    parts: list[Part]  # the item's parts when the caller read it; a different set now stops the removal
    types: frozenset[MarkerType]  # the types to remove Plex's own rows of
    prior: list[Marker] | None  # what this app last left: rows serving these times are ours and stay; None = no record


class WriteResult(NamedTuple):
    """What one write did (see ``MarkerPublisher.write`` for the fields' meaning)."""

    changed: bool
    ours: list[Marker]
    kept_types: frozenset[MarkerType]
    replaced_own: frozenset[MarkerType]
    replaced_stale: frozenset[MarkerType] = frozenset()  # a node older than this field says nothing
    siblings: tuple[SiblingResult, ...] = ()  # every item sharing its files that was planned; none from an older node


class ShownAsk(NamedTuple):
    """One item of a read-back: ``ours`` is already projected to the types this publisher writes."""

    rating_key: int
    ours: list[Marker]
    kept_types: frozenset[MarkerType]
    item_files: tuple[str, ...] | None


class ShownAnswer(NamedTuple):
    """What one item shows, and its version files as Plex stores them (optimized copies left out)."""

    shown: Shown | None
    version_files: tuple[str, ...]
    siblings: tuple[int, ...] = ()  # the items holding exactly its files (none from a node older than this field)


class ShownBatch(NamedTuple):
    """A read-back's answers in the order they were asked.

    Fewer answers than items and ``unreadable`` means the database itself stopped being readable and every item left
    is unread; fewer without it means the call was cancelled.
    """

    answers: list[ShownAnswer]
    unreadable: bool


class PlexDatabase(ABC):
    """Everything one Plex server's library database is asked for, wherever that file actually is.

    Two implementations: :class:`LocalPlexDb` opens the file this process can see, and
    ``plex_remote.RemotePlexDb`` asks the Plex database node to run :class:`LocalPlexDb` on Plex's own machine. The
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
        marker rows were made for an earlier file at its path (``_types_not_made_for_file``).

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

    def trust_key(self) -> object | None:
        """The database file's identity (``_lock_key``), shared by every publisher of it; None without a folder."""
        db = self._path()
        return ("local", _lock_key(db)) if db else None

    def _check_schema_for_read(self, conn: sqlite3.Connection) -> None:
        """:meth:`_check_schema` for a read, skipped while a read found the tested schema in the last
        ``LOCAL_CHECK_TRUST_S``. Writes and ``db_checks`` always check."""
        key = self.trust_key()
        now = time.monotonic()
        if key is not None:
            with _trust_guard:
                checked_at = _schema_read_ok_at.get(key)
            if checked_at is not None and now - checked_at < LOCAL_CHECK_TRUST_S:
                return
        self._check_schema(conn)
        if key is not None:
            with _trust_guard:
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
        """A connection that lives entirely under the database's process lock (see ``_db_lock``).

        Read-only connections hold it shared and may overlap; read-write ones hold it exclusively.

        Raises:
            PublishError: UNREACHABLE when the lock isn't free before ``deadline``; MISCONFIGURED without a folder.
        """
        db = self._path()
        if not db:
            raise PublishError("The Plex config folder isn't set", state=Capability.MISCONFIGURED)
        key = _lock_key(db)
        with _holding_db_lock(db, deadline, shared=read_only):
            # SQLite's own busy wait gets only what is left of the same deadline.
            conn = self._connect(read_only=read_only, timeout=max(0.0, deadline - time.monotonic()))
            open_keys = _thread_state.__dict__.setdefault("open", set())
            open_keys.add(key)
            try:
                yield conn
            finally:
                open_keys.discard(key)
                conn.close()

    @staticmethod
    def _check_schema(conn: sqlite3.Connection) -> None:
        for table, required in _REQUIRED_COLUMNS.items():
            cols = {row[1] for row in conn.execute(f"PRAGMA table_info({table})")}  # noqa: S608 - fixed table names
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
        for key in _PART_KEY.values():
            url_form_like = "%" + _plex_quote(key).replace("%", r"\%") + r"=\%7B%"  # pv%3Aintros=%7B...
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
                _check_marker_array(key, value)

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
        files = _version_files(parts)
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
                f"WHERE mp.file IN ({marks}) AND mp.deleted_at IS NULL AND mi.deleted_at IS NULL "  # noqa: S608
                "AND md.deleted_at IS NULL AND md.id != own.id ORDER BY 1",
                (rating_key, *files),
            )
        ]
        siblings = []
        for key in keys:
            sibling_parts = cls._item_parts(conn, key)
            if _version_files(sibling_parts) == files:
                siblings.append((key, sibling_parts))
        return siblings

    @staticmethod
    def _item_rows(conn: sqlite3.Connection, rating_key: int, tag_id: int) -> list[_TaggingRow]:
        # "+tag_id" keeps SQLite off the tag_id index: the marker tag is on every marker row in the library, so
        # searching by it reads them all (25 ms a file on a real server) where the item's own rows take 0.03 ms.
        return [
            _TaggingRow(*row)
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
            can_write = _winplatform().same_user_can_write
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
            fs_type, local = _winplatform().filesystem_label(real), _winplatform().is_local_drive(real)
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
        linux_prefs = _linux_plex_on_a_mac(real)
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
            owner, writer = _file_owner(db), _this_user()
            # The facts as well as the sentence: with a node this ran on Plex's machine, and ``capability()``
            # rebuilds the sentence around the node rather than around this app.
            details.update({"unwritable": list(unwritable), "writer_uid": writer, "db_owner_uid": owner})
            return CapabilityReport(Capability.MISCONFIGURED, unwritable_message(details), details)
        try:
            held = shm_lock_held_elsewhere(db, deadline=deadline)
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
                stale = _types_not_made_for_file(self._item_rows(conn, rating_key, tag_id), parts)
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
                same_files = _same_files(snapshot, request.parts)
                if same_files:
                    plan, siblings = self._plans(conn, self._marker_tag_id(conn), request, snapshot)
            if same_files and all(_nothing_to_write(p) for p in (plan, *(p for _key, p in siblings))):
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
                if _same_files(snapshot, request.parts):
                    plan, removed = self._removal_plan(conn, request, snapshot)
                    if not removed:
                        return frozenset()
            with self.database(read_only=False, deadline=deadline) as conn:
                self.begin_write(conn, deadline)
                try:
                    self._check_schema(conn)
                    fresh = self._item_parts(conn, request.rating_key)
                    if not _same_files(fresh, request.parts):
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
    ) -> tuple[_Plan, frozenset[MarkerType]]:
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
        for mtype, text in _TYPE_TEXT.items():
            if mtype not in request.types or any(m.locked and m.type is mtype for m in prior):
                continue
            ours = set(_served_of(prior, mtype))
            foreign = [r.id for r in rows if r.text == text and _row_served(r, mtype)[:2] not in ours]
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
                key = _PART_KEY[mtype]
                if key not in fields:
                    continue
                _check_marker_array(key, fields[key])
                if _part_served(mtype, fields[key]) != _served_of(prior, mtype):
                    del fields[key]
                    changed = True
            if changed:
                part_updates.append((encode_extra_data(fields, url_form=url_form), part.id))
        plan = _Plan([], [], reindex, part_updates, [], frozenset(), frozenset(), deleted_ids=tuple(sorted(gone)))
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
                with self.database(read_only=True, deadline=time.monotonic() + timeout_s) as conn:
                    if tag_id is None:
                        self._check_schema_for_read(conn)
                        tag_id = self._marker_tag_id(conn)
                    shown, parts = self._shown_in(
                        conn, tag_id, ask.rating_key, ask.ours, ask.kept_types, ask.item_files
                    )
                    siblings = tuple(key for key, _parts in self._sibling_items(conn, ask.rating_key, parts))
                answers.append(ShownAnswer(shown, _version_files(parts), siblings))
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
    ) -> tuple[_Plan, list[tuple[int, _Plan]]]:
        """The item's plan, and one per item sharing its files (``_sibling_items``), each from its own rows and parts.

        A type the item keeps as Plex's own (not detected by us) is copied to each item holding the file that has none
        of it, whichever is written, so every episode of the file shows the intro or credits Plex found
        (``_borrowed_markers``).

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
        items = [_PlannedItem(request.rating_key, parts, request.prior, calling_ids, request.kept_types)]
        for key, sibling_parts in self._sibling_items(conn, request.rating_key, parts):
            state = states.get(key)
            items.append(
                _PlannedItem(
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
            borrowed = _borrowed_markers(plex_markers, rows, item.prior, plans[index].kept_types)
            if borrowed:
                plans[index] = self._plan(conn, tag_id, request, item, request.wanted + borrowed)
        return plans[0], [(item.rating_key, plan) for item, plan in zip(items[1:], plans[1:], strict=True)]

    def _plex_markers_kept(
        self,
        conn: sqlite3.Connection,
        tag_id: int,
        items: list[_PlannedItem],
        plans: list[_Plan],
        wanted: list[Marker],
    ) -> list[Marker]:
        """Plex's own rows of the types we have no answer of our own for: kept ones, and ones we never wrote at all.

        Plex's intro on one episode with none decided by us is never "kept" (``_kept_types`` keeps only a type we'd
        show), but it stays on that episode all the same. Rows we left on an item (its ``prior``, a copy made here
        included) are never a source. One item's rows per type: the first (the written item's) that has them.
        """
        have = {m.type for m in wanted}
        source: dict[MarkerType, int] = {}
        for item, plan in zip(items, plans, strict=True):
            rows = self._item_rows(conn, item.rating_key, tag_id)
            ours = {m.type for m in item.prior}
            plex_own = {mtype for mtype, text in _TYPE_TEXT.items() if any(r.text == text for r in rows)} - ours
            for mtype in (plan.kept_types | plex_own) - have:
                source.setdefault(mtype, item.rating_key)
        out: list[Marker] = []
        for mtype, key in source.items():
            rows = self._item_rows(conn, key, tag_id)
            out.extend(
                Marker(mtype, start, end, ("plex",)) for start, end, _final in _rows_served_with_final(rows, mtype)
            )
        return out

    def _plan(
        self,
        conn: sqlite3.Connection,
        tag_id: int,
        request: WriteRequest,
        item: _PlannedItem,
        wanted: list[Marker],
    ) -> _Plan:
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
        wanted = _fit_to_server_length(
            wanted, parts, item.calling_part_ids, duration_ms, limits.size if limits else None
        )
        rows = self._item_rows(conn, item.rating_key, tag_id)
        # A marker the user adjusted or locked wins over "Keep Plex's", so a locked type is written even where the
        # setting would have left Plex's own rows in place.
        locked = frozenset(m.type for m in wanted if m.locked)
        stale = _types_not_made_for_file(rows, parts)
        setting_keeps = functools.partial(
            _kept_types,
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
        refresh_final = _refresh_final_types(parts, wanted, duration_ms, request.keep_plex)
        replaced: set[str] = set()
        for mtype in wanted_types:
            # Rows already serving exactly the wanted times stay as they are, unless only their final flag is stale.
            if _rows_served(rows, mtype) != _served_of(wanted, mtype) or (
                mtype in refresh_final
                and _rows_served_with_final(rows, mtype) != _served_with_final(wanted, mtype, duration_ms)
            ):
                replaced.add(_TYPE_TEXT[mtype])
        for mtype in {m.type for m in prior} - wanted_types:
            # A type we no longer show: its rows go only while they still serve exactly what we published. Compared
            # in served time (each row with its own pv:final), so a file whose duration changed since still matches.
            if _rows_served(rows, mtype) == _served_of(prior, mtype):
                replaced.add(_TYPE_TEXT[mtype])
        ours = [(_TYPE_TEXT[m.type], *_stored_row(m, duration_ms)) for m in wanted if _TYPE_TEXT[m.type] in replaced]
        kept = [r for r in rows if r.text not in replaced]
        # Plex numbers all marker rows of an item by text, then start (as every native row does).
        entries = [(r.text, r.time_offset, r.end_time_offset, r) for r in kept] + [(*o[:3], o) for o in ours]
        entries.sort(key=lambda e: (e[0], e[1], e[2]))
        inserts, reindex = [], []
        for index, (_text, _start, _end, entry) in enumerate(entries):
            if isinstance(entry, _TaggingRow):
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
        return _Plan(
            replaced_texts=sorted(replaced),
            inserts=inserts,
            reindex=reindex,
            part_updates=part_updates,
            ours=wanted,
            kept_types=kept_types,
            # Only the types whose rows this write really rewrites: a locked type the setting would have kept whose
            # rows already serve the wanted times takes nothing off Plex, so the row mustn't say it did.
            replaced_own=frozenset(t for t in would_keep & locked if _TYPE_TEXT[t] in replaced),
            replaced_stale=frozenset(t for t in replaced_stale if _TYPE_TEXT[t] in replaced),
        )

    def locked_begin_write(self, conn: sqlite3.Connection, deadline: float) -> None:
        """``begin_write`` on a connection to this database, naming this database's lock as the one waiting for Plex.

        A caller holding a second database open (``blobs.db``, opened after the library) would otherwise mark that
        one, and another task's busy message would not name Plex.
        """
        held_before = getattr(_thread_state, "holding", None)
        _thread_state.holding = _db_lock(self._path() or "")  # the database is open, so its path is known
        try:
            self.begin_write(conn, deadline)
        finally:
            _thread_state.holding = held_before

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
        lock = getattr(_thread_state, "holding", None)
        since = lock.start_waiting_for_plex() if lock is not None else time.monotonic()
        gave_up = True
        try:
            while True:
                remaining = deadline - time.monotonic()
                conn.execute(f"PRAGMA busy_timeout = {int(max(0.0, min(WAIT_SLICE_S, remaining)) * 1000)}")
                try:
                    conn.execute("BEGIN IMMEDIATE")
                    break
                except sqlite3.Error as exc:
                    if not isinstance(publish_error_from_sqlite(exc), DatabaseBusyError):
                        gave_up = False
                        raise
                    if time.monotonic() >= deadline:
                        raise plex_busy_error(time.monotonic() - since) from exc
                    if wait_cancelled():
                        raise PublishError(WAIT_CANCELLED) from exc
            gave_up = False
            conn.execute(f"PRAGMA busy_timeout = {int(max(0.0, deadline - time.monotonic()) * 1000)}")
        finally:
            if lock is not None:
                lock.stop_waiting_for_plex(gave_up=gave_up)

    def _write_item(
        self, conn: sqlite3.Connection, deadline: float, request: WriteRequest
    ) -> tuple[bool, _Plan, list[tuple[int, _Plan]], set[int]]:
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
            if not _same_files(fresh, request.parts):
                raise PublishError(f"Plex changed this item's files while this app was writing; {NEXT_RUN}")
            plan, siblings = self._plans(conn, tag_id, request, fresh)
            to_write = [(key, p) for key, p in ((request.rating_key, plan), *siblings) if not _nothing_to_write(p)]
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
    def _apply_plan(conn: sqlite3.Connection, rating_key: int, tag_id: int, plan: _Plan, created_at: int) -> None:
        """Run one item's plan inside the open write transaction."""
        if plan.replaced_texts:
            placeholders = ",".join("?" * len(plan.replaced_texts))
            conn.execute(
                f"DELETE FROM taggings WHERE metadata_item_id=? AND +tag_id=? AND text IN ({placeholders})",  # noqa: S608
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
        served = {mtype: _rows_served(rows, mtype) for mtype in _TYPE_TEXT}
        parts = self._item_parts(conn, rating_key)
        if item_files is not None and _version_files(parts) != tuple(item_files):
            return Shown.VERSIONS_CHANGED, parts
        if any(not served.get(mtype) for mtype in kept_types):
            return Shown.MISSING, parts
        return compare_shown(ours, served, others_alongside=False), parts


class PlexMarkerPublisher(MarkerPublisher):
    """Writes markers into one Plex server's database."""

    supported_types = frozenset({MarkerType.INTRO, MarkerType.CREDITS})
    name = "plex_db"
    # One SQLite transaction per write — but __init__ takes this from the database half: a write through the
    # Plex database node can lose its answer after that transaction committed.
    atomic_writes = True

    def __init__(
        self,
        server: PlexServer,
        config: ServerConfig,
        settings: ServerMarkersSettings,
        *,
        sibling_markers: Callable[[str], dict[MarkerType, tuple[Marker, ...]] | None] | None = None,
        item_record: Callable[[str], ItemRecord | None] | None = None,
        settings_provider: Callable[[], ServerMarkersSettings] | None = None,
        mountinfo_path: str = PROC_MOUNTINFO,
        ui_details: bool = True,
        db_timeout_s: float | None = None,
        db: PlexDatabase | None = None,
    ) -> None:
        """Create the publisher.

        Args:
            server: Live ``PlexServer`` client.
            config: That server's ``ServerConfig``.
            settings: That server's ``ServerMarkersSettings``.
            sibling_markers: Looks up decided markers for another local file (multi-version items).
            item_record: Looks up markers.db's record of another Plex item (None when there is none), for the items
                sharing a written item's files: the other episodes of a multi-episode file. Without it they are
                written as having no record, and the read-back doesn't look at them.
            settings_provider: Returns the saved settings right now; when given, every check (and so every write)
                reads the switch and the database-write confirmation from it instead of ``settings``.
            mountinfo_path: For tests.
            ui_details: Ask Plex for its own detection settings in ``capability()`` (the Edit dialog shows them); a job
                doesn't need them.
            db_timeout_s: The longest a single check or write waits for the database locks; None uses
                ``BUSY_TIMEOUT_S``. The Inspector's publish-now path shortens it, since a job's wait alone outlasts the
                deadline a web request may take.
            db: Where the database work runs. The default opens the file this process can see; a server with a Plex
                Plex database node gets ``plex_remote.RemotePlexDb`` instead (``publishers.factory``).
        """
        self._server = server
        self._config = config
        self._settings = settings
        self._settings_provider = settings_provider
        self._sibling_markers = sibling_markers or (lambda _path: None)
        self._item_record = item_record
        self._sibling_kept: dict[str, frozenset[MarkerType]] = {}
        self._ui_details = ui_details
        self._db_timeout_s = db_timeout_s
        self._db = db or LocalPlexDb(self.db_path, label=config.name, mountinfo_path=mountinfo_path)
        # A write through the Plex database node can fail with its answer lost after the transaction committed, so
        # that publisher is not atomic and its record of what is ours is unknown after a failure.
        self.atomic_writes = self._db.atomic_writes
        self._live_files: dict[str, tuple[str, ...]] = {}

    def _db_timeout(self) -> float:
        """The longest one check or write waits for the database locks."""
        return BUSY_TIMEOUT_S if self._db_timeout_s is None else self._db_timeout_s

    def _db_deadline(self) -> float:
        """When one check or write stops waiting for the database locks (``time.monotonic()``)."""
        return time.monotonic() + self._db_timeout()

    @staticmethod
    def db_path_for(config: ServerConfig) -> str | None:
        """DB path from a server's config, or None when its Plex config folder isn't set.

        Args:
            config: The server's ``ServerConfig``.

        Returns:
            The library database's path as this app sees it.
        """
        folder = str((config.output or {}).get("plex_config_folder") or "").strip()
        return plex_db_path(folder) if folder else None

    def db_path(self) -> str | None:
        """DB path as this app sees it, or None when the Plex config folder isn't set.

        With a Plex database node the file is on Plex's machine and this path is not opened: the node reports its own
        (``capability().details["db_path"]``).
        """
        return self.db_path_for(self._config)

    def project(self, markers: Iterable[Marker]) -> list[Marker]:
        """Keep the types Plex shows, at the times it can show them (:func:`shown_by_plex`), ordered by start."""
        return super().project(shown_by_plex(markers))

    def _live_settings(self) -> ServerMarkersSettings:
        return self._settings_provider() if self._settings_provider is not None else self._settings

    def _local_checks(self, *, deadline: float, trust_recent: bool = False) -> CapabilityReport:
        """Settings (read live when a ``settings_provider`` was given), then the database's own file checks.

        The file checks run where the database is: in this process, or on the Plex database node (``PlexDatabase``).
        Neither needs a Plex connection.

        Args:
            deadline: When to stop waiting for the lock on the database.
            trust_recent: A read-only caller reuses a READY file check made in the last ``LOCAL_CHECK_TRUST_S``
                (the settings are still read live). Writes and ``capability()`` always check again.

        Returns:
            READY when all pass. A missing lock holder is reported as UNREACHABLE with ``details["lock_holder"]``
            False, so ``capability()`` can tell "Plex stopped" from "different file".
        """
        settings = self._live_settings()
        if not settings.enabled:
            return CapabilityReport(Capability.DISABLED, SERVER_MARKERS_OFF)
        if not settings.db_write_confirmed_at:
            return CapabilityReport(Capability.NEEDS_CONFIRMATION, "Confirm the Plex database write to turn this on")
        key = self._db.trust_key()
        with _trust_guard:
            proven = _ready_file_checks.get(key) if key is not None else None
        if trust_recent and proven is not None and time.monotonic() - proven[0] < LOCAL_CHECK_TRUST_S:
            report = proven[1]
        else:
            report = self._db.file_checks(deadline=deadline)
            if key is not None:
                with _trust_guard:
                    if report.ready:
                        _ready_file_checks[key] = (time.monotonic(), report)
                    else:
                        _ready_file_checks.pop(key, None)
        return self._another_plexs_node(report) or report

    def _another_plexs_node(self, report: CapabilityReport) -> CapabilityReport | None:
        """Refuse a node that is next to a different Plex than this server (a mistyped address).

        Both sides name Plex's own machine identifier — this app from the server it is connected to, the node from
        the preferences of the Plex whose database it would write (``plex_machine_identifier``: Preferences.xml, the
        registry on Windows, a property list on macOS). Anything else would write one Plex's markers into
        another Plex's database. Silence isn't proof: when either side doesn't say, the write goes ahead.

        Args:
            report: What the database half answered.

        Returns:
            The refusal, with ``details["agent"]["wrong_plex"]`` set, or None when the two identifiers match or one
            of them is unknown. The flag is what the Setup Health row reads: a node that answered and was refused
            anyway is otherwise indistinguishable from one whose answer simply couldn't be decoded, and telling the
            user to check a correct address would send them after the wrong thing.
        """
        agent = report.details.get("agent") or {}
        theirs, ours = str(agent.get("machine_identifier") or ""), str(self._config.server_identity or "")
        if not theirs or not ours or theirs == ours:
            return None
        return CapabilityReport(
            Capability.AGENT_UNAVAILABLE,
            beside_another_plex(
                str(agent.get("url") or ""), self._config.name, "markers", str(agent.get("name") or "")
            ),
            {**report.details, "agent": {**agent, "wrong_plex": True}},
        )

    def _through_the_node(self, local: CapabilityReport) -> CapabilityReport | None:
        """The database half's refusal, said about the node's container instead of about this app (``node_wording``).

        Args:
            local: What the database half answered.

        Returns:
            The same state and details with the node's wording, or None when no node ran the check, or its answer
            says nothing about where the app runs. Plex not holding the file open is left to :meth:`capability`,
            which tells "Plex stopped" from "a different file" by asking Plex.
        """
        if not local.details.get("agent") or local.details.get("lock_holder") is False:
            return None
        reworded = node_wording(local)
        return None if reworded is local else reworded

    def capability(self) -> CapabilityReport:
        """Check settings, DB location and lock sharing, Plex Pass, schema and the marker tag row."""
        local = self._local_checks(deadline=self._db_deadline())
        # The node's own problems (unreachable, wrong key, wrong version, the wrong Plex) are about the node, not
        # about where a database file sits, so they are never reworded as the same-host advice below.
        if local.state is Capability.AGENT_UNAVAILABLE:
            return local
        through_node = self._through_the_node(local)
        if through_node is not None:
            return through_node
        if local.details.get("lock_holder") is False:
            status = self._server.get_server_status()
            if status is None:
                return local
            # With a node the path is the one IT sees; this app sees no database at all.
            whose = "the Plex database node sees" if local.details.get("agent") else "this app sees"
            return CapabilityReport(
                Capability.NEEDS_LOCAL_DB,
                f"Plex is running, but not with the database file {whose} at {local.details['db_path']}. "
                f"{SAME_HOST_PATH_ADVICE}",
                {**local.details, "plex_pass": status.get("plex_pass"), "plex_version": status.get("version")},
            )
        if not local.ready:
            return local
        details = dict(local.details)
        status = self._server.get_server_status()
        plex_pass = None if status is None else status.get("plex_pass")
        details["plex_pass"] = plex_pass
        details["plex_version"] = None if status is None else status.get("version")
        if plex_pass is False:
            return CapabilityReport(
                Capability.NEEDS_PASS, "This Plex server has no Plex Pass, so Plex won't show any markers.", details
            )
        details["detection"] = {"intro": None, "credits": None}
        if plex_pass is not None and self._ui_details:  # unreachable: don't wait on a second connection for UI details
            try:
                details["detection"] = self._server.get_marker_detection_prefs()
            except Exception as exc:
                log_swallowed("DEBUG", "Plex {}: detection prefs unavailable: {!r}", self._config.name, exc, exc=exc)
        # A fresh deadline: the Plex calls above don't eat into the time allowed for the database lock.
        inside = self._db.db_checks(deadline=self._db_deadline())
        details.update(inside.details)
        if not inside.ready:
            return CapabilityReport(inside.state, inside.message, details)
        return CapabilityReport(Capability.READY, "Written into this Plex server's database", details)

    def _local_candidates(self, plex_path: str) -> list[str]:
        # Imported here, not at module level: the server layer pulls in the whole app, and the database half of
        # this module (``LocalPlexDb``) runs in the Plex database node's small image, which has none of it.
        from ...servers.ownership import apply_path_mappings

        return apply_path_mappings(plex_path, list(self._config.path_mappings or [])) or [plex_path]

    def _sibling_decision(self, plex_file: str) -> dict[MarkerType, tuple[Marker, ...]] | None:
        # A multi-disk mapping yields several local candidates; only the one that exists has a decision.
        for local in self._local_candidates(plex_file):
            try:
                decided = self._sibling_markers(local)
            except Exception as exc:
                # markers.db's errors are ours, not Plex's: no capability state, so Plex's status isn't touched.
                raise PublishError(
                    f"Couldn't look up the markers decided for another version of this item: {exc}"
                ) from exc
            if decided is not None:
                return decided
        return None

    def _desired(
        self, parts: list[Part], markers: list[Marker], canonical_path: str, prior: list[Marker]
    ) -> list[Marker]:
        """The item's marker set: per type, the decision of the first version in Plex's order that has one.

        Plex serves one marker set per item, across all its versions. Which version's times are written -- the first
        holder's in ``(media_item_id, part id)`` order, a locked one's first, or what this app already left on the
        item -- is :func:`~.base.agreed_across_versions`'s rule; it isn't restated here. A version never decided
        (never checked, or its file gone from disk: ``markers_for_path`` has nothing for either) takes no part, so no
        write waits on it.

        Raises:
            PublishError: Stacked multi-part files.
            ItemNotFoundError: None of the item's versions is our file.
        """
        media_items = [p.media_item_id for p in parts]
        if len(set(media_items)) != len(media_items):
            raise PublishError("Plex item uses stacked multi-part files; markers for those are not supported")
        # Plex's optimized copies are transcodes we never decide: they share the item's markers but take no part in
        # choosing them.
        versions = [p for p in parts if not _is_optimized_copy(p)]
        mine = [p for p in versions if canonical_path in self._local_candidates(p.file)]
        if not mine:
            # The markers were decided for a file this item doesn't hold: never write them onto another file.
            raise ItemNotFoundError(
                "This Plex item has no file matching this path (yet); check the server's path mappings"
            )
        key = min((p.media_item_id, p.id) for p in mine)
        # None = never decided. {} = decided with no markers.
        others = [((p.media_item_id, p.id), self._sibling_decision(p.file)) for p in versions if p not in mine]
        return self.project(agreed_across_versions(markers, key, others, prior, (MarkerType.INTRO, MarkerType.CREDITS)))

    def _local_files(self, version_files: tuple[str, ...]) -> tuple[str, ...]:
        """Every local candidate of every version file, sorted (see ``live_files``)."""
        return tuple(sorted({local for remote in version_files for local in self._local_candidates(remote)}))

    def write(
        self,
        item_id: str,
        markers: list[Marker],
        *,
        previous: list[Marker] | None,
        duration_ms: int | None,
        canonical_path: str,
        own_previous: list[Marker] | None = None,
        kept_types: frozenset[MarkerType] = frozenset(),
        limits: FileLimits | None = None,
    ) -> PublishResult:
        """Make this item show its desired marker set (``_desired``) in ``taggings`` and every part's ``extra_data``.

        What to write is decided here; the database work runs where the file is (``PlexDatabase``).

        Types of ours that are no longer desired are removed only where they still serve exactly ``previous``; Plex's
        own rows of those types stay. A desired type replaces whatever rows the item has of that type, except a type
        kept as Plex's own while the server is set to "Keep Plex's" (see ``_kept_types``; never one whose every row of
        Plex's can't be right for the file's ``limits``) — a type the user locked is written even then, and reported in
        ``PublishResult.replaced_own``. Rows and keys that already serve the desired times stay, unless only their credits
        ``final`` flag is stale (see ``_refresh_final_types``).

        Returns:
            What the write did; ours are the desired set now on the item, kept types left out.

        Raises:
            PublishError: Nothing was written (one transaction; see ``MarkerPublisher.write``).
        """
        keep_plex = self._live_settings().on_plex_redetect == "keep_plex"
        kept_before = frozenset(kept_types)
        # Until the item's rows are read, what was kept stays kept (or is released by the setting).
        unread = PublishResult(kept_types=kept_before if keep_plex else frozenset())
        wanted = self.project(markers)
        # previous=None: nothing on the item is provably ours, so nothing is removed.
        prior = self.project(previous) if previous is not None else []
        own_prior = self.project(own_previous or [])
        # A kept type is read again even with nothing to write: it is released once Plex has no rows of it.
        if not wanted and not prior and not own_prior and not unread.kept_types:
            return unread
        rating_key = _rating_key(item_id)
        deadline = self._db_deadline()
        # capability() is cached per job; these checks (lock probe included) guard every write on their own.
        raise_unless_ready(self._local_checks(deadline=deadline))
        item = self._db.read_item(rating_key, deadline=deadline)
        if not item.exists:
            raise ItemNotFoundError(f"Plex item {rating_key} not found in the database")
        if not item.parts:
            # Every version is deleted or in Plex's trash: nothing to show markers on until Plex finds a file again.
            raise ItemNotFoundError(
                f"Plex has no live files for this item ({rating_key}): they're deleted or in Plex's trash"
            )
        item_files = _version_files(item.parts)
        # With no Plex connection or lock held: the sibling lookups take markers.db's lock.
        desired = self._desired(item.parts, wanted, canonical_path, prior)
        if not desired and not prior and not own_prior and not unread.kept_types:
            return replace(unread, item_files=item_files)
        calling = tuple(sorted(p.id for p in item.parts if canonical_path in self._local_candidates(p.file)))
        result = self._db.write_item(
            WriteRequest(
                rating_key=rating_key,
                parts=item.parts,
                wanted=desired,
                prior=prior,
                duration_ms=duration_ms,
                own_prior=own_prior,
                calling_part_ids=calling,
                kept_types=kept_before,
                keep_plex=keep_plex,
                limits=limits,
                siblings=self._sibling_states(item.siblings or ()),
            ),
            deadline=deadline,
        )
        if result.replaced_stale:
            logger.info(
                "Plex {}: item {} showed Plex's own {}, detected for an earlier file at its path; replaced with this "
                "app's",
                self._config.name,
                rating_key,
                " and ".join(t.value for t in MarkerType if t in result.replaced_stale),
            )
        newly_kept = result.kept_types - kept_before
        if newly_kept:
            # The file's "Sent to" job log line says so.
            logger.debug(
                "Plex {}: item {} shows Plex's own {} instead of this app's; keeping them (Keep Plex's)",
                self._config.name,
                rating_key,
                " and ".join(t.value for t in MarkerType if t in newly_kept),
            )
        if result.replaced_own:
            logger.info(
                "Plex {}: item {} showed Plex's own {}; this server keeps Plex's, but they were locked or this file "
                "is set to use this app's markers, so they were replaced",
                self._config.name,
                rating_key,
                " and ".join(t.value for t in MarkerType if t in result.replaced_own),
            )
        if result.changed:
            # The file's "Sent to" job log line says so.
            logger.debug(
                "Plex {}: item {} now shows {} marker(s) of ours", self._config.name, rating_key, len(result.ours)
            )
        return PublishResult(
            ours=result.ours,
            changed=result.changed,
            kept_types=result.kept_types,
            replaced_own=result.replaced_own,
            replaced_stale=result.replaced_stale,
            item_files=item_files,
            siblings={str(s.rating_key): (s.ours, s.kept_types) for s in result.siblings},
        )

    def remove_server_markers(
        self, item_id: str, types: Iterable[MarkerType], *, previous: list[Marker] | None = None
    ) -> frozenset[MarkerType]:
        """Delete Plex's own rows of ``types`` from one item. Ours (rows serving ``previous``) and a type we hold a
        locked marker of are never touched; "Keep Plex's" doesn't stop it, since the user asked.

        Args:
            item_id: The Plex item's rating key.
            types: The marker types to remove Plex's own rows of.
            previous: What this app last left on that item. None (no record of it) is refused, since nothing is
                provably ours then; an empty list is a record that this app sent nothing.

        Returns:
            The types that had rows removed (empty when Plex had none that weren't ours).

        Raises:
            PublishError: Plex's database writes aren't confirmed (``NEEDS_CONFIRMATION``), the database isn't ready,
                or nothing was removed.
            ItemNotFoundError: Plex has no such item, or none of its files are live.
        """
        if not self._live_settings().db_write_confirmed_at:
            raise PublishError(
                "Plex's database writes aren't confirmed. Confirm them on the Servers page first.",
                state=Capability.NEEDS_CONFIRMATION,
            )
        rating_key = _rating_key(item_id)
        deadline = self._db_deadline()
        report = self._db.file_checks(deadline=deadline)
        raise_unless_ready(self._another_plexs_node(report) or report)
        item = self._db.read_item(rating_key, deadline=deadline)
        if not item.exists:
            raise ItemNotFoundError(f"Plex item {rating_key} not found in the database")
        if not item.parts:
            raise ItemNotFoundError(
                f"Plex has no live files for this item ({rating_key}): they're deleted or in Plex's trash"
            )
        prior = self.project(previous) if previous is not None else None
        removed = self._db.remove_own_rows(
            RemoveOwnRequest(rating_key, item.parts, frozenset(types), prior), deadline=deadline
        )
        if removed:
            logger.info(
                "Plex {}: item {}: removed Plex's own {}",
                self._config.name,
                rating_key,
                " and ".join(t.value for t in MarkerType if t in removed),
            )
        return removed

    def _sibling_states(self, keys: tuple[int, ...]) -> tuple[SiblingState, ...]:
        """markers.db's records of the items sharing the written item's files (none for an item without one).

        Raises:
            PublishError: markers.db couldn't be read.
        """
        if self._item_record is None:
            return ()
        states = []
        for key in keys:
            try:
                record = self._item_record(str(key))
            except Exception as exc:
                # markers.db's errors are ours, not Plex's: no capability state, so Plex's status isn't touched.
                raise PublishError(f"Couldn't look up what this app left on Plex item {key}: {exc}") from exc
            if record is not None:
                states.append(SiblingState(key, self.project(record.markers), frozenset(record.kept_types)))
        return tuple(states)

    def types_not_made_for_file(self, item_id: str) -> frozenset[MarkerType] | StaleAnswer | None:
        """The types whose markers on this item were made for an earlier file at its path.

        See ``_types_not_made_for_file`` for the rule.

        Read from Plex's database with the same lock proof and read-only connection as a write, locally or through the
        Plex database node, waiting at most :data:`STALE_READ_WAIT_S` for its locks, or this publisher's
        ``db_timeout_s`` when that is shorter (the Inspector's), and less once the job is cancelled
        (``base.cancellable_waits``).

        Args:
            item_id: Plex rating key.

        Returns:
            Those types; None when the database can't be read here; ``StaleAnswer.NEVER_KNOWN`` from a node older than
            this answer.
        """
        item = self._glance(item_id, "which of its markers are stale")
        if item is None:
            return None
        # Only a node older than the answer reads the item without it.
        return StaleAnswer.NEVER_KNOWN if item.stale_types is None else item.stale_types

    def items_sharing_files(self, item_id: str) -> tuple[str, ...]:
        """The other items holding exactly this item's files (``LocalPlexDb._sibling_items``): one write covers them.

        Args:
            item_id: Plex rating key.

        Returns:
            Their rating keys; empty when the database can't be read now or a node older than this answer can't tell
            (the write itself then reports what is wrong).
        """
        item = self._glance(item_id, "which other items hold its files")
        return tuple(str(key) for key in (item.siblings or ())) if item is not None else ()

    def _glance(self, item_id: str, asking: str) -> ItemRead | None:
        """One item for a question asked ahead of the work: the same lock proof and read-only connection as a write,
        waiting at most :data:`STALE_READ_WAIT_S` (or this publisher's shorter ``db_timeout_s``). None when the
        database can't be read in that time (logged with ``asking``)."""
        try:
            rating_key = _rating_key(item_id)
            deadline = time.monotonic() + min(STALE_READ_WAIT_S, self._db_timeout())
            if not self._local_checks(deadline=deadline, trust_recent=True).ready:
                return None
            return self._db.read_item(rating_key, deadline=deadline)
        except PublishError as exc:
            logger.debug("Plex {}: couldn't tell {} for item {}: {}", self._config.name, asking, item_id, exc)
            return None

    def shows(
        self,
        item_id: str,
        ours: list[Marker],
        *,
        kept_types: frozenset[MarkerType] = frozenset(),
        item_files: tuple[str, ...] | None = None,
    ) -> Shown | None:
        """Read the item's marker rows from Plex's database (the same lock proof and read-only connection as a write).

        Args:
            item_id: Plex rating key.
            ours: What this app last left on the item.
            kept_types: Types kept as Plex's own; one without any rows left is MISSING (ours may go back).
            item_files: The item's version files at the last write (``PublishResult.item_files``); a different set now is
                VERSIONS_CHANGED, whatever the rows show. None: not compared.

        Returns:
            How Plex's rows of our types compare with ``ours``: GONE when the database has no item with that rating
            key (deleted, or merged into another item); None when the database couldn't be read.
        """
        return self.shows_many([(item_id, list(ours), frozenset(kept_types), item_files)]).get(item_id)

    def item_missing(self, item_id: str) -> bool | None:
        """Whether Plex's database has no item with this rating key, read like ``shows`` (lock proof, read-only).

        Args:
            item_id: Plex rating key.

        Returns:
            True when there is no such item, False when there is, None when the database couldn't be read (or the id
            isn't a rating key).
        """
        try:
            rating_key = _rating_key(item_id)
        except ItemNotFoundError:
            return None
        if not self._local_checks(deadline=self._db_deadline(), trust_recent=True).ready:
            return None
        try:
            return not self._db.item_exists(rating_key, deadline=self._db_deadline())
        except Exception as exc:
            log_swallowed("DEBUG", "Plex {}: couldn't look item {} up: {!r}", self._config.name, item_id, exc, exc=exc)
            return None

    def sibling_kept_types(self, item_id: str) -> frozenset[MarkerType]:
        """The kept types recorded for the other episodes of the item's file, at its last ``shows_many`` read.

        Args:
            item_id: Plex rating key.

        Returns:
            Their union; empty when the item wasn't read, showed less than ours, or shares its file with no item.
        """
        return self._sibling_kept.get(item_id, frozenset())

    def live_files(self, item_id: str) -> tuple[str, ...]:
        """The item's versions (optimized copies left out) at its last ``shows_many`` read, mapped to local paths.

        Args:
            item_id: Plex rating key.

        Returns:
            Every local candidate of every version's part file, sorted; empty when the item wasn't read or is gone.
        """
        return self._live_files.get(item_id, ())

    def shows_many(
        self, items: list[ReadBackItem], *, cancel_check: Callable[[], bool] | None = None
    ) -> dict[str, Shown | None]:
        """``shows`` for many items with a single read-back's lock footprint.

        The settings, database files and lock are checked once, then each item has its own read-only connection (the
        schema checked on the first), the lock free for a moment between them.

        Args:
            items: ``(item_id, ours, kept_types, item_files)`` per item.
            cancel_check: True once the job is cancelled; checked before each item.

        Returns:
            Per item id read: how its rows compare. None for an id that isn't a Plex rating key and for an item whose
            read failed (a row this code can't read, SQLite busy). Once the database can't be shared or read at all
            (not local, Plex stopped, schema changed, the lock busy past its deadline) the next
            ``UNREADABLE_IN_A_ROW`` items are None and the rest are left out, so ``stopped_unreadable`` tells the
            caller. An id that isn't a rating key is answered before the read starts, so a cancelled call still
            reports it.
        """
        out: dict[str, Shown | None] = {}
        self._live_files = {}
        self._sibling_kept = {}
        if not items:
            return out
        local = self._local_checks(deadline=self._db_deadline(), trust_recent=True)
        if not local.ready:
            logger.debug("Plex {}: couldn't read {} item(s) back: {}", self._config.name, len(items), local.state.value)
            return {item_id: None for item_id, *_ in items[:UNREADABLE_IN_A_ROW]}
        asked: list[str] = []
        asks: list[ShownAsk] = []
        for item_id, ours, kept_types, item_files in items:
            try:
                rating_key = _rating_key(item_id)
            except ItemNotFoundError:
                out[item_id] = None
                continue
            asked.append(item_id)
            asks.append(ShownAsk(rating_key, self.project(ours), frozenset(kept_types), item_files))
        batch = self._db.shown_many(asks, timeout_s=self._db_timeout(), cancel_check=cancel_check)
        for item_id, answer in zip(asked, batch.answers, strict=False):
            out[item_id] = answer.shown
            if answer.shown is not None:
                # Only a read that happened records the item's files: an id asked twice, whose second read failed,
                # keeps what the first one found (``live_files``).
                self._live_files[item_id] = self._local_files(answer.version_files)
        if batch.unreadable:
            unread = asked[len(batch.answers) :]
            out.update({item_id: None for item_id in unread[:UNREADABLE_IN_A_ROW]})
        siblings = {
            item_id: answer.siblings
            for item_id, answer in zip(asked, batch.answers, strict=False)
            if answer.shown is Shown.OURS and answer.siblings
        }
        if siblings and self._item_record is not None:
            out.update(self._shown_by_siblings(siblings, self._item_record, cancel_check))
        return out

    def _shown_by_siblings(
        self,
        siblings: dict[str, tuple[int, ...]],
        item_record: Callable[[str], ItemRecord | None],
        cancel_check: Callable[[], bool] | None,
    ) -> dict[str, Shown]:
        """For items showing ours: the first item sharing their files that doesn't show its own record.

        A write gives every one of them the file's markers, so one of them showing less is the item needing a write,
        and one this app has no record of has never been written (an episode a write from before siblings left out).
        A sibling whose record or read fails says nothing. Their kept types are kept for ``sibling_kept_types``.
        """
        out: dict[str, Shown] = {}
        asks: list[ShownAsk] = []
        owners: list[str] = []
        for item_id, keys in siblings.items():
            for key in keys:
                try:
                    record = item_record(str(key))
                except Exception as exc:
                    log_swallowed(
                        "DEBUG", "Plex {}: couldn't look item {} up: {!r}", self._config.name, key, exc, exc=exc
                    )
                    continue
                if record is None:
                    out.setdefault(item_id, Shown.MISSING)
                    continue
                if record.kept_types:
                    self._sibling_kept[item_id] = self._sibling_kept.get(item_id, frozenset()) | record.kept_types
                asks.append(
                    ShownAsk(key, self.project(record.markers), frozenset(record.kept_types), record.item_files)
                )
                owners.append(item_id)
        if asks:
            batch = self._db.shown_many(asks, timeout_s=self._db_timeout(), cancel_check=cancel_check)
            for item_id, answer in zip(owners, batch.answers, strict=False):
                if answer.shown is not None and answer.shown is not Shown.OURS:
                    out.setdefault(item_id, answer.shown)
        return out
