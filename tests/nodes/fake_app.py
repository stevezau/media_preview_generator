"""The app's side of a node link, faked from the wire contract (``nodes.link.wire``), served over real HTTP.

``stand_in_app.py`` plays the same side apart from this one because the Mac workflow runs it with the system python3, so
it can use only the standard library.
"""

from __future__ import annotations

import threading
from collections import deque
from collections.abc import Callable
from typing import Any

from flask import Flask, Response, jsonify, request
from werkzeug.datastructures import Headers

from media_preview_generator.nodes.link import wire

NODE_ID = "entry-1"
LINK_KEY = "link-key-0123456789abcdef"
# The key of a link a node had before the test began.
OLD_KEY = "an-older-link-key-0123456789"
# How long ``next`` is held while there is nothing to hand out.
FAKE_HOLD_S = 0.03


class FakeApp:
    """Records what a node sends, and answers as a test tells it to."""

    def __init__(self) -> None:
        self.url = ""
        self.codes = {"K7QF29XM", "ABCD2345"}
        self.keys = {LINK_KEY, OLD_KEY}
        self.changed = threading.Condition()
        self.pairs: list[dict] = []
        self.nexts: list[dict] = []
        self.byes: list[dict] = []
        self.switches: list[dict] = []
        self.switch_script: deque[Callable[[], Any]] = deque()
        self.pieces: list[dict] = []
        self.events: list[str] = []
        self.queue: deque[dict] = deque()
        self.handed: dict[str, dict] = {}
        self.answers: dict[str, dict] = {}
        # What coming requests are answered with: a callable returning a response. Then ``*_always``, then as usual.
        self.pair_script: deque[Callable[[], Any]] = deque()
        self.next_script: deque[Callable[[], Any]] = deque()
        self.answer_script: deque[Callable[[], Any]] = deque()
        self.pair_always: Callable[[], Any] | None = None
        self.next_always: Callable[[], Any] | None = None
        self.answer_always: Callable[[], Any] | None = None
        # Send this many answers of ``next`` that hold messages into a dead connection.
        self.lose_next = 0
        self.piece_delay_s = 0.0
        # What ``next`` answers beside the messages.
        self.next_extra: dict[str, Any] = {"enabled": True}
        self.sending = 0
        self.most_sending = 0
        self.app = self._build()

    def send(self, message_id: str, method: str, path: str, body: Any = None) -> None:
        with self.changed:
            self.queue.append({"id": message_id, "method": method, "path": path, "body": body, "protocol": 1})
            self.changed.notify_all()

    def wait_for(self, predicate: Callable[[], bool], timeout: float = 10.0) -> None:
        with self.changed:
            assert self.changed.wait_for(predicate, timeout), "the node didn't do it in time"

    def done(self, message_id: str) -> dict:
        """The whole answer to a message, once its last piece is in."""
        self.wait_for(lambda: self.answers.get(message_id, {}).get("done", False))
        return self.answers[message_id]

    def _record(self, into: list, item: Any) -> None:
        with self.changed:
            into.append(item)
            self.changed.notify_all()

    def _build(self) -> Flask:
        app = Flask(__name__)

        def scripted(script: deque, always: Callable[[], Any] | None) -> Any:
            step = script.popleft() if script else always
            return step() if step is not None else None

        def not_the_node() -> Any:
            sent = request.headers.get("Authorization", "").removeprefix("Bearer ")
            if sent in self.keys and request.headers.get(wire.NODE_HEADER) == NODE_ID:
                return None
            return refusal(wire.KIND_AUTH, "The node's key isn't right.")()

        @app.post(wire.ROUTE_PAIR)
        def pair() -> Any:
            self._record(self.pairs, request.get_json())
            usual = {"node_id": NODE_ID, "key": LINK_KEY}
            told = scripted(self.pair_script, self.pair_always)
            if told is None and wire.clean_code(request.get_json().get("code")) not in self.codes:
                told = refusal(wire.KIND_CODE, "This code isn't valid.")()
            return told or jsonify(usual)

        @app.post(wire.ROUTE_NEXT)
        def next_messages() -> Any:
            body = request.get_json()
            self.events.append("next")
            self._record(self.nexts, {**body, "headers": Headers(list(request.headers))})
            refused = scripted(self.next_script, self.next_always) or not_the_node()
            if refused is not None:
                return refused
            with self.changed:
                # As the app does: a message the node didn't name goes back to the front.
                unnamed = [m for i, m in self.handed.items() if i not in set(body["got"])]
                self.queue.extendleft(reversed(unnamed))
                self.handed = {}
                self.changed.wait_for(lambda: bool(self.queue), FAKE_HOLD_S)
                messages = list(self.queue)
                self.queue.clear()
                self.handed = {m["id"]: m for m in messages}
                if messages and self.lose_next:
                    self.lose_next -= 1
                    return Response("the connection is gone", status=502, mimetype="text/plain")
            return jsonify({"messages": messages, **self.next_extra})

        @app.post(f"{wire.ROUTE_ANSWER}/<message_id>")
        def answer(message_id: str) -> Any:
            wrong_key = not_the_node()
            if wrong_key is not None:
                return wrong_key
            data = request.get_data()
            headers = Headers(list(request.headers))
            with self.changed:
                self.sending += 1
                self.most_sending = max(self.most_sending, self.sending)
            try:
                if self.piece_delay_s:
                    threading.Event().wait(self.piece_delay_s)
                number = int(headers[wire.PIECE_HEADER])
                self._record(self.pieces, {"id": message_id, "number": number, "size": len(data), "headers": headers})
                refused = scripted(self.answer_script, self.answer_always)
                if refused is not None:
                    return refused
                with self.changed:
                    entry = self.answers.setdefault(message_id, {"data": bytearray(), "expected": 0, "done": False})
                    if number == entry["expected"]:
                        entry["expected"] += 1
                        entry["data"] += data
                        if number == 0:
                            entry["status"] = int(headers[wire.STATUS_HEADER])
                            entry["content_type"] = headers.get("Content-Type", "")
                        entry["done"] = headers.get(wire.LAST_HEADER) == "1"
                        self.changed.notify_all()
                return jsonify({})
            finally:
                with self.changed:
                    self.sending -= 1

        @app.post(wire.ROUTE_ENABLED)
        def switch() -> Any:
            body = request.get_json()
            self._record(self.switches, {**body, "headers": Headers(list(request.headers))})
            refused = scripted(self.switch_script, None) or not_the_node()
            if refused is not None:
                return refused
            self.next_extra = {"enabled": body["enabled"]}
            return jsonify({"enabled": body["enabled"]})

        @app.post(wire.ROUTE_BYE)
        def bye() -> Any:
            refused = not_the_node()
            if refused is not None:
                return refused
            self.events.append("bye")
            self._record(self.byes, {**request.get_json(), "headers": Headers(list(request.headers))})
            return jsonify({})

        return app


def refusal(kind: str, message: str = "") -> Callable[[], Any]:
    """A scripted refusal, as the app words one."""
    return lambda: (jsonify(wire.error_body(kind, message)), wire.KIND_STATUS[kind])
