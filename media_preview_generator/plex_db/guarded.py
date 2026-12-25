"""Proof that a Plex database file belongs to the connected Plex, before a feature reads or writes it."""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from functools import partial
from pathlib import Path
from typing import TYPE_CHECKING, Any
from xml.etree import ElementTree

from loguru import logger

from ..filesystem import PROC_MOUNTINFO
from ..markers.publishers.base import Capability, CapabilityReport, DatabaseBusyError, PublishError
from .database import LocalPlexDb
from .errors import is_supported_pms_version, pms_version_refusal, publish_error_from_sqlite
from .locks import plex_db_path, plex_machine_identifier

if TYPE_CHECKING:
    from xml.etree.ElementTree import Element

    from ..servers.base import ServerConfig

# How long a read-only check trusts the Plex identity and database schema it just proved. Writes always prove them
# again.
TRUST_S = 60.0


def recently_proven(proven_at: float | None) -> bool:
    """Whether a proof made then still holds for a read.

    Checks run on several threads and any of them clears a stamp to prove it again, so a caller hands over the value it
    read, once. Two threads that meet an expired stamp both prove it again, which is harmless.
    """
    return proven_at is not None and time.monotonic() - proven_at < TRUST_S


def ask_plex(server: Any, key: str, failed: Callable[[str], PublishError]) -> Any:
    """Plex's answer to an API request.

    Only what a call to Plex can really raise counts as no answer, so a mistake in this app reaches the job's error
    handler. Only the error's type is passed on: its text can hold the server's address with the token.

    Args:
        server: The server client.
        key: The API path.
        failed: Builds the error to raise from why there is no answer.

    Raises:
        PublishError: ``failed``'s, when Plex gave no usable answer.
    """
    # Imported here: the Plex database node imports this module and ships without plexapi.
    from plexapi.exceptions import PlexApiException

    try:
        answer = server.query(key)
    except (OSError, PlexApiException, ElementTree.ParseError) as exc:  # requests' errors are OSErrors
        logger.debug("Plex didn't answer {}: {}", key, type(exc).__name__)
        raise failed(f"Plex didn't answer ({type(exc).__name__})") from exc
    if answer is None:  # plexapi's answer to an empty body
        raise failed("Plex sent an empty answer")
    return answer


def plex_identity(server: Any) -> tuple[object, object]:
    """The connected Plex's ``(machineIdentifier, version)`` from its API.

    Raises:
        PublishError: UNREACHABLE when Plex didn't answer.
    """
    identity = ask_plex(
        server,
        "/identity",
        lambda why: PublishError(
            f"Cannot verify the connected Plex server identity: {why}", state=Capability.UNREACHABLE
        ),
    )
    return identity.get("machineIdentifier"), identity.get("version")


def unconfirmed(what: str, why: str) -> PublishError:
    """Plex doesn't show ``what`` this app just wrote (``why``): checked again on the next job."""
    return PublishError(
        f"Couldn't confirm the {what} in Plex: {why}. It is checked again on the next job.",
        state=Capability.UNREACHABLE,
    )


def ask_for_item(server: Any, item_id: int, what: str) -> Element:
    """The item as Plex's API serves it, to read back ``what`` this app wrote.

    Only what a call to Plex can really raise counts as no answer, so a mistake in this app reaches the job's error
    handler.

    Raises:
        PublishError: UNREACHABLE when Plex gave no usable answer.
    """
    return ask_plex(server, f"/library/metadata/{item_id}", partial(unconfirmed, what))


def configured_plex_folder(cfg: ServerConfig, feature_name: str) -> str:
    """The Plex config folder an audio feature opens for a Plex on this machine.

    Raises:
        PublishError: MISCONFIGURED for a server that isn't Plex or has no config folder.
    """
    from ..servers.base import ServerType

    if cfg.type is not ServerType.PLEX:
        raise PublishError(f"{feature_name} requires a Plex server", state=Capability.MISCONFIGURED)
    folder = str((cfg.output or {}).get("plex_config_folder") or "").strip()
    if not folder:
        raise PublishError(
            f"Set the local Plex config folder for {feature_name.lower()}", state=Capability.MISCONFIGURED
        )
    return folder


class ProvenPlexDb(LocalPlexDb):
    """The shared SQLite writer, proven before each use to belong to the Plex ``identity()`` names.

    It runs in the app for a Plex on this machine, and on Plex's machine for a Plex database node, which is handed
    the identity the app just read from Plex's API: either way Plex's own preferences beside the database
    (``plex_machine_identifier``) must name the same server, and the server must be Plex ``MIN_PMS_LABEL`` or newer.
    """

    # What a refusal calls the feature, what a database that isn't in WAL mode is told, and what a ready one says.
    FEATURE_NAME: str
    WAL_REFUSAL: str
    READY_MESSAGE: str

    def __init__(
        self,
        folder: str,
        *,
        label: str,
        identity: Callable[[], tuple[object, object]],
        mountinfo_path: str = PROC_MOUNTINFO,
    ) -> None:
        """Create the database.

        Args:
            folder: Plex's config folder as this process sees it.
            label: The server's name, for log lines.
            identity: Returns the connected Plex's ``(machineIdentifier, version)``; raises ``PublishError`` when it
                can't be read.
            mountinfo_path: For tests.
        """
        self.folder = Path(folder)
        self.machine_identifier = ""
        self._read_identity = identity
        self._identity_proven_at: float | None = None
        self._schema_proven_at: float | None = None
        super().__init__(lambda: plex_db_path(folder), label=label, mountinfo_path=mountinfo_path)

    def _identity(self, *, trust_recent: bool = False) -> None:
        if trust_recent and recently_proven(self._identity_proven_at):
            return
        self._identity_proven_at = None
        machine, version = self._read_identity()
        actual = plex_machine_identifier(str(self.folder))
        if not isinstance(machine, str) or not machine or not actual or actual != machine:
            raise PublishError(
                "Cannot prove this database belongs to the connected Plex server", state=Capability.MISCONFIGURED
            )
        if not is_supported_pms_version(version):
            raise PublishError(pms_version_refusal(self.FEATURE_NAME, version), state=Capability.UNSUPPORTED_SCHEMA)
        self.machine_identifier = machine
        self._identity_proven_at = time.monotonic()

    def _check_tables(self, conn: sqlite3.Connection) -> None:
        """The feature's own schema check of the library database."""
        raise NotImplementedError

    def check_schema_for_read(self, conn: sqlite3.Connection) -> None:
        """The schema check for a read, skipped when it passed in the last ``TRUST_S``."""
        if recently_proven(self._schema_proven_at):
            return
        self._schema_proven_at = None
        self._check_tables(conn)
        self._schema_proven_at = time.monotonic()

    @contextmanager
    def database(self, *, read_only: bool, deadline: float) -> Iterator[sqlite3.Connection]:
        self._identity(trust_recent=read_only)
        if not read_only:
            report = self.file_checks(deadline=deadline)
            if not report.ready:
                # A lock probe that gave up on a busy database stays busy, so a node's caller waits it out in slices
                # (RemoteNodeDb._write_in_slices) instead of giving up after the first one.
                failure = DatabaseBusyError if report.details.get("db_busy") else PublishError
                raise failure(report.message, state=report.state)
        with super().database(read_only=read_only, deadline=deadline) as conn:
            if conn.execute("PRAGMA journal_mode").fetchone()[0].lower() != "wal":
                raise PublishError(self.WAL_REFUSAL, state=Capability.NEEDS_LOCAL_DB)
            yield conn

    def _check_databases(self, *, deadline: float) -> None:
        """Open what the feature uses and check its tables."""
        with self.database(read_only=True, deadline=deadline) as conn:
            self._check_tables(conn)

    def capability(self, *, deadline: float) -> CapabilityReport:
        """The file checks, then the identity and the feature's tables: ready to read and write, or why not."""
        try:
            report = self.file_checks(deadline=deadline)
            if not report.ready:
                return report
            self._check_databases(deadline=deadline)
        except PublishError as exc:
            return CapabilityReport(exc.state or Capability.UNREACHABLE, str(exc))
        except sqlite3.Error as exc:
            error = publish_error_from_sqlite(exc)
            return CapabilityReport(error.state or Capability.UNREACHABLE, str(error))
        return CapabilityReport(Capability.READY, self.READY_MESSAGE)
