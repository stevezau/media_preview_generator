"""Loudness's database: the proven Plex database (``plex_db.guarded``) with loudness's tables and undo record, on this
machine or through a Plex database node, and the read-back through Plex's API.

A Plex database node imports this module for :class:`LoudnessPlexDb`, so everything at module
scope stays as light as ``markers/publishers``: the app's server and settings layers are imported where used.
"""

from __future__ import annotations

import sqlite3
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from ..audio_jobs.db_factory import audio_capability, create_audio_db
from ..filesystem import PROC_MOUNTINFO
from ..markers.publishers.base import Capability, CapabilityReport, PublishError
from ..plex_db.codec import decode_extra_data
from ..plex_db.guarded import ProvenPlexDb, ask_for_item, configured_plex_folder, plex_identity, unconfirmed
from ..plex_db.node_feature import RemoteNodeDb, flag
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

    from ..audio_jobs.fingerprint import SourceFingerprint
    from ..servers.base import ServerConfig
    from .plex_db import AudioStream


class LoudnessPlexDb(ProvenPlexDb):
    """Loudness's proven database, which also refuses writes while its undo record would be lost."""

    FEATURE_NAME = "Loudness analysis"
    WAL_REFUSAL = "Loudness writes require Plex's live WAL database"
    READY_MESSAGE = "Plex loudness analysis is ready"

    def __init__(
        self,
        folder: str,
        *,
        label: str,
        identity: Callable[[], tuple[object, object]],
        mountinfo_path: str = PROC_MOUNTINFO,
        undo_problem: str = "",
    ) -> None:
        """Create the database.

        Args:
            folder: Plex's config folder as this process sees it.
            label: The server's name, for log lines.
            identity: As for ``ProvenPlexDb``.
            mountinfo_path: For tests.
            undo_problem: Why the undo record wouldn't survive an update (a Plex database node's
                ``undo_record_problem``), or "": while set, the file checks are MISCONFIGURED, so nothing is written.
        """
        self._undo_problem = undo_problem
        super().__init__(folder, label=label, identity=identity, mountinfo_path=mountinfo_path)

    def _check_tables(self, conn: sqlite3.Connection) -> None:
        check_schema(conn)

    def file_checks(self, *, deadline: float) -> CapabilityReport:
        """The shared file checks; MISCONFIGURED while the undo record has nowhere lasting to go."""
        report = super().file_checks(deadline=deadline)
        if report.ready and self._undo_problem:
            return CapabilityReport(Capability.MISCONFIGURED, self._undo_problem)
        return report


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
        metadata = ask_for_item(server, item_id, "loudness")
        for stream in expected:
            if difference := _difference(metadata, stream):
                raise unconfirmed("loudness", difference)


class GuardedLoudnessDb(LoudnessPlexDb):
    """:class:`LoudnessPlexDb` for a configured Plex server on this machine."""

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


class RemoteLoudnessDb(RemoteNodeDb):
    """Plex's database through its Plex database node, for a Plex on another machine.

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

    WHAT = "loudness measurements"
    UNREADABLE = "The Plex database node sent a loudness answer this app can't read"

    def _node(self, operation: str, body: dict, *, deadline: float) -> dict:
        return self._remote.loudness(operation, body, deadline=deadline)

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


def loudness_capability(server: Any, cfg: ServerConfig) -> CapabilityReport:
    """Whether loudness can be read and written for the server, or why not."""
    return audio_capability(create_loudness_db, server, cfg)
