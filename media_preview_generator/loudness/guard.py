"""Positively identify Plex's database before loudness reads or writes, here or through its Plex database node.

A Plex database node (the Plex helper) imports this module for :class:`LoudnessPlexDb`, so everything at module
scope stays as light as ``markers/publishers``: the app's server and settings layers are imported where used.
"""

from __future__ import annotations

import sqlite3
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from pathlib import Path
from typing import TYPE_CHECKING, Any, TypeVar, cast
from xml.etree import ElementTree

from loguru import logger

from ..markers.publishers.base import Capability, CapabilityReport, DatabaseBusyError, PublishError
from ..markers.publishers.plex_db import (
    BUSY_TIMEOUT_S,
    PLEX_BUSY_PREFIX,
    WAIT_SLICE_S,
    LocalPlexDb,
    beside_another_plex,
    decode_extra_data,
    is_supported_pms_version,
    node_wording,
    plex_busy_error,
    plex_db_path,
    plex_machine_identifier,
    pms_version_refusal,
    publish_error_from_sqlite,
)
from .analyze import ANALYSIS_VERSION
from .plex_db import (
    check_schema,
    snapshot_from_json,
    snapshot_to_json,
    stream_from_json,
    stream_to_json,
)

if TYPE_CHECKING:
    from xml.etree.ElementTree import Element

    from ..markers.publishers.plex_remote import RemotePlexDb
    from ..servers.base import ServerConfig
    from .plex_db import AudioStream, SourceFingerprint

# How long a read-only check trusts the Plex identity and database schema it just proved. Writes always prove them
# again.
TRUST_S = 60.0
# How long a node write waits after a busy slice before sending the next, so Plex can take the library lock between them.
BUSY_SLICE_PAUSE_S = 0.4
# The Plex helper build that first runs loudness on Plex's machine; named in the "update the helper" message.
LOUDNESS_AGENT_VERSION = "1.2.0"

_Local = TypeVar("_Local")
_Remote = TypeVar("_Remote")


def _recent(proven_at: float | None) -> bool:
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
        answer = server._connect().query(key)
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


class LoudnessPlexDb(LocalPlexDb):
    """The shared SQLite writer, proven before each use to belong to the Plex ``identity()`` names.

    It runs in the app for a Plex on this machine, and on Plex's machine for a Plex database node, which is handed
    the identity the app just read from Plex's API: either way Plex's own preferences beside the database
    (``plex_machine_identifier``) must name the same server, and the server must be Plex ``MIN_PMS_LABEL`` or newer.
    """

    # What a refusal calls the feature, and what a database that isn't in WAL mode is told; a subclass names its own.
    FEATURE_NAME = "Loudness analysis"
    WAL_REFUSAL = "Loudness writes require Plex's live WAL database"

    def __init__(
        self,
        folder: str,
        *,
        label: str,
        identity: Callable[[], tuple[object, object]],
        mountinfo_path: str = "/proc/self/mountinfo",
        undo_problem: str = "",
    ) -> None:
        """Create the database.

        Args:
            folder: Plex's config folder as this process sees it.
            label: The server's name, for log lines.
            identity: Returns the connected Plex's ``(machineIdentifier, version)``; raises ``PublishError`` when it
                can't be read.
            mountinfo_path: For tests.
            undo_problem: Why the undo record wouldn't survive an update (a Plex database node's
                ``undo_record_problem``), or "": while set, the file checks are MISCONFIGURED, so nothing is written.
        """
        self.folder = Path(folder)
        self._undo_problem = undo_problem
        self.machine_identifier = ""
        self._read_identity = identity
        self._identity_proven_at: float | None = None
        self._schema_proven_at: float | None = None
        super().__init__(lambda: plex_db_path(folder), label=label, mountinfo_path=mountinfo_path)

    def _identity(self, *, trust_recent: bool = False) -> None:
        if trust_recent and _recent(self._identity_proven_at):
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
        check_schema(conn)

    def check_schema_for_read(self, conn: sqlite3.Connection) -> None:
        """The schema check for a read, skipped when it passed in the last ``TRUST_S``."""
        if _recent(self._schema_proven_at):
            return
        self._schema_proven_at = None
        self._check_tables(conn)
        self._schema_proven_at = time.monotonic()

    @contextmanager
    def _database(self, *, read_only: bool, deadline: float) -> Iterator[sqlite3.Connection]:
        self._identity(trust_recent=read_only)
        if not read_only:
            report = self.file_checks(deadline=deadline)
            if not report.ready:
                # A lock probe that gave up on a busy database stays busy, so a node's caller waits it out in slices
                # (RemoteLoudnessDb._write_in_slices) instead of giving up after the first one.
                failure = DatabaseBusyError if report.details.get("db_busy") else PublishError
                raise failure(report.message, state=report.state)
        with super()._database(read_only=read_only, deadline=deadline) as conn:
            if conn.execute("PRAGMA journal_mode").fetchone()[0].lower() != "wal":
                raise PublishError(self.WAL_REFUSAL, state=Capability.NEEDS_LOCAL_DB)
            yield conn

    def file_checks(self, *, deadline: float) -> CapabilityReport:
        """Retain the shared readiness states with loudness-specific wording; MISCONFIGURED while the undo record
        has nowhere lasting to go."""
        report = super().file_checks(deadline=deadline)
        if report.ready and self._undo_problem:
            return CapabilityReport(Capability.MISCONFIGURED, self._undo_problem)
        message = report.message.replace("markers", "loudness metadata").replace("Markers", "Loudness metadata")
        return CapabilityReport(report.state, message, report.details)

    def capability(self, *, deadline: float) -> CapabilityReport:
        """The file checks, then the identity and the loudness tables: ready to read and write, or why not."""
        try:
            report = self.file_checks(deadline=deadline)
            if not report.ready:
                return report
            with self._database(read_only=True, deadline=deadline) as conn:
                check_schema(conn)
        except PublishError as exc:
            return CapabilityReport(exc.state or Capability.UNREACHABLE, str(exc))
        except sqlite3.Error as exc:
            error = publish_error_from_sqlite(exc)
            return CapabilityReport(error.state or Capability.UNREACHABLE, str(error))
        return CapabilityReport(Capability.READY, "Plex loudness analysis is ready")


def _unconfirmed(why: str) -> PublishError:
    return PublishError(
        f"Couldn't confirm the loudness in Plex: {why}. It is checked again on the next job.",
        state=Capability.UNREACHABLE,
    )


def _ask_for_item(server: Any, item_id: int) -> Element:
    """The item as Plex's API serves it.

    Raises:
        PublishError: UNREACHABLE when Plex gave no usable answer.
    """
    return ask_plex(server, f"/library/metadata/{item_id}", _unconfirmed)


def _same_number(shown: str | None, written: str | None) -> bool:
    try:
        return shown is not None and written is not None and float(shown) == float(written)
    except ValueError:
        return False


def _difference(metadata: Element, stream: AudioStream) -> str | None:
    """What Plex's API shows of a stream that isn't what its database holds, or None when they agree."""
    matches = [
        audio
        for part in metadata.findall(".//Part")
        if part.get("id") == str(stream.part_id) and part.get("file") == stream.file
        for audio in part.findall("Stream")
        if audio.get("id") == str(stream.id)
        and audio.get("index") == str(stream.index)
        and audio.get("streamType") == "2"
    ]
    track = f"audio track {stream.index}"
    if len(matches) != 1:
        return f"Plex doesn't list {track} yet"
    audio = matches[0]
    fields = decode_extra_data(stream.extra_data)[0]
    if (
        audio.get("loudnessAnalysisVersion") != ANALYSIS_VERSION
        or fields.get("ln:loudnessAnalysisVersion") != ANALYSIS_VERSION
    ):
        return f"Plex shows another loudness analysis version for {track}"
    # Plex can't level a silent track (-inf loudness), so it reports canNormalizeLoudness="0" for one.
    silent = fields.get("ln:loudness") == "-inf"
    if audio.get("canNormalizeLoudness") not in (("0", "1") if silent else ("1",)):
        return f"Plex hasn't turned on loudness for {track}"
    for key in ("loudness", "peak", "lra", "threshold", "gainOffset"):
        if not _same_number(audio.get(key), fields.get(f"ln:{key}")):
            return f"Plex shows a different {key} for {track}"
    return None


def _verify_streams(server: Any, streams: list[AudioStream]) -> None:
    by_item: dict[int, list[AudioStream]] = {}
    for stream in streams:
        by_item.setdefault(stream.metadata_item_id, []).append(stream)
    for item_id, expected in by_item.items():
        metadata = _ask_for_item(server, item_id)
        for stream in expected:
            if difference := _difference(metadata, stream):
                raise _unconfirmed(difference)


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


class GuardedLoudnessDb(LoudnessPlexDb):
    """The shared SQLite writer with loudness-specific identity and version gates, for a Plex on this machine."""

    def __init__(self, cfg: ServerConfig, server: Any) -> None:
        folder = configured_plex_folder(cfg, self.FEATURE_NAME)
        self.server = server
        super().__init__(folder, label=cfg.name, identity=lambda: plex_identity(server))

    def verify_streams(self, streams: list[AudioStream]) -> None:
        """Require Plex's API to serve the exact indexed streams and normalization values.

        Args:
            streams: Fresh database rows with complete loudness metadata.

        Raises:
            PublishError: Plex cannot yet serve the matching analysis; retry later.
        """
        self._identity(trust_recent=True)
        _verify_streams(self.server, streams)


def flag(result: dict, key: str, unreadable: str) -> bool:
    """A yes or no in a node's answer.

    Raises:
        PublishError: AGENT_UNAVAILABLE, saying ``unreadable``, when the answer has anything else there.
    """
    value = result.get(key)
    if not isinstance(value, bool):
        raise PublishError(unreadable, state=Capability.AGENT_UNAVAILABLE)
    return value


def _pause_after_busy_slice(deadline: float) -> None:
    """Let go of Plex's library lock between slices: a node write holds it while waiting on another file, so retrying
    at once would keep it taken ``WAIT_SLICE_S`` at a time."""
    time.sleep(max(0.0, min(BUSY_SLICE_PAUSE_S, deadline - time.monotonic())))


class RemoteNodeDb:
    """What a Plex database node needs on the app's side for any feature: the Plex identity read from Plex's API, the
    node call that turns a node that doesn't answer into an UNREACHABLE wait, the "next to another Plex" refusal and
    the file and schema checks. A feature's subclass says which route its operations take (``_node``) and how it
    words them (``WHAT``, ``UNREADABLE``).
    """

    # What the feature writes, for the refusal of a node beside another Plex.
    WHAT = "loudness measurements"
    # What the app says when an answer's fields aren't what this app expects.
    UNREADABLE = "The Plex database node sent a loudness answer this app can't read"

    def __init__(self, server: Any, remote: RemotePlexDb, *, server_name: str = "") -> None:
        """Create the transport.

        Args:
            server: The connected Plex.
            remote: That server's Plex database node, as ``plex_database`` resolves it.
            server_name: The server's name, for the refusal of a node beside a different Plex.
        """
        self.server = server
        self.server_name = server_name
        self.machine_identifier = ""
        self._remote = remote
        self._identity_read_at: float | None = None
        self._read: tuple[object, object] = (None, None)

    def _identity(self, *, trust_recent: bool = False) -> tuple[object, object]:
        if trust_recent and _recent(self._identity_read_at):
            return self._read
        self._identity_read_at = None
        self._read = plex_identity(self.server)
        self._identity_read_at = time.monotonic()
        return self._read

    def _node(self, operation: str, body: dict, *, deadline: float) -> dict:
        """One operation on the node, through the feature's route of ``RemotePlexDb``."""
        raise NotImplementedError

    def _send(self, operation: str, body: dict, *, deadline: float) -> dict:
        """One operation on the node; a node that doesn't answer is a database this app can't reach now.

        That is what a Plex this app can't reach in-process is (UNREACHABLE): the file waits and is tried again,
        instead of failing as a refusal does.
        """
        from ..markers.publishers.plex_remote import AgentUnreachableError

        try:
            return self._node(operation, body, deadline=deadline)
        except AgentUnreachableError as exc:
            raise PublishError(str(exc), state=Capability.UNREACHABLE) from exc
        except PublishError as exc:
            another = self._beside_another_plex(body.get("machine_identifier"), exc.state)
            if another:
                raise PublishError(another, state=Capability.MISCONFIGURED) from exc
            raise

    def _beside_another_plex(self, ours: object, state: Capability | None) -> str:
        """The refusal of a node beside a Plex other than ``ours`` (this server's), or "" when it isn't (or can't
        tell).

        The node only says it can't prove its database is this Plex's (MISCONFIGURED); when it names another Plex
        (a mistyped address), this says so the way Intro & Credits does, naming the node and the server.
        """
        if state is not Capability.MISCONFIGURED or not isinstance(ours, str) or not ours:
            return ""
        try:
            theirs = self._remote.node_machine_identifier()
        except PublishError:
            return ""
        if not theirs or theirs == ours:
            return ""
        agent = self._remote.agent_details()
        return beside_another_plex(agent.get("url", ""), self.server_name, self.WHAT, agent.get("name", ""))

    def _call(self, operation: str, body: dict, *, deadline: float, trust_recent: bool = True) -> dict:
        machine, version = self._identity(trust_recent=trust_recent)
        result = self._send(
            operation, {"machine_identifier": machine, "pms_version": version, **body}, deadline=deadline
        )
        if isinstance(machine, str):
            self.machine_identifier = machine
        return result

    def _report(self, operation: str, body: dict, *, deadline: float, identity: bool) -> CapabilityReport:
        from ..markers.publishers.plex_remote import NodeRefusedError, report_from_json

        try:
            if identity:
                result = self._call(operation, body, deadline=deadline)
            else:
                result = self._send(operation, body, deadline=deadline)
            report = report_from_json(result.get("report"))
            another = self._beside_another_plex(self._read[0], report.state) if identity else ""
            if another:
                report = CapabilityReport(Capability.MISCONFIGURED, another, report.details)
        except PublishError as exc:
            refused = {"node_refused": True} if isinstance(exc, NodeRefusedError) else {}
            report = CapabilityReport(exc.state or Capability.AGENT_UNAVAILABLE, str(exc), refused)
        except ValueError as exc:
            logger.debug("Plex database node: unreadable {} report: {}", self.WHAT, exc)
            report = CapabilityReport(Capability.AGENT_UNAVAILABLE, self.UNREADABLE)
        # The file checks ran on the node: a refusal of theirs is about the node, not this app (and names it).
        return node_wording(
            CapabilityReport(report.state, report.message, {**report.details, "agent": self._remote.agent_details()})
        )

    def file_checks(self, *, deadline: float) -> CapabilityReport:
        """The database file's checks, run on the node (found, local disk there, writable, held open by Plex)."""
        return self._report("file_checks", {}, deadline=deadline, identity=False)

    def capability(self, *, deadline: float) -> CapabilityReport:
        """The node's full loudness readiness: file checks, identity and tables."""
        return self._report("check", {}, deadline=deadline, identity=True)

    def _write_in_slices(
        self,
        operation: str,
        body: dict,
        *,
        deadline: float,
        source: SourceFingerprint | None,
        cancel_check: Callable[[], bool] | None,
        cancelled: str,
    ) -> dict:
        """Send one write with a deadline of at most ``WAIT_SLICE_S``, again while the database is busy.

        Args:
            operation: ``write`` or ``mark``.
            body: The operation's fields.
            deadline: When the write as a whole stops waiting for the database.
            source: Checked before each attempt; a changed file stops the write.
            cancel_check: Checked before each attempt; a cancel stops the write.
            cancelled: The message of a cancelled write.

        Returns:
            The answer's ``result``.

        Raises:
            PublishError: Cancelled, the source changed, or the node refused; ``DatabaseBusyError`` once the
                database stayed busy past ``deadline``.
        """
        started = time.monotonic()
        trust_recent = False
        while True:
            if cancel_check and cancel_check():
                raise PublishError(cancelled)
            if source is not None:
                source.verify()
            attempt_deadline = min(deadline, time.monotonic() + WAIT_SLICE_S)
            try:
                # The identity is proven on the first attempt; a retry a second later may reuse that proof.
                return self._call(operation, body, deadline=attempt_deadline, trust_recent=trust_recent)
            except DatabaseBusyError as exc:
                if time.monotonic() >= deadline:
                    if str(exc).startswith(PLEX_BUSY_PREFIX):
                        raise plex_busy_error(time.monotonic() - started) from exc
                    raise
            trust_recent = True
            _pause_after_busy_slice(deadline)


class RemoteLoudnessDb(RemoteNodeDb):
    """Plex's database through its Plex database node (the Plex helper), for a Plex on another machine.

    The node runs the very functions a local database runs (``plex_db.read_streams`` … ``mark_item``) on a
    :class:`LoudnessPlexDb` there, proving its database against the identity this app reads from Plex's API on every
    request. What needs this machine stays here: Plex's API (its identity and the playback check) and the source
    file, whose fingerprint is checked again just before each write is sent.

    The node keeps the undo record (``loudness-writes.jsonl`` in its own ``CONFIG_DIR``), because the undo tool has
    to run beside the database file with Plex stopped.

    A write can't be cancelled or see the source file while the node waits for Plex's lock, so it is sent with a
    deadline of one ``WAIT_SLICE_S`` at a time: before each attempt the cancel and the source file are checked here,
    and a busy answer is tried again until the write's own deadline, as the in-process writer checks between its
    lock-wait slices.
    """

    def _node(self, operation: str, body: dict, *, deadline: float) -> dict:
        return self._remote.loudness(operation, body, deadline=deadline, needs=LOUDNESS_AGENT_VERSION)

    def read_streams(self, plex_paths: list[str], *, deadline: float) -> tuple[list[AudioStream], bool]:
        """``plex_db.read_streams``, run on the node."""
        result = self._call("streams", {"plex_paths": list(plex_paths)}, deadline=deadline)
        try:
            raw = result["streams"]
            if not isinstance(raw, list):
                raise ValueError("streams must be a list")
            return [stream_from_json(stream) for stream in raw], flag(result, "in_plex", self.UNREADABLE)
        except (KeyError, ValueError) as exc:
            raise PublishError(self.UNREADABLE, state=Capability.AGENT_UNAVAILABLE) from exc

    def read_item_snapshot(self, metadata_item_id: int, *, deadline: float) -> tuple:
        """``plex_db.read_item_snapshot``, run on the node."""
        result = self._call("snapshot", {"metadata_item_id": metadata_item_id}, deadline=deadline)
        try:
            return snapshot_from_json(result.get("snapshot"))
        except ValueError as exc:
            raise PublishError(self.UNREADABLE, state=Capability.AGENT_UNAVAILABLE) from exc

    def write_stream(
        self,
        stream_id: int,
        fields: dict[str, str],
        *,
        deadline: float,
        expected: AudioStream | None = None,
        source: SourceFingerprint | None = None,
        cancel_check: Callable[[], bool] | None = None,
    ) -> bool:
        """``plex_db.write_stream``, run on the node; the source file and the cancel are checked here before each
        attempt."""
        body = {
            "stream_id": stream_id,
            "fields": dict(fields),
            "expected": stream_to_json(expected) if expected is not None else None,
        }
        result = self._write_in_slices(
            "write",
            body,
            deadline=deadline,
            source=source,
            cancel_check=cancel_check,
            cancelled="Loudness analysis cancelled before publication",
        )
        return flag(result, "written", self.UNREADABLE)

    def mark_item(
        self,
        metadata_item_id: int,
        *,
        deadline: float,
        expected: tuple | None = None,
        source: SourceFingerprint | None = None,
        cancel_check: Callable[[], bool] | None = None,
        skipped: frozenset[tuple[str, int, str]] = frozenset(),
    ) -> bool:
        """``plex_db.mark_item``, run on the node; the source file and the cancel are checked here before each
        attempt."""
        body = {
            "metadata_item_id": metadata_item_id,
            "expected": snapshot_to_json(expected) if expected is not None else None,
            "skipped": sorted([str(h), int(i), str(c)] for h, i, c in skipped),
        }
        result = self._write_in_slices(
            "mark",
            body,
            deadline=deadline,
            source=source,
            cancel_check=cancel_check,
            cancelled="Loudness analysis cancelled before marking the item",
        )
        return flag(result, "marked", self.UNREADABLE)

    def verify_streams(self, streams: list[AudioStream]) -> None:
        """Require Plex's API to serve the streams just written (see :meth:`GuardedLoudnessDb.verify_streams`)."""
        self._identity(trust_recent=True)
        _verify_streams(self.server, streams)


def create_audio_db(
    cfg: ServerConfig,
    server: Any,
    *,
    feature_name: str,
    local: Callable[[ServerConfig, Any], _Local],
    remote: Callable[..., _Remote],
    live_node_id: Callable[[], str | None] | None = None,
) -> _Local | _Remote:
    """A server's database for one audio feature, independently of Intro & Credits consent: through its Plex database
    node when one is set up, else the guarded local files.

    Args:
        cfg: The server's config.
        server: The live Plex client.
        feature_name: The feature's name at the start of a sentence, for the refusal of another server type.
        local: The guarded class for a Plex on this machine.
        remote: The class that goes through the node.
        live_node_id: A job's: the node the saved server uses now (``plex_remote.node_refusal``).

    Raises:
        PublishError: MISCONFIGURED when the server or its node settings can't be used.
    """
    from ..markers.publishers.plex_db import PlexMarkerPublisher
    from ..markers.publishers.plex_remote import NO_NODE_REFUSAL, plex_database
    from ..markers.settings import load_server
    from ..servers.base import ServerType

    if cfg.type is not ServerType.PLEX:
        raise PublishError(f"{feature_name} requires a Plex server", state=Capability.MISCONFIGURED)
    settings = load_server(cfg.markers, "plex")
    if settings.agent_enabled:
        db = plex_database(
            settings,
            path_provider=lambda: PlexMarkerPublisher.db_path_for(cfg),
            label=cfg.name or "",
            live_node_id=live_node_id,
        )
        return remote(server, cast("RemotePlexDb", db), server_name=cfg.name or "")
    plex = (cfg.markers or {}).get("plex") or {}
    agent = plex.get("agent") if isinstance(plex, dict) else None
    if isinstance(agent, dict) and agent.get("enabled"):
        # Switched on in a block that doesn't load (no node chosen): never fall back to a local folder the user
        # meant not to use.
        raise PublishError(NO_NODE_REFUSAL.message, state=Capability.MISCONFIGURED)
    return local(cfg, server)


def create_loudness_db(
    cfg: ServerConfig, server: Any, *, live_node_id: Callable[[], str | None] | None = None
) -> GuardedLoudnessDb | RemoteLoudnessDb:
    """The server's loudness database (``create_audio_db``)."""
    return create_audio_db(
        cfg,
        server,
        feature_name=GuardedLoudnessDb.FEATURE_NAME,
        local=GuardedLoudnessDb,
        remote=RemoteLoudnessDb,
        live_node_id=live_node_id,
    )


def audio_capability(create: Callable[[ServerConfig, Any], Any], server: Any, cfg: ServerConfig) -> CapabilityReport:
    """Check the backend ``create`` picks for the server, without changing Plex or requiring marker consent."""
    try:
        db = create(cfg, server)
    except PublishError as exc:
        return CapabilityReport(exc.state or Capability.UNREACHABLE, str(exc))
    return db.capability(deadline=time.monotonic() + BUSY_TIMEOUT_S)


def loudness_capability(server: Any, cfg: ServerConfig) -> CapabilityReport:
    """Whether loudness can be read and written for the server, or why not."""
    return audio_capability(create_loudness_db, server, cfg)
