"""The app's side of a feature of the Plex database node: the Plex identity it sends, how a node that doesn't answer or
sits beside another Plex is reported, and writes sent a slice of the lock wait at a time.
"""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from loguru import logger

from .errors import (
    PLEX_BUSY_PREFIX,
    Capability,
    CapabilityReport,
    DatabaseBusyError,
    PublishError,
    beside_another_plex,
    node_wording,
    plex_busy_error,
)
from .guarded import plex_identity, recently_proven
from .locks import WAIT_SLICE_S

if TYPE_CHECKING:
    from ..audio_jobs.fingerprint import SourceFingerprint
    from .remote import RemotePlexDb

# How long a node write waits after a busy slice before sending the next, so Plex can take the library lock between
# them.
BUSY_SLICE_PAUSE_S = 0.4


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
    WHAT: str
    # What the app says when an answer's fields aren't what this app expects.
    UNREADABLE: str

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
        if trust_recent and recently_proven(self._identity_read_at):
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
        from .remote import AgentUnreachableError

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
        from .remote import NodeRefusedError, report_from_json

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
            sent_nothing = isinstance(exc, NodeRefusedError) or isinstance(exc.__cause__, NodeRefusedError)  # ``_send``
            refused = {"node_refused": True} if sent_nothing else {}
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
        """The node's full readiness for the feature: file checks, identity and tables."""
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
