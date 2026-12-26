"""What Plex database work refuses, and the words for it: Plex versions, capability reports and SQLite errors."""

from __future__ import annotations

import re
import sqlite3
from dataclasses import dataclass, field
from enum import Enum

from ..filesystem import is_network_filesystem
from ..nodes.protocol import relayed_text


class Capability(str, Enum):
    """Whether a server can receive markers right now, and if not, why."""

    READY = "ready"
    DISABLED = "disabled"
    NEEDS_CONFIRMATION = "needs_confirmation"
    NEEDS_PLUGIN = "needs_plugin"
    PLUGIN_OUTDATED = "plugin_outdated"
    NEEDS_PASS = "needs_pass"
    NEEDS_LOCAL_DB = "needs_local_db"
    # A Plex server whose database is on another machine and whose Plex database node can't be used right now: it
    # doesn't answer, it refuses this app's key, or it speaks another version of the protocol. The database itself
    # is fine — ``details["agent"]`` says which of the three it is (``plex_db.remote``).
    AGENT_UNAVAILABLE = "agent_unavailable"
    NEEDS_PLEX_DETECTION_ONCE = "needs_plex_detection_once"
    UNSUPPORTED_SCHEMA = "unsupported_schema"
    UNREACHABLE = "unreachable"
    MISCONFIGURED = "misconfigured"


@dataclass(frozen=True)
class CapabilityReport:
    """Capability plus a user-facing message and details for the Edit dialog status block."""

    state: Capability
    message: str
    details: dict = field(default_factory=dict)

    @property
    def ready(self) -> bool:
        """Whether writes may be attempted."""
        return self.state is Capability.READY


class PublishError(Exception):
    """A publisher call failed; ``state`` says which capability problem caused it (if any).

    From ``write``: with ``atomic_writes`` nothing changed on the server; otherwise it may hold a partial write, unless
    ``nothing_written`` says the error proves it doesn't.
    """

    nothing_written = False

    def __init__(self, message: str, *, state: Capability | None = None) -> None:
        super().__init__(message)
        self.state = state


class ItemNotFoundError(PublishError):
    """The server doesn't know the item (yet)."""


class DatabaseBusyError(PublishError):
    """The server's database stayed locked past the write's wait, by another program or another task of this app.

    Nothing was written. Such a lock is usually let go within minutes, so a job tries the file again a few minutes
    later (``outcomes.PLEX_DB_BUSY``) instead of leaving it failed until Check servers' next day. Its message ends its
    first clause with ``NEXT_RUN``, which a job that does retry the file words as ``RETRY_SOON``.
    """


class AgentError(PublishError):
    """The node couldn't be used (unreachable, wrong key, wrong version) — not a failure of the database itself."""


class AgentUnreachableError(AgentError):
    """The node didn't answer at all (down, restarting, unplugged): a later attempt may well succeed.

    Its state stays ``AGENT_UNAVAILABLE``, which the Edit tab and Setup Health explain; a feature that waits for a
    database it can't reach (loudness) tells this one apart from a refusal by its type.
    """


class NodeRefusedError(AgentError):
    """This app sent nothing: the node's record is gone, or its new id is held (``remote.node_refusal``).

    The Nodes page or the registry's next check lifts it at any moment, so a check that ends in one is never reused for
    a job's next file (``details["node_refused"]``).
    """

    nothing_written = True


class NodeHeldError(NodeRefusedError, AgentUnreachableError):
    """This app sent nothing, and the work waits as for a node that is down: the node is paused or still to be checked
    (``remote.NodeRefusal.waits``), or the check before a write found it away."""


# What a write that couldn't happen this time promises when nothing retries the file sooner: a busy database (the
# Inspector's publish, a check), or an item whose files changed under the write. ``RETRY_SOON`` is what a job that
# queues a busy file's retry says instead.
NEXT_RUN = "trying again on the next job"
RETRY_SOON = "this job tries again in a few minutes"
# Plex database nodes released before this wording still send it.
LEGACY_NEXT_RUN = "trying again on the next run"


class SourceChangedError(PublishError):
    """The analyzed source no longer matches Plex; retry from a fresh snapshot."""


class NotAnalysedError(PublishError):
    """Plex lists the file as an item loudness isn't read for (music, a trailer or other extra).

    Args:
        message: What Plex calls it, in plain words.
        plex_type: The item's ``metadata_type`` (``PLEX_TYPE_EXTRA`` for a trailer or other extra).
        state: The capability problem, if any.
    """

    def __init__(self, message: str, *, plex_type: int, state: Capability | None = None) -> None:
        super().__init__(message, state=state)
        self.plex_type = plex_type


class ChapterCode(str, Enum):
    """What a chapter refusal means for the file: skipped, waiting, retried or failed. The values go over the wire."""

    REGISTRATION = "registration"
    UNSUPPORTED = "unsupported"
    UNSUPPORTED_SOURCE = "unsupported_source"
    PENDING_INDEX = "pending_index"
    SEVERAL_ITEMS = "several_items"
    NO_CHAPTERS = "no_chapters"
    OTHER_VERSION = "other_version"
    SOURCE_CHANGED = "source_changed"

    @classmethod
    def from_wire(cls, value: object) -> ChapterCode:
        """The code a Plex database node sent; ``REGISTRATION`` for none or one this app doesn't know."""
        try:
            return cls(value)
        except ValueError:
            return cls.REGISTRATION


class ChapterError(PublishError):
    """A chapter refusal with a stable retry classification."""

    def __init__(
        self, message: str, *, code: ChapterCode | str = ChapterCode.REGISTRATION, state: Capability | None = None
    ) -> None:
        super().__init__(message, state=state)
        self.code = ChapterCode(code)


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


# SQLite primary result codes (sqlite3.h): BUSY, LOCKED, PROTOCOL (a transient WAL race) / PERM, IOERR,
# READONLY, CANTOPEN, AUTH, NOTADB / FULL / CORRUPT.
_SQLITE_BUSY_CODES = frozenset({5, 6, 15})
_SQLITE_ACCESS_CODES = frozenset({3, 8, 10, 14, 23, 26})
_SQLITE_FULL = 13
_SQLITE_CORRUPT = 11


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
        NodeHeldError: The work waits for the Plex database node (down, paused or still to be checked).
        PublishError: The check found another problem, whose state it carries.
    """
    if not report.ready:
        failure = PublishError
        if report.details.get("db_busy"):
            failure = DatabaseBusyError
        elif report.details.get("node_waits"):
            failure = NodeHeldError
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


class WrittenUnconfirmed(PublishError):
    """The write is committed in Plex, but confirming it failed (the read-back, or the undo record's confirmation)."""
