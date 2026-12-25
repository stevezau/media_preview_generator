"""Positively identify Plex's databases before voice activity reads or writes them.

It builds on the loudness guard (``loudness.guard``): the same proof that the files belong to the connected Plex and
that Plex is new enough, here for the library database and the blobs database beside it. A Plex on another machine
is reached through its Plex database node (``RemoteVoiceDb``).
"""

from __future__ import annotations

import base64
import sqlite3
import time
from collections.abc import Callable, Iterator
from contextlib import contextmanager
from typing import TYPE_CHECKING, Any, cast
from xml.etree import ElementTree

from ..loudness.guard import TRUST_S, LoudnessPlexDb, RemoteNodeDb, flag, plex_identity
from ..markers.publishers.base import Capability, CapabilityReport, PublishError
from ..markers.publishers.plex_db import (
    BUSY_TIMEOUT_S,
    LocalPlexDb,
    plex_blobs_db_path,
    publish_error_from_sqlite,
)
from .plex_db import (
    CANCELLED,
    LocalVoiceDb,
    VoicePart,
    WrittenUnconfirmed,
    blob_part_ids,
    check_blobs_schema,
    check_schema,
    part_from_json,
    part_to_json,
    read_parts,
    write_part,
)

if TYPE_CHECKING:
    from collections.abc import Sequence

    from ..loudness.plex_db import SourceFingerprint
    from ..markers.publishers.plex_remote import RemotePlexDb
    from ..servers.base import ServerConfig

# The Plex database node version that first ran voice activity.
VOICE_AGENT_VERSION = "1.3.0"
UNREADABLE = "The Plex database node sent a voice activity answer this app can't read"


def _voice_wording(message: str) -> str:
    """The shared file checks talk about markers; this says voice activity."""
    return (
        message.replace("Markers are only written", "Voice activity is only written")
        .replace("markers", "voice activity")
        .replace("Markers", "Voice activity")
    )


class VoicePlexDb(LocalVoiceDb, LoudnessPlexDb):
    """The shared SQLite writer for a Plex on this machine: the library database and ``blobs.db``, both proven to be
    the connected Plex's before each use."""

    FEATURE_NAME = "Voice activity"

    def __init__(
        self,
        folder: str,
        *,
        label: str,
        identity: Callable[[], tuple[object, object]],
        mountinfo_path: str = "/proc/self/mountinfo",
    ) -> None:
        super().__init__(folder, label=label, identity=identity, mountinfo_path=mountinfo_path)
        self.blobs = LocalPlexDb(lambda: plex_blobs_db_path(folder), label=label, mountinfo_path=mountinfo_path)

    def check_schema_for_read(self, conn: sqlite3.Connection) -> None:
        """``check_schema`` for a read, skipped when it passed in the last ``TRUST_S``."""
        if self._schema_proven_at is not None and time.monotonic() - self._schema_proven_at < TRUST_S:
            return
        self._schema_proven_at = None
        check_schema(conn)
        self._schema_proven_at = time.monotonic()

    def _prove_identity(self) -> None:
        self._identity(trust_recent=False)

    @contextmanager
    def _blobs_database(self, *, read_only: bool, deadline: float) -> Iterator[sqlite3.Connection]:
        self._identity(trust_recent=read_only)
        with super()._blobs_database(read_only=read_only, deadline=deadline) as conn:
            yield conn

    def file_checks(self, *, deadline: float) -> CapabilityReport:
        """Both files found, on a local disk, writable and held open by Plex, in voice activity wording."""
        report = LocalPlexDb.file_checks(self, deadline=deadline)
        if report.ready:
            report = self.blobs.file_checks(deadline=deadline)
        return CapabilityReport(report.state, _voice_wording(report.message), report.details)

    def capability(self, *, deadline: float) -> CapabilityReport:
        """The file checks, then the identity and both databases' tables: ready to read and write, or why not."""
        try:
            report = self.file_checks(deadline=deadline)
            if not report.ready:
                return report
            with self._database(read_only=True, deadline=deadline) as conn:
                check_schema(conn)
            with self._blobs_database(read_only=True, deadline=deadline) as conn:
                check_blobs_schema(conn)
        except PublishError as exc:
            return CapabilityReport(exc.state or Capability.UNREACHABLE, str(exc))
        except sqlite3.Error as exc:
            error = publish_error_from_sqlite(exc)
            return CapabilityReport(error.state or Capability.UNREACHABLE, str(error))
        return CapabilityReport(Capability.READY, "Plex voice activity is ready")


class GuardedVoiceDb(VoicePlexDb):
    """:class:`VoicePlexDb` for a configured Plex server on this machine."""

    def __init__(self, cfg: ServerConfig, server: Any) -> None:
        from ..servers.base import ServerType

        if cfg.type is not ServerType.PLEX:
            raise PublishError("Voice activity requires a Plex server", state=Capability.MISCONFIGURED)
        folder = str((cfg.output or {}).get("plex_config_folder") or "").strip()
        if not folder:
            raise PublishError("Set the local Plex config folder for voice activity", state=Capability.MISCONFIGURED)
        self.server = server
        super().__init__(folder, label=cfg.name, identity=lambda: plex_identity(server))

    def verify_parts(self, parts: Sequence[VoicePart]) -> None:
        """Require Plex's API to show voice activity on each part's media (``hasVoiceActivity="1"``).

        Raises:
            PublishError: Plex doesn't show it yet; retry later.
        """
        self._identity(trust_recent=True)
        _verify_parts(self.server, parts)


def _ask_plex(server: Any, key: str) -> Any:
    """Plex's answer to a metadata request.

    Only what a call to Plex can really raise counts as no answer, so a mistake in this app reaches the job's error
    handler. The exception's text stays out of the message: it can hold the token.

    Raises:
        PublishError: UNREACHABLE when Plex gave no usable answer.
    """
    # Imported here: the Plex database node imports this module and ships without plexapi.
    from plexapi.exceptions import PlexApiException

    try:
        answer = server._connect().query(key)
    except (OSError, PlexApiException, ElementTree.ParseError) as exc:  # requests' errors are OSErrors
        raise _not_answered(type(exc).__name__) from exc
    if answer is None:  # plexapi's answer to an empty body
        raise _not_answered("empty answer")
    return answer


def _not_answered(why: str) -> PublishError:
    return PublishError(
        f"Couldn't confirm the voice activity in Plex: Plex didn't answer ({why}). It is checked again on the next job.",
        state=Capability.UNREACHABLE,
    )


def _verify_parts(server: Any, parts: Sequence[VoicePart]) -> None:
    for part in parts:
        metadata = _ask_plex(server, f"/library/metadata/{part.metadata_item_id}")
        shown = [
            media.get("hasVoiceActivity") == "1"
            for media in metadata.findall(".//Media")
            for listed in media.findall("Part")
            if listed.get("id") == str(part.part_id) and listed.get("file") == part.file
        ]
        if len(shown) != 1 or not shown[0]:
            raise PublishError(
                f"Couldn't confirm the voice activity in Plex: Plex doesn't show it for {part.file} yet. "
                "It is checked again on the next job.",
                state=Capability.UNREACHABLE,
            )


class RemoteVoiceDb(RemoteNodeDb):
    """Plex's databases through its Plex database node, for a Plex on another machine.

    The node runs the very functions a local database runs (``plex_db.read_parts``, ``blob_part_ids`` and
    ``write_part``) on a :class:`VoicePlexDb` there, proving both files against the identity this app reads from Plex's
    API on every request. What needs this machine stays here: Plex's API (its identity and the read-back) and the
    audio file, whose fingerprint is checked again just before each write is sent.

    A write can't be cancelled or see the audio file while the node waits for Plex's lock, so it is sent a slice of
    ``WAIT_SLICE_S`` at a time (``_write_in_slices``). A slice that finds Plex's lock busy has changed neither
    database (``plex_db.write_part`` takes the library lock first), so trying again is safe.
    """

    WHAT = "voice activity"
    UNREADABLE = UNREADABLE

    def _node(self, operation: str, body: dict, *, deadline: float) -> dict:
        return self._remote.voice(operation, body, deadline=deadline, needs=VOICE_AGENT_VERSION)

    def read_parts(self, plex_paths: list[str], *, deadline: float) -> tuple[list[VoicePart], bool]:
        """``plex_db.read_parts``, run on the node."""
        result = self._call("parts", {"plex_paths": list(plex_paths)}, deadline=deadline)
        try:
            raw = result["parts"]
            if not isinstance(raw, list):
                raise ValueError("parts must be a list")
            return [part_from_json(part) for part in raw], flag(result, "in_plex", UNREADABLE)
        except (KeyError, ValueError) as exc:
            raise PublishError(UNREADABLE, state=Capability.AGENT_UNAVAILABLE) from exc

    def blob_part_ids(self, *, deadline: float) -> frozenset[int]:
        """``plex_db.blob_part_ids``, run on the node."""
        result = self._call("blob_ids", {}, deadline=deadline)
        raw = result.get("part_ids")
        if not isinstance(raw, list) or any(type(part_id) is not int for part_id in raw):
            raise PublishError(UNREADABLE, state=Capability.AGENT_UNAVAILABLE)
        return frozenset(raw)

    def write_part(
        self,
        part_id: int,
        blob: bytes,
        *,
        deadline: float,
        expected: VoicePart,
        source: SourceFingerprint | None = None,
        cancel_check: Callable[[], bool] | None = None,
        replace_own: str | None = None,
    ) -> bool:
        """``plex_db.write_part``, run on the node; the audio file and the cancel are checked here before each
        attempt."""
        body = {
            "part_id": part_id,
            "blob_b64": base64.b64encode(blob).decode("ascii"),
            "expected": part_to_json(expected),
            "replace_own": replace_own,
        }
        result = self._write_in_slices(
            "write", body, deadline=deadline, source=source, cancel_check=cancel_check, cancelled=CANCELLED
        )
        written = flag(result, "written", UNREADABLE)
        unconfirmed = result.get("unconfirmed")
        if isinstance(unconfirmed, str):
            raise WrittenUnconfirmed(unconfirmed)
        return written

    def verify_parts(self, parts: Sequence[VoicePart]) -> None:
        """Require Plex's API to show voice activity on each part's media (see :meth:`GuardedVoiceDb.verify_parts`)."""
        self._identity(trust_recent=True)
        _verify_parts(self.server, parts)


def read_blob_part_ids(db: GuardedVoiceDb | RemoteVoiceDb, *, deadline: float) -> frozenset[int]:
    """The ids of the parts with a voice activity blob, from a local database or through the node."""
    if isinstance(db, RemoteVoiceDb):
        return db.blob_part_ids(deadline=deadline)
    return blob_part_ids(db, deadline=deadline)


def read_voice_parts(
    db: GuardedVoiceDb | RemoteVoiceDb, plex_paths: list[str], *, deadline: float
) -> tuple[list[VoicePart], bool]:
    """``plex_db.read_parts`` on a local database or through the node."""
    if isinstance(db, RemoteVoiceDb):
        return db.read_parts(plex_paths, deadline=deadline)
    return read_parts(db, plex_paths, deadline=deadline)


def write_voice_part(
    db: GuardedVoiceDb | RemoteVoiceDb,
    part_id: int,
    blob: bytes,
    *,
    deadline: float,
    expected: VoicePart,
    source: SourceFingerprint | None = None,
    cancel_check: Callable[[], bool] | None = None,
    replace_own: str | None = None,
) -> bool:
    """``plex_db.write_part`` on a local database or through the node."""
    if isinstance(db, RemoteVoiceDb):
        return db.write_part(
            part_id,
            blob,
            deadline=deadline,
            expected=expected,
            source=source,
            cancel_check=cancel_check,
            replace_own=replace_own,
        )
    return write_part(
        db,
        part_id,
        blob,
        deadline=deadline,
        expected=expected,
        source=source,
        cancel_check=cancel_check,
        replace_own=replace_own,
    )


def create_voice_db(
    cfg: ServerConfig, server: Any, *, live_node_id: Callable[[], str | None] | None = None
) -> GuardedVoiceDb | RemoteVoiceDb:
    """The server's voice activity database: through its Plex database node when one is set up, else the guarded
    local files.

    Args:
        cfg: The server's config.
        server: The live Plex client.
        live_node_id: A job's: the node the saved server uses now (``plex_remote.node_refusal``).
    """
    from ..markers.publishers.plex_db import PlexMarkerPublisher
    from ..markers.publishers.plex_remote import NO_NODE_REFUSAL, plex_database
    from ..markers.settings import load_server
    from ..servers.base import ServerType

    if cfg.type is not ServerType.PLEX:
        raise PublishError("Voice activity requires a Plex server", state=Capability.MISCONFIGURED)
    settings = load_server(cfg.markers, "plex")
    if settings.agent_enabled:
        db = plex_database(
            settings,
            path_provider=lambda: PlexMarkerPublisher.db_path_for(cfg),
            label=cfg.name or "",
            live_node_id=live_node_id,
        )
        return RemoteVoiceDb(server, cast("RemotePlexDb", db), server_name=cfg.name or "")
    plex = (cfg.markers or {}).get("plex") or {}
    agent = plex.get("agent") if isinstance(plex, dict) else None
    if isinstance(agent, dict) and agent.get("enabled"):
        # Switched on in a block that doesn't load (no node chosen): never fall back to a local folder the user
        # meant not to use.
        raise PublishError(NO_NODE_REFUSAL.message, state=Capability.MISCONFIGURED)
    return GuardedVoiceDb(cfg, server)


def voice_capability(server: Any, cfg: ServerConfig) -> CapabilityReport:
    """Check the voice activity backend without changing Plex."""
    try:
        db = create_voice_db(cfg, server)
    except PublishError as exc:
        return CapabilityReport(exc.state or Capability.UNREACHABLE, str(exc))
    return db.capability(deadline=time.monotonic() + BUSY_TIMEOUT_S)
