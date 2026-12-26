"""The app's side of the link: a mailbox for each node that calls, between ``NodeClient``'s calls and the node.

A call puts a message in the node's mailbox and waits; the node's request for messages takes it, and its requests with
the answer's pieces fill it. One lock guards every mailbox. Nothing under it does I/O, and every wait is on a condition
of that lock, so a thread waiting on one mailbox or message holds up no other.
"""

from __future__ import annotations

import secrets
import threading
import time
from collections import deque
from collections.abc import Callable, Iterable
from dataclasses import dataclass, field

from loguru import logger

from . import wire


class NotCalling(Exception):
    """The node isn't asking for messages, so it never got this one: nothing ran."""


class NoAnswer(Exception):
    """The node got the message and nothing came back in time: it may have run."""


class Dropped(Exception):
    """The node was removed while its answer was still to come."""


def _gone() -> wire.Refused:
    return wire.Refused(wire.KIND_GONE, "This app isn't waiting for that answer")


@dataclass(eq=False)
class _Message:
    id: str
    method: str
    path: str
    body: object
    protocol: int
    changed: threading.Condition
    # The process it was last handed to; None while nobody has had it.
    handed_to: str | None = None
    # The node has said it got it, or has begun answering.
    confirmed: bool = False
    status: int | None = None
    content_type: str = ""
    pieces: deque[bytes] = field(default_factory=deque)
    next_piece: int = 0
    complete: bool = False
    # Nobody will read any more of it.
    gone: bool = False


@dataclass(eq=False)
class _Node:
    changed: threading.Condition
    # The connected node process; None before its first request and after its bye.
    process: str | None = None
    seen: float = 0.0
    last_called: float | None = None
    app_url: str = ""
    # Requests for messages being held, and the number of the newest one: an older one gives way to it.
    waiting: int = 0
    asked: int = 0
    queue: deque[_Message] = field(default_factory=deque)
    # Every message whose caller still wants it, in the order sent.
    messages: dict[str, _Message] = field(default_factory=dict)


class NodeLinks:
    """Every linked node's mailbox.

    Args:
        clock: Monotonic seconds.
        wall_clock: Epoch seconds, for when a node last called.
        wait: Waits on a condition for at most some seconds (tests move their clock here).
    """

    def __init__(
        self,
        *,
        clock: Callable[[], float] = time.monotonic,
        wall_clock: Callable[[], float] = time.time,
        wait: Callable[[threading.Condition, float], object] = threading.Condition.wait,
    ) -> None:
        self._clock = clock
        self._wall_clock = wall_clock
        self._wait = wait
        self._lock = threading.Lock()
        self._nodes: dict[str, _Node] = {}
        # How often each node's mailbox was dropped (:meth:`generation`).
        self._dropped: dict[str, int] = {}
        self._listeners: list[Callable[[str], None]] = []

    # ------------------------------------------------------------------ the node's requests

    def generation(self, node_id: str) -> int:
        """Which of the node's mailboxes is the present one. Read before its key is checked and given to :meth:`next`,
        so a request that came with a key replaced meanwhile can't open a mailbox under the new one."""
        with self._lock:
            return self._dropped.get(node_id, 0)

    def next(self, node_id: str, process: str, got: Iterable[str], app_url: str, *, generation: int) -> list[dict]:
        """The node asks for messages; held for up to ``wire.HOLD_S`` while there are none.

        Args:
            node_id: The app's id of the node.
            process: The node process's own id.
            got: The ids of the messages it received since it last heard an answer to this.
            app_url: The address it reaches this app at.
            generation: :meth:`generation` from before the request's key was checked.

        Returns:
            ``[{"id", "method", "path", "body", "protocol"}]``, oldest first.

        Raises:
            wire.Refused: Another process is connected as this node, or it was removed or paired again since its key
                was checked.
        """
        with self._lock:
            if generation != self._dropped.get(node_id, 0):
                raise wire.Refused(wire.KIND_AUTH, wire.UNKNOWN_KEY)
            node = self._nodes.get(node_id)
            if node is None:
                node = self._nodes[node_id] = _Node(threading.Condition(self._lock))
            connected = self._connected(node)
            if connected and node.process != process:
                raise wire.Refused(wire.KIND_OTHER_MACHINE, "Another machine is already connected as this node")
            node.process = process
            node.app_url = app_url
            self._heard(node)
            node.asked += 1
            mine = node.asked
            node.changed.notify_all()
            self._settle(node, set(got))
            node.waiting += 1
        try:
            if not connected:
                self._tell_listeners(node_id)
            with self._lock:
                self._wait_until(node.changed, lambda: mine != node.asked or bool(node.queue), wire.HOLD_S)
                if mine != node.asked:
                    return []
                return [self._hand_out(node.queue.popleft(), process) for _ in range(len(node.queue))]
        finally:
            with self._lock:
                node.waiting -= 1

    def answer(
        self,
        node_id: str,
        process: str,
        message_id: str,
        piece: int,
        last: bool,
        status: int | None,
        content_type: str,
        data: bytes,
    ) -> None:
        """One piece of the node's answer to a message, waiting while the reader is ``wire.PIECES_AHEAD`` behind.

        Args:
            node_id: The app's id of the node.
            process: The node process's own id.
            message_id: The message answered.
            piece: Its number, from 0.
            last: Whether the answer ends with it.
            status: The answer's HTTP status, read on piece 0.
            content_type: The answer's content type, read on piece 0.
            data: The bytes.

        Raises:
            wire.Refused: ``gone`` when nobody waits for this answer from this process, ``busy`` when the reader made no
                room in time, ``request`` for a piece out of order or a first one without a status.
        """
        with self._lock:
            node = self._nodes.get(node_id)
            message = node.messages.get(message_id) if node else None
            if node is None or message is None or message.handed_to != process:
                raise _gone()
            if node.process == process:
                self._heard(node)
            self._confirm(node, message)

            def room() -> bool:
                return message.gone or piece < message.next_piece or len(message.pieces) < wire.PIECES_AHEAD

            if not self._wait_until(message.changed, room, wire.PIECE_HOLD_S):
                raise wire.Refused(wire.KIND_BUSY, "This app is still reading the earlier pieces. Send this one again")
            if message.gone:
                raise _gone()
            if piece < message.next_piece:
                return  # Sent again because the first answer to it was lost.
            if piece > message.next_piece or message.complete:
                raise wire.Refused(wire.KIND_REQUEST, f"Piece {piece} isn't the next one")
            if piece == 0:
                if status is None:
                    raise wire.Refused(wire.KIND_REQUEST, "The first piece needs the answer's status")
                message.status, message.content_type = status, content_type
            if data:
                message.pieces.append(data)
            message.next_piece += 1
            message.complete = last
            message.changed.notify_all()

    def bye(self, node_id: str, process: str) -> None:
        """The node process is stopping: the next one may connect at once."""
        with self._lock:
            node = self._nodes.get(node_id)
            if node is None or node.process != process:
                return
            node.process = None
            node.asked += 1
            node.changed.notify_all()

    # ------------------------------------------------------------------ the app's calls

    def send(
        self,
        node_id: str,
        method: str,
        path: str,
        body: object,
        protocol: int,
        *,
        connect_timeout: float,
        read_timeout: float,
    ) -> Answer:
        """Send one message and wait for its answer to begin.

        Args:
            node_id: The app's id of the node.
            method: The HTTP method the node runs it with.
            path: The node route, with its query.
            body: The parsed JSON body, or None.
            protocol: The node protocol the call speaks.
            connect_timeout: How long the node has to take the message.
            read_timeout: How long it has to begin its answer, once it has said it got the message. One handed out
                into a dead connection goes out again when the node next asks, for up to ``wire.GONE_S``.

        Returns:
            The answer; close it once read.

        Raises:
            NotCalling: The node didn't take it.
            NoAnswer: It took it and no answer began in time.
            Dropped: The node was removed meanwhile.
        """
        with self._lock:
            node = self._nodes.get(node_id)
            if node is None or not self._connected(node):
                raise NotCalling
            message = _Message(secrets.token_hex(16), method, path, body, protocol, threading.Condition(self._lock))
            node.messages[message.id] = message
            node.queue.append(message)
            node.changed.notify_all()
            try:
                self._wait_until(
                    message.changed, lambda: message.handed_to is not None or message.gone, connect_timeout
                )
                if message.handed_to is None:
                    raise NotCalling
                self._wait_until(message.changed, lambda: message.confirmed or message.gone, wire.GONE_S)
                if not message.confirmed:
                    raise Dropped if message.gone else NoAnswer
                self._wait_until(message.changed, lambda: message.status is not None or message.gone, read_timeout)
                if message.status is None:
                    raise Dropped if message.gone else NoAnswer
            except BaseException:
                self._discard(node, message)
                raise
            return Answer(self, node, message)

    def read(self, message: _Message, amount: int, timeout: float) -> bytes:
        """For :meth:`Answer.read`."""
        with self._lock:
            if not self._wait_until(
                message.changed, lambda: bool(message.pieces) or message.complete or message.gone, timeout
            ):
                raise NoAnswer
            if not message.pieces:
                if message.complete:
                    return b""
                raise Dropped
            piece = message.pieces.popleft()
            if len(piece) > amount:
                message.pieces.appendleft(piece[amount:])
                piece = piece[:amount]
            message.changed.notify_all()
            return piece

    def close(self, node: _Node, message: _Message) -> None:
        """For :meth:`Answer.close`."""
        with self._lock:
            self._discard(node, message)

    # ------------------------------------------------------------------ what else the app asks

    def connected(self, node_id: str) -> bool:
        """Whether the node is asking for messages."""
        with self._lock:
            node = self._nodes.get(node_id)
            return node is not None and self._connected(node)

    def last_called(self, node_id: str) -> float | None:
        """When (epoch seconds) the node last called since this app started, or None."""
        with self._lock:
            node = self._nodes.get(node_id)
            return node.last_called if node else None

    def app_url(self, node_id: str) -> str:
        """The address the node last said it reaches this app at ("" before it called)."""
        with self._lock:
            node = self._nodes.get(node_id)
            return node.app_url if node else ""

    def forget(self, node_id: str) -> None:
        """Drop the mailbox of a node that was removed or given a new key, waking whoever waits on it."""
        with self._lock:
            self._dropped[node_id] = self._dropped.get(node_id, 0) + 1
            node = self._nodes.pop(node_id, None)
            if node is None:
                return
            node.process = None
            node.asked += 1
            node.changed.notify_all()
            for message in list(node.messages.values()):
                self._discard(node, message)

    def on_connected(self, listener: Callable[[str], None]) -> None:
        """Call ``listener(node_id)`` each time a node that wasn't connected asks for messages."""
        with self._lock:
            if listener not in self._listeners:
                self._listeners.append(listener)

    # ------------------------------------------------------------------ under the lock

    def _wait_until(self, condition: threading.Condition, done: Callable[[], bool], timeout: float) -> bool:
        deadline = self._clock() + timeout
        while not done():
            left = deadline - self._clock()
            if left <= 0:
                return False
            self._wait(condition, left)
        return True

    def _connected(self, node: _Node) -> bool:
        return node.process is not None and (node.waiting > 0 or self._clock() - node.seen <= wire.GONE_S)

    def _heard(self, node: _Node) -> None:
        node.seen = self._clock()
        node.last_called = self._wall_clock()

    def _confirm(self, node: _Node, message: _Message) -> None:
        message.confirmed = True
        if message in node.queue:
            node.queue.remove(message)
        message.changed.notify_all()

    def _settle(self, node: _Node, got: set[str]) -> None:
        """Confirm what the node says it got; what it was handed and doesn't name goes back to the front."""
        again = []
        for message in node.messages.values():
            if message.handed_to is None or message.confirmed:
                continue
            if message.id in got:
                self._confirm(node, message)
            elif message not in node.queue:
                again.append(message)
        node.queue.extendleft(reversed(again))

    def _hand_out(self, message: _Message, process: str) -> dict:
        message.handed_to = process
        message.changed.notify_all()
        return {
            "id": message.id,
            "method": message.method,
            "path": message.path,
            "body": message.body,
            "protocol": message.protocol,
        }

    def _discard(self, node: _Node, message: _Message) -> None:
        message.gone = True
        node.messages.pop(message.id, None)
        if message in node.queue:
            node.queue.remove(message)
        message.changed.notify_all()

    def _tell_listeners(self, node_id: str) -> None:
        with self._lock:
            listeners = list(self._listeners)
        for listener in listeners:
            try:
                listener(node_id)
            except Exception:
                logger.exception("Couldn't act on node {} connecting", node_id)


class Answer:
    """A node's answer to one message, read as it arrives."""

    def __init__(self, links: NodeLinks, node: _Node, message: _Message) -> None:
        self._links = links
        self._node = node
        self._message = message
        self.status: int = message.status or 0
        self.content_type = message.content_type

    def read(self, amount: int, timeout: float) -> bytes:
        """Up to ``amount`` bytes, b"" once the answer has ended.

        Raises:
            NoAnswer: Nothing more came within ``timeout``.
            Dropped: The node was removed partway.
        """
        return self._links.read(self._message, amount, timeout)

    def close(self) -> None:
        """Stop reading: the node is told ``gone`` for whatever it still sends."""
        self._links.close(self._node, self._message)


_links: NodeLinks | None = None
_links_lock = threading.Lock()


def get_links() -> NodeLinks:
    """The process-wide mailboxes."""
    global _links
    with _links_lock:
        if _links is None:
            _links = NodeLinks()
        return _links


def set_links(links: NodeLinks | None) -> None:
    """Replace the process-wide mailboxes (tests)."""
    global _links
    with _links_lock:
        _links = links
