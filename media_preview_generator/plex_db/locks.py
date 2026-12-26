"""Where Plex's databases are, this process's lock on each, and the check that Plex holds one open."""

from __future__ import annotations

import contextlib
import os
import struct
import sys
import threading
import time
from collections.abc import Callable, Iterator
from types import ModuleType

from defusedxml import ElementTree as ET
from defusedxml.common import DefusedXmlException
from loguru import logger

from ..filesystem import SHM_DMS_BYTE
from .errors import NEXT_RUN, Capability, DatabaseBusyError, PublishError, plex_busy_error

# The Plex database code's clock, so a test can move it without moving every thread's.
monotonic = time.monotonic

_waits = threading.local()
_cancel_check_failure_logged = False


@contextlib.contextmanager
def cancellable_waits(cancel_check: Callable[[], bool] | None) -> Iterator[None]:
    """Let a publisher's lock waits on this thread stop early once ``cancel_check`` says the job was cancelled.

    Plex's publisher waits minutes for a busy database, in short slices (``plex_db.locks.WAIT_SLICE_S``) that ask
    ``wait_cancelled`` in between; a cancelled job's threads are then free again within a slice.

    Args:
        cancel_check: True once the job is cancelled; None: waits run to their deadline.
    """
    before = getattr(_waits, "cancel_check", None)
    _waits.cancel_check = cancel_check
    try:
        yield
    finally:
        _waits.cancel_check = before


def wait_cancelled() -> bool:
    """Whether the job this thread's lock wait is for was cancelled (``cancellable_waits``). Never raises."""
    check = getattr(_waits, "cancel_check", None)
    global _cancel_check_failure_logged
    try:
        return bool(check and check())
    except Exception as exc:
        if not _cancel_check_failure_logged:  # polled, so once per process is enough
            _cancel_check_failure_logged = True
            logger.debug("Couldn't check whether the job was cancelled, so waiting goes on: {!r}", exc)
        return False


# Windows has no fcntl: there the Plex database role asks ``nodes.server.winplatform`` instead (``load_winplatform``).
if sys.platform != "win32":
    import fcntl

# Plex on Windows keeps its preferences in the registry and never writes a Preferences.xml.
_PLEX_PREFS_IN_REGISTRY = sys.platform == "win32"
# Plex on macOS keeps them in a property list in the user's Library/Preferences, and never writes a Preferences.xml.
_PLEX_PREFS_IN_PLIST = sys.platform == "darwin"
# ``struct flock`` for F_GETLK. Linux: l_type, l_whence, l_start, l_len, l_pid. macOS (BSD) puts l_start, l_len and
# l_pid first, and the Linux layout there reads as lock type 0, which F_GETLK refuses.
_FLOCK_FORMAT = "qqihh" if sys.platform == "darwin" else "hhqqi"
# The default for how long one write() waits for locks in total (this process's lock on the database, then Plex's
# write lock) before giving up; a job then tries the file again a few minutes later. capability() allows this twice:
# once for the lock probe, once for its read-only checks after the Plex calls. It is a job's wait: another program
# writing to Plex's database (a Kometa-style tool) was observed holding its write lock 30.8 s, past the 30 s this was.
# A caller that must answer sooner passes its own ``db_timeout_s`` (the Inspector's publish).
BUSY_TIMEOUT_S = 120.0

# A job's worker holds a GPU or CPU worker previews need, so its publish waits this long instead, when the job retries a
# write the database refused a few minutes later (the checking stage, which holds no worker, keeps BUSY_TIMEOUT_S).
WORKER_BUSY_TIMEOUT_S = 10.0
# A write whose wait for another program's write lock begins this soon after the previous one gave up waiting for it
# counts the time Plex's database has been busy from where that one started (``_DatabaseLock``).
BUSY_STRETCH_GAP_S = 5.0
# Lock waits run in slices this long, asking between them whether the job was cancelled (``cancellable_waits``).
WAIT_SLICE_S = 1.0
WAIT_CANCELLED = "Stopped waiting for Plex's database: the job was cancelled"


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
        now = monotonic()
        if self.plex_busy_for(now) is None:
            self._busy_since = now
        self._waiting = True
        return self._busy_since if self._busy_since is not None else now

    def stop_waiting_for_plex(self, *, gave_up: bool) -> None:
        """The holder's wait ended: it got the write lock (the stretch is over), or gave up on it."""
        self._waiting = False
        if gave_up:
            self._gave_up_at = monotonic()
        else:
            self._busy_since = self._gave_up_at = None


_path_locks: dict[object, _DatabaseLock] = {}
_path_locks_guard = threading.Lock()
# Per thread: lock keys of databases this thread has a connection open to (see shm_lock_held_elsewhere), and the
# database lock it holds (``holding``, see ``begin_write``).
thread_state = threading.local()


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
        found = load_winplatform().plex_machine_identifier(plex_config_folder)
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


def lock_key(db_path: str) -> object:
    # The file's identity, so bind-mount aliases and symlinks share one lock; realpath when it can't be stat'ed.
    try:
        st = os.stat(db_path)
    except OSError:
        return os.path.realpath(db_path)
    return (st.st_dev, st.st_ino)


def db_lock(db_path: str) -> _DatabaseLock:
    """This process's lock for one database file.

    Closing any descriptor on a file drops every POSIX lock the process holds on it, including the locks of our own
    open SQLite connection. The lock probe opens and closes ``<db>-shm``, so it holds this lock exclusively, and every
    connection to the database holds it for its whole life: read-only ones shared, read-write ones exclusive.
    Concurrent read-only connections are safe: each connection has its own descriptor, but SQLite shares the lock
    bookkeeping per inode and defers closing a descriptor while another connection holds a lock.
    """
    key = lock_key(db_path)
    with _path_locks_guard:
        return _path_locks.setdefault(key, _DatabaseLock())


@contextlib.contextmanager
def holding_db_lock(db_path: str, deadline: float, *, shared: bool = False) -> Iterator[None]:
    """Hold this process's lock on the database until ``deadline`` at the latest.

    Waits in ``WAIT_SLICE_S`` slices, so a cancelled job (``cancellable_waits``) stops within one.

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
    lock = db_lock(db_path)
    held_locks = thread_state.__dict__.setdefault("held", set())
    if lock in held_locks:
        raise RuntimeError("This thread already holds this Plex database's lock; do not nest database connections")
    if not shared:
        lock.queue_exclusive()
    try:
        while not lock.acquire(timeout=max(0.0, min(WAIT_SLICE_S, deadline - monotonic())), shared=shared):
            if monotonic() >= deadline:
                busy_for = lock.plex_busy_for(monotonic())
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
    held_before = getattr(thread_state, "holding", None)
    thread_state.holding = lock
    held_locks.add(lock)
    try:
        yield
    finally:
        held_locks.discard(lock)
        thread_state.holding = held_before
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
    if lock_key(db_path) in getattr(thread_state, "open", set()):
        raise RuntimeError("Lock probe inside an open connection to the same database would drop its locks")
    with holding_db_lock(db_path, monotonic() + BUSY_TIMEOUT_S if deadline is None else deadline):
        return _shm_dms_locked_elsewhere(db_path)


def load_winplatform() -> ModuleType:
    # Imported on Windows only: the node server package never loads in the app's (Linux) web process.
    from ..nodes.server import winplatform

    return winplatform


def _macplatform() -> ModuleType:
    # Imported on macOS only, like load_winplatform.
    from ..nodes.server import macplatform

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
        return load_winplatform().plex_holds_db(db_path) is True
    try:
        fd = os.open(f"{db_path}-shm", os.O_RDONLY | os.O_CLOEXEC)
    except OSError:
        return False
    try:
        lock_type = _flock_type(fcntl.fcntl(fd, fcntl.F_GETLK, _flock_request(fcntl.F_WRLCK, SHM_DMS_BYTE, 1)))
    except OSError:
        return False
    finally:
        os.close(fd)
    return lock_type != fcntl.F_UNLCK


def linux_plex_on_a_mac(db_path: str) -> str:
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


def this_user() -> str:
    """Who this process writes as: the uid, or the Windows user name (a Windows file has no owner uid)."""
    return load_winplatform().current_user() if sys.platform == "win32" else str(os.geteuid())


def file_owner(path: str) -> str:
    """Who owns ``path``, in :func:`this_user`'s terms; "unknown" when it can't be read."""
    if sys.platform == "win32":
        return load_winplatform().file_owner(path) or "unknown"
    with contextlib.suppress(OSError):
        return str(os.stat(path).st_uid)
    return "unknown"
