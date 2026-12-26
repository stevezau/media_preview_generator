"""One-time codes on the app's side, and the node record a right one gives.

A signed-in user makes a code (:meth:`Pairings.offer`); the node shows it (:meth:`Pairings.join`) and is saved with a
key of its own. Codes live in memory only, so a restart of the app ends them. Neither a code nor a key is ever logged.
"""

from __future__ import annotations

import re
import secrets
import threading
import time
from collections.abc import Callable
from dataclasses import dataclass

from loguru import logger

from .. import protocol
from ..registry import app_version, get_registry
from ..settings import find_node, is_linked, linked_record, server_agent
from . import wire
from .hub import get_links

STATE_WAITING = "waiting"
STATE_REFUSED = "refused"
STATE_CONNECTED = "connected"
STATE_EXPIRED = "expired"
_EXPIRED = {"state": STATE_EXPIRED, "kind": "", "message": "", "node_id": "", "was_here": False}

# The oldest goes when another is made, so opening the dialog again and again can't grow without end.
MAX_CODES = 20
KEY_BYTES = 32

OTHER_BUILD = (
    "This node is a different dev build from the app. Update both to the newest one, then run the command again."
)
SAVE_FAILED = "The app couldn't save the node. Check the app's log."


def is_release(version: str) -> bool:
    """Whether a version of this app is a released one, which has an image tag and a Mac download of its own.

    A dev build's version goes on after the third number. This is the version itself, not a release's tag, which may
    start with a ``v`` (``web/release_notes.py``).
    """
    return re.fullmatch(r"\d+\.\d+\.\d+", version) is not None


@dataclass(frozen=True)
class Hello:
    """What a node says when it pairs, already checked for type and length; ``code`` as ``wire.clean_code`` gives it."""

    link: int
    code: str
    node_uid: str
    process: str
    name: str
    version: str
    build: str
    roles: tuple[str, ...]


@dataclass(frozen=True)
class Offer:
    """A code as the dialog gets it; ``expires_at`` is in seconds since the epoch."""

    id: str
    code: str
    expires_at: float


@dataclass(frozen=True)
class Joined:
    """What the paired node is answered."""

    node_id: str
    key: str


@dataclass
class _Code:
    code: str
    # The node the code is for, or None for Add node.
    for_node: str | None
    deadline: float
    state: str = STATE_WAITING
    kind: str = ""
    message: str = ""
    # Once used: which machine, as which node, with which key, and whether the app already had it.
    node_uid: str = ""
    node_id: str = ""
    key: str = ""
    was_here: bool = False
    called_before: float | None = None


def _check_node(hello: Hello) -> None:
    """Refuse a node this app can't work with, whichever code it shows."""
    version = app_version()
    same_version = hello.version == version
    same_link = hello.link == wire.LINK_VERSION
    if not (same_link and same_version and protocol.same_build(hello.build, protocol.build_sha())):
        released = is_release(version) or is_release(hello.version)
        # Two dev builds, or one version built twice: there is no number that says which one to update.
        by_number = released and not same_version
        kind = wire.KIND_LINK_VERSION if not same_link else wire.KIND_VERSION if by_number else wire.KIND_BUILD
        if not by_number:
            raise wire.Refused(kind, OTHER_BUILD)
        raise wire.Refused(kind, f"This node is {hello.version} and the app is {version}. Run {version} on the node.")
    if protocol.ROLE_PLEX_DB in hello.roles or protocol.ROLE_WORKER not in hello.roles:
        raise wire.Refused(wire.KIND_ROLE, wire.PLEX_DB_NODE)


def _target(entry: _Code, hello: Hello, nodes: list[dict], servers: list) -> dict | None:
    """The saved node this machine takes over, or None for a new one.

    Raises:
        wire.Refused: The code is for another node, the machine is a copy of one that is connected, or the node's Plex
            database work needs its address.
    """
    same_machine = [n for n in nodes if n.get("node_uid") == hello.node_uid]
    if entry.for_node is None:
        existing = same_machine[0] if same_machine else None
        if existing is not None and get_links().connected(existing["id"]):
            raise wire.Refused(wire.KIND_OTHER_MACHINE, wire.other_machine(existing["name"]))
    else:
        existing = find_node(nodes, entry.for_node)
        if existing is None:
            raise wire.Refused(wire.KIND_CODE, wire.CODE_GONE)
        known = existing.get("node_uid")
        if known != hello.node_uid:
            # A node that already calls the app may move to another machine (New command). One added by address may
            # not: its code is there to move that very node. No machine may take a second entry.
            replaceable = is_linked(existing) or not known
            if not replaceable or any(n["id"] != existing["id"] for n in same_machine):
                name = existing.get("name")
                raise wire.Refused(wire.KIND_OTHER_NODE, f"This code is for {name}. Use Add node for a new one.")
    # Also one whose choice is switched off: it still names the node for when it is switched on again.
    if existing is not None and any((server_agent(s) or {}).get("node_id") == existing["id"] for s in servers):
        raise wire.Refused(wire.KIND_ROLE, wire.PLEX_DB_NODE)
    return existing


def _save(entry: _Code, hello: Hello) -> tuple[dict, bool]:
    """Store the paired node's record; returns it and whether the app already had the node."""
    from ...web.settings_manager import get_settings_manager

    sm = get_settings_manager()
    with sm.locked():
        nodes = sm.nodes
        existing = _target(entry, hello, nodes, sm.get("media_servers") or [])
        record = linked_record(
            name=hello.name,
            key=secrets.token_urlsafe(KEY_BYTES),
            node_uid=hello.node_uid,
            existing=existing,
            others=nodes,
        )
        if existing is None:
            nodes.append(record)
        else:
            nodes = [record if n.get("id") == existing["id"] else n for n in nodes]
        try:
            sm.update_nodes(nodes)
        except (ValueError, OSError) as exc:
            logger.error("Couldn't save the node {}: {}", record["name"], exc)
            raise wire.Refused(wire.KIND_BUSY, SAVE_FAILED) from exc
    return record, existing is not None


def _take_up(node_id: str) -> None:
    """Make the rest of the app see a node that has just paired, as after an edit."""
    from ...markers.inspect import forget_node_capability

    # Whatever connection the node had belongs to the old key, and may be another machine's.
    get_links().forget(node_id)
    get_registry().report_unavailable(node_id)
    forget_node_capability(node_id)


def _saved_node(node_id: str) -> dict | None:
    from ...web.settings_manager import get_settings_manager

    return find_node(get_settings_manager().nodes, node_id)


class Pairings:
    """The codes that are out, and the one place where one is turned into a node."""

    def __init__(self, clock: Callable[[], float] = time.monotonic) -> None:
        self._clock = clock
        # One at a time: two machines showing the same code must not both get a node.
        self._lock = threading.RLock()
        self._codes: dict[str, _Code] = {}

    def offer(self, node_id: str | None) -> Offer:
        """Make a code, for a new node or for the saved node ``node_id``."""
        code = wire.new_code()
        pairing_id = secrets.token_urlsafe(12)
        with self._lock:
            self._codes[pairing_id] = _Code(
                code=wire.clean_code(code), for_node=node_id, deadline=self._clock() + wire.CODE_TTL_S
            )
            while len(self._codes) > MAX_CODES:
                del self._codes[next(iter(self._codes))]
        return Offer(pairing_id, code, time.time() + wire.CODE_TTL_S)

    def state(self, pairing_id: str) -> dict:
        """What became of a code: ``{state, kind, message, node_id, was_here}``. The route adds the node's own facts."""
        with self._lock:
            entry = self._codes.get(pairing_id)
            if entry is None:
                return dict(_EXPIRED)
            state = entry.state
            if state == STATE_CONNECTED and not self._has_called(entry):
                state = STATE_WAITING  # the node was given its key and may not have been able to keep it
            if state != STATE_CONNECTED and self._clock() >= entry.deadline:
                return dict(_EXPIRED)
            return {
                "state": state,
                "kind": entry.kind,
                "message": entry.message,
                "node_id": entry.node_id or entry.for_node or "",
                "was_here": entry.was_here,
            }

    def knows(self, code: str, node_uid: str) -> bool:
        """Whether this machine may use this code (``code`` as ``wire.clean_code`` gives it)."""
        with self._lock:
            return self._find(code, node_uid) is not None

    def join(self, hello: Hello) -> Joined:
        """Save the node that shows a right code, and answer it its key.

        The same machine may show the same code again until it first calls, in case the answer was lost on the way.

        Raises:
            wire.Refused: The code is wrong, used or old, or this node can't be added. A right code stays usable.
        """
        with self._lock:
            entry = self._find(hello.code, hello.node_uid)
            if entry is None:
                raise wire.Refused(wire.KIND_CODE, wire.CODE_GONE)
            if entry.state == STATE_CONNECTED:
                return Joined(entry.node_id, entry.key)
            try:
                _check_node(hello)
                record, was_here = _save(entry, hello)
            except wire.Refused as exc:
                entry.state, entry.kind, entry.message = STATE_REFUSED, exc.kind, str(exc)
                logger.info("Refused a node that used a code: {}", exc)
                raise
            entry.state, entry.kind, entry.message = STATE_CONNECTED, "", ""
            entry.node_uid, entry.node_id, entry.key = hello.node_uid, record["id"], record["key"]
            entry.was_here = was_here
            _take_up(record["id"])
            entry.called_before = get_links().last_called(record["id"])
        logger.info("{} now connects to this app", record["name"])
        return Joined(record["id"], record["key"])

    def _find(self, code: str, node_uid: str) -> _Code | None:
        found = None
        for entry in self._codes.values():
            # Every code is compared, so the time taken says nothing about which one came close.
            if secrets.compare_digest(entry.code.encode(), code.encode()):
                found = entry
        if found is None or self._clock() >= found.deadline:
            return None
        if found.state == STATE_CONNECTED and not self._may_repeat(found, node_uid):
            return None
        return found

    @staticmethod
    def _has_called(entry: _Code) -> bool:
        """Whether the node has called with the key this code gave it."""
        return get_links().last_called(entry.node_id) != entry.called_before

    @staticmethod
    def _may_repeat(entry: _Code, node_uid: str) -> bool:
        if node_uid != entry.node_uid or Pairings._has_called(entry):
            return False
        record = _saved_node(entry.node_id)
        return record is not None and record.get("key") == entry.key


_pairings: Pairings | None = None
_pairings_lock = threading.Lock()


def get_pairings() -> Pairings:
    """The process's codes."""
    global _pairings
    with _pairings_lock:
        if _pairings is None:
            _pairings = Pairings()
        return _pairings


def set_pairings(pairings: Pairings | None) -> None:
    """Replace the process's codes (tests)."""
    global _pairings
    with _pairings_lock:
        _pairings = pairings
