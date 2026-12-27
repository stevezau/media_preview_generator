"""A worker node that calls the app (``APP_URL``): it pairs once with a code, then asks for messages and runs them.

One thread asks. :data:`MESSAGE_THREADS` run the messages against the node's own routes (``link_messages``).
The contract with the app is ``nodes.link.wire``.
"""

from __future__ import annotations

import hashlib
import queue
import threading
import time
import uuid
from collections import deque

import requests
from loguru import logger

from ... import __version__
from .. import protocol
from ..link import wire
from .identity import Link, NodeIdentity, load_link, store_link
from .link_app import CONNECT_TIMEOUT_S, AppConnection, AppProblem, AppUnreachable, Timing
from .link_messages import MessageRunner

# A thread is held for as long as its result takes to send, and a node with many workers can have many results on the
# way: there must be threads left for the app's questions, or it takes the node for gone.
MESSAGE_THREADS = 32
# The ids kept so a message the app sends again isn't run again. It does so right after a lost connection.
SEEN_MESSAGES = 1000

# What the app may say about a code. A node that already has a link then goes on using that.
_OTHER_VERSION = (wire.KIND_LINK_VERSION, wire.KIND_VERSION, wire.KIND_BUILD)
_CODE_REFUSALS = (*_OTHER_VERSION, wire.KIND_CODE, wire.KIND_ROLE, wire.KIND_OTHER_NODE)
_REMOVED = (
    "This node was removed from the app, or set up again on another machine. Open Add node in the app and copy a new "
    "command."
)


def hash_code(code: str) -> str:
    """What node.json keeps of the code a node paired with."""
    return hashlib.sha256((wire.clean_code(code) or code).encode("utf-8", "surrogateescape")).hexdigest()


class SeenMessages:
    """The ids of the last ``size`` messages taken."""

    def __init__(self, size: int = SEEN_MESSAGES) -> None:
        self._order: deque[str] = deque()
        self._ids: set[str] = set()
        self._size = size

    def first_time(self, message_id: str) -> bool:
        """Whether this id is new; it is remembered from now on."""
        if message_id in self._ids:
            return False
        self._ids.add(message_id)
        self._order.append(message_id)
        if len(self._order) > self._size:
            self._ids.discard(self._order.popleft())
        return True


class LinkRunner:
    """The node's side of its link to the app.

    Args:
        app_url: ``APP_URL``, cleaned.
        code: ``NODE_CODE``, or "".
        config_dir: Where ``node.json`` lives.
        me: This node; its key is the one its own routes take.
        local_url: Where those routes are.
        roles: The roles it serves.
        timing: For tests.
    """

    def __init__(
        self,
        app_url: str,
        code: str,
        config_dir: str,
        me: NodeIdentity,
        local_url: str,
        roles: list[str],
        *,
        timing: Timing | None = None,
    ) -> None:
        self._code = code.strip()
        self._config_dir = config_dir
        self._me = me
        self._roles = list(roles)
        self._timing = timing or Timing()
        self._process = uuid.uuid4().hex
        self._app = AppConnection(app_url)
        self._stopping = threading.Event()
        self._messages = MessageRunner(self._app, local_url, me.key, self._process, self._timing, self._stopping)
        self._queue: queue.Queue[dict | None] = queue.Queue()
        self._link: Link | None = None
        self._said = ""
        # The app's on/off switch for this node, as it last said; None until it has (an app that doesn't say).
        self.enabled: bool | None = None
        # (state, the last thing that went wrong). Replaced whole, so another thread reads a matching pair.
        self._status = ("connecting", "")
        # A new code the app refused while the old link stays in use: still worth saying once connected.
        self._refusal = ""
        self._asker = threading.Thread(target=self._ask, name="node-link-ask", daemon=True)
        self._workers = [
            threading.Thread(target=self._work, name=f"node-link-run-{n}", daemon=True) for n in range(MESSAGE_THREADS)
        ]

    def start(self) -> None:
        for thread in (*self._workers, self._asker):
            thread.start()

    def status(self) -> dict:
        """How the connection is going, for ``/v1/health`` (the Mac installer reads it).

        Returns:
            ``url``, ``state`` (``connecting``, ``connected`` or ``refused``) and ``problem``, as logged or "".
        """
        state, problem = self._status
        return {"url": self._app.url, "state": state, "problem": problem}

    def set_enabled(self, enabled: bool) -> bool:
        """Ask the app to turn this node's switch on or off.

        Args:
            enabled: False pauses the node.

        Returns:
            The switch as the app saved it.

        Raises:
            AppProblem: There is no connection yet, or the app can't be asked or refused.
        """
        link = self._link
        if link is None:
            raise AppProblem("This node hasn't connected to the app yet.")
        body = {"link": wire.LINK_VERSION, "enabled": enabled}
        try:
            answer = self._app.post(wire.ROUTE_ENABLED, body=body, headers=self._auth(link))
        except AppProblem as problem:
            if problem.kind == wire.KIND_AUTH:
                raise AppProblem(_REMOVED, kind=problem.kind) from problem
            raise
        saved = answer.get("enabled")
        if type(saved) is not bool:
            raise AppProblem(f"{self._app.url} didn't answer as the app.")
        self.enabled = saved
        return saved

    def stop(self, wait_s: float) -> None:
        """Stop asking, give the answers being sent ``wait_s``, then tell the app this process is leaving.

        A request the app is still holding ends when the app answers it; its thread isn't waited for past ``wait_s``.
        """
        if self._stopping.is_set():
            return
        deadline = time.monotonic() + wait_s
        self._stopping.set()
        for _ in self._workers:
            self._queue.put(None)
        for thread in self._workers:
            thread.join(max(0.0, deadline - time.monotonic()))
        self._messages.abandon.set()
        if self._link is not None:
            timeout = (min(CONNECT_TIMEOUT_S, self._timing.bye_timeout_s), self._timing.bye_timeout_s)
            body = {"link": wire.LINK_VERSION, "process": self._process}
            try:
                self._app.post(wire.ROUTE_BYE, body=body, headers=self._auth(self._link), timeout=timeout)
            except AppProblem:
                pass  # the app notices the silence by itself
        self._asker.join(max(0.0, deadline - time.monotonic()))

    def _say(self, message: str, level: str = "WARNING") -> None:
        """Log a change of state once, not at every try."""
        if message != self._said:
            self._said = message
            logger.log(level, "{}", message)

    def _delay(self, attempt: int) -> float:
        delays = self._timing.retry_delays_s
        return delays[min(attempt, len(delays) - 1)]

    @staticmethod
    def _auth(link: Link) -> dict[str, str]:
        return {"Authorization": f"Bearer {link.key}", wire.NODE_HEADER: link.node_id}

    def _ask(self) -> None:
        try:
            link = load_link(self._config_dir)
            if self._code and (link is None or link.code_hash != hash_code(self._code)):
                link = self._pair(link)
            if link is not None and not self._stopping.is_set():
                self._link = link
                self._take_messages(link)
        except (Exception, SystemExit) as exc:  # the thread would otherwise end without a word
            # The kind only: an exception's text and traceback can hold a key.
            message = f"The connection to the app stopped ({type(exc).__name__}). Restart the node."
            self._status = ("connecting", message)
            logger.error("{}", message)

    def _pair(self, old: Link | None) -> Link | None:
        """Trade the code for a link. ``old`` when the code is refused and there is one; None when there is neither."""
        body = {
            "link": wire.LINK_VERSION,
            "code": wire.clean_code(self._code) or self._code,
            "node_uid": self._me.id,
            "process": self._process,
            "name": self._me.name,
            "version": __version__,
            "build": protocol.build_sha(),
            "roles": self._roles,
        }
        attempt = 0
        while not self._stopping.is_set():
            wait_s = self._delay(attempt)
            try:
                return self._paired(self._app.post(wire.ROUTE_PAIR, body=body))
            except AppProblem as problem:
                message = str(problem)
                if isinstance(problem, AppUnreachable):
                    message += " Check the address in the command."
                if old is not None and problem.kind in _CODE_REFUSALS:
                    self._refusal = f"{message} The node keeps the connection it already has."
                    self._status = ("connecting", self._refusal)
                    self._say(self._refusal)
                    return old
                self._status = ("refused" if problem.kind == wire.KIND_CODE else "connecting", message)
                self._say(message, "ERROR" if problem.kind else "WARNING")
                if problem.kind == wire.KIND_CODE:
                    return None
                if problem.kind in _OTHER_VERSION:
                    wait_s = self._timing.refused_retry_s
            except OSError as exc:
                message = f"Couldn't save the connection in node.json: {exc.strerror or type(exc).__name__}"
                self._status = ("connecting", message)
                self._say(message, "ERROR")
            attempt += 1
            if self._stopping.wait(wait_s):
                break
        return None

    def _paired(self, answer: dict) -> Link:
        key, node_id = answer.get("key"), answer.get("node_id")
        if not (isinstance(key, str) and protocol.sendable_key(key)) or not (
            isinstance(node_id, str) and protocol.sendable_key(node_id)
        ):
            raise AppProblem(f"{self._app.url} didn't answer as the app. Check the address in the command.")
        link = Link(url=self._app.url, key=key, node_id=node_id, code_hash=hash_code(self._code))
        store_link(self._config_dir, link)
        return link

    def _take_messages(self, link: Link) -> None:
        seen = SeenMessages()
        got: list[str] = []
        attempt = 0
        other_since: float | None = None
        timeout = (CONNECT_TIMEOUT_S, wire.NEXT_READ_TIMEOUT_S)
        while not self._stopping.is_set():
            body = {"link": wire.LINK_VERSION, "process": self._process, "app_url": self._app.url, "got": got}
            try:
                answer = self._app.post(wire.ROUTE_NEXT, body=body, headers=self._auth(link), timeout=timeout)
            except AppProblem as problem:
                message = _REMOVED if problem.kind == wire.KIND_AUTH else str(problem)
                self._status = ("connecting", message)
                if problem.kind != wire.KIND_OTHER_MACHINE:
                    other_since = None
                    self._say(message)
                else:
                    other_since = time.monotonic() if other_since is None else other_since
                    if time.monotonic() - other_since >= self._timing.other_machine_after_s:
                        self._say(message)
                refused = problem.kind == wire.KIND_AUTH
                self._stopping.wait(self._timing.refused_retry_s if refused else self._delay(attempt))
                attempt += 1
                continue
            attempt, other_since = 0, None
            self._status = ("connected", self._refusal)
            switched = answer.get("enabled")
            self.enabled = switched if type(switched) is bool else None
            self._say(f"Connected to the app at {self._app.url}", "INFO")
            sent = answer.get("messages")
            messages = [m for m in sent if isinstance(m, dict)] if isinstance(sent, list) else []
            by_id = {m["id"]: m for m in messages if isinstance(m.get("id"), str)}
            # Named in the next request, also the ones seen before: the app sends a message until it is named.
            got = list(by_id)
            for message_id, taken in by_id.items():
                if seen.first_time(message_id):
                    self._queue.put(taken)

    def _work(self) -> None:
        with requests.Session() as session:
            session.trust_env = False  # this machine's own routes: never through a proxy
            while (message := self._queue.get()) is not None:
                link = self._link
                assert link is not None  # messages only come over a link
                try:
                    self._messages.run(session, link, message)
                except Exception as exc:  # the thread must go on to the next message
                    logger.error("Couldn't run a message from the app: {}", type(exc).__name__)
