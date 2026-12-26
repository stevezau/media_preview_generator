"""Fakes for tests of the app's side of a link: a clock that waits take time on, a signal for "that thread is
waiting", and a node that answers a mailbox from a thread of its own."""

from __future__ import annotations

import threading
import uuid
from collections import defaultdict
from collections.abc import Callable
from typing import Any

from media_preview_generator.nodes.link import wire
from media_preview_generator.nodes.link.hub import NodeLinks

NODE = "node-1"
PROCESS = "process-1"
APP_URL = "http://192.168.1.10:8080"
# Long enough that only a hang reaches it.
WAIT_S = 5.0
# The epoch time the shared fixtures say a node called at.
CALLED_AT = 1_700_000_000.0


def hello_fields(code: str, version: str, build: str = "") -> dict[str, Any]:
    """What a node says when it pairs, as the JSON it sends."""
    return {
        "link": wire.LINK_VERSION,
        "code": code,
        "node_uid": "uid-1",
        "process": "p-1",
        "name": "gaming-pc",
        "version": version,
        "build": build,
        "roles": ["worker"],
    }


class Background:
    """``fn`` on a thread; :meth:`result` returns what it returned, or raises what it raised."""

    def __init__(self, fn: Callable[[], Any]) -> None:
        self._value: Any = None
        self._error: BaseException | None = None
        self.thread = threading.Thread(target=self._run, args=(fn,), daemon=True)
        self.thread.start()

    def _run(self, fn: Callable[[], Any]) -> None:
        try:
            self._value = fn()
        except BaseException as exc:
            self._error = exc

    def result(self) -> Any:
        self.thread.join(WAIT_S)
        assert not self.thread.is_alive(), "the call never returned"
        if self._error is not None:
            raise self._error
        return self._value


class Waits:
    """Real waits that say which thread has started one."""

    def __init__(self) -> None:
        self._lock = threading.Lock()
        self._started: defaultdict[int | None, threading.Semaphore] = defaultdict(lambda: threading.Semaphore(0))

    def _of(self, ident: int | None) -> threading.Semaphore:
        with self._lock:
            return self._started[ident]

    def __call__(self, condition: threading.Condition, seconds: float) -> None:
        # Released under the hub's lock, which the wait then gives up: whoever sees this finds the thread waiting.
        self._of(threading.get_ident()).release()
        condition.wait(seconds)

    def of(self, call: Background) -> None:
        """Return once ``call``'s thread has started a wait."""
        assert self._of(call.thread.ident).acquire(timeout=WAIT_S), "the call never waited"


class FakeClock:
    """A clock that only moves when told to, or when something waits: the whole wait passes at once.

    While ``real`` is set, waits are real ones instead and the clock stands still.
    """

    def __init__(self) -> None:
        self.now = 1000.0
        self.real: Waits | None = None

    def __call__(self) -> float:
        return self.now

    def wait(self, condition: threading.Condition, seconds: float) -> None:
        if self.real is not None:
            self.real(condition, seconds)
        else:
            self.now += seconds

    # The two names of the ``time`` module the executor uses, for tests that put this clock in its place.
    def monotonic(self) -> float:
        return self.now

    def sleep(self, seconds: float) -> None:
        self.now += max(0.0, seconds)


def fake_links(**options: Any) -> tuple[NodeLinks, FakeClock]:
    clock = FakeClock()
    return NodeLinks(clock=clock, wait=clock.wait, **options), clock


def ask(links: NodeLinks, got: list[str] | None = None, *, process: str = PROCESS, node: str = NODE) -> list[dict]:
    return links.next(node, process, got or [], APP_URL, generation=links.generation(node))


def reply(
    links: NodeLinks,
    message_id: str,
    piece: int = 0,
    data: bytes = b"{}",
    *,
    last: bool = True,
    status: int | None = 200,
    process: str = PROCESS,
    node: str = NODE,
) -> None:
    links.answer(node, process, message_id, piece, last, status if piece == 0 else None, "application/json", data)


class LinkedNode:
    """A node on a thread: takes messages and posts what ``handle`` returns for each, in pieces."""

    def __init__(self, links: NodeLinks, handle: Callable[[dict], tuple[int, str, bytes]]) -> None:
        self.links = links
        self.handle = handle
        self.process = uuid.uuid4().hex
        self.messages: list[dict] = []
        # What the app refused one of its pieces with.
        self.refused: list[str] = []
        self.done = threading.Event()
        self._stop = False
        connected = threading.Event()
        links.on_connected(lambda _node_id: connected.set())
        self._thread = threading.Thread(target=self._run, daemon=True)
        self._thread.start()
        assert connected.wait(WAIT_S)

    def _run(self) -> None:
        got: list[str] = []
        while not self._stop:
            messages = self.links.next(NODE, self.process, got, APP_URL, generation=0)
            got = [message["id"] for message in messages]
            for message in messages:
                self.messages.append(message)
                threading.Thread(target=self._answer, args=(message,), daemon=True).start()

    def _answer(self, message: dict) -> None:
        status, content_type, body = self.handle(message)
        pieces = [body[i : i + wire.PIECE_BYTES] for i in range(0, len(body), wire.PIECE_BYTES)] or [b""]
        try:
            for number, data in enumerate(pieces):
                last = number == len(pieces) - 1
                first = status if number == 0 else None
                self.links.answer(NODE, self.process, message["id"], number, last, first, content_type, data)
        except wire.Refused as exc:
            self.refused.append(exc.kind)
        finally:
            self.done.set()

    def stop(self) -> None:
        self._stop = True
        self.links.forget(NODE)
        self._thread.join(WAIT_S)
