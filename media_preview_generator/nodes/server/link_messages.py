"""Runs one message from the app on the node's own routes and sends the answer back in pieces."""

from __future__ import annotations

import json
import threading
import time
import urllib.parse
from typing import Any

import requests
from loguru import logger
from urllib3.exceptions import HTTPError

from .. import protocol
from ..link import wire
from .identity import Link
from .link_app import CONNECT_TIMEOUT_S, AppConnection, AppProblem, Timing

METHODS = ("GET", "POST", "DELETE")
# The node's slowest route is a GPU re-check, which the app waits 120 s for (``client.GPU_RESCAN_TIMEOUT_S``).
LOCAL_READ_TIMEOUT_S = 150.0
# The app holds a piece for up to 20 s while its reader is behind.
PIECE_READ_TIMEOUT_S = 30.0
# Pieces on their way to the app at once, over all messages: the app's web server has few threads.
PIECES_AT_ONCE = 2


def _read_piece(raw: Any) -> bytes:
    """The next ``wire.PIECE_BYTES`` of an answer, fewer only at its end."""
    parts: list[bytes] = []
    wanted = wire.PIECE_BYTES
    while wanted:
        part = raw.read(wanted)
        if not part:
            break
        parts.append(part)
        wanted -= len(part)
    return b"".join(parts)


class MessageRunner:
    """Shared by the threads that run messages.

    Args:
        app: The connection to the app.
        local_url: Where this node's own routes are.
        key: The key those routes take.
        process: This process's id.
        timing: How long to wait between tries.
        stopping: Set once the node stops: a piece that failed isn't tried again.
    """

    def __init__(
        self, app: AppConnection, local_url: str, key: str, process: str, timing: Timing, stopping: threading.Event
    ) -> None:
        self._app = app
        self._local_url = local_url
        self._key = key
        self._process = process
        self._timing = timing
        self._stopping = stopping
        # Set when a stopping node has waited long enough.
        self.abandon = threading.Event()
        self._slots = threading.BoundedSemaphore(PIECES_AT_ONCE)

    def run(self, session: requests.Session, link: Link, message: dict) -> None:
        """Run ``message`` and send its answer; ``session`` is the calling thread's, for the node's own routes."""
        method, path = message.get("method"), message.get("path")
        if method not in METHODS or not isinstance(path, str) or not path.startswith("/v1/"):
            refused = {"ok": False, "error": {"kind": protocol.KIND_REQUEST, "message": "This node doesn't run that"}}
            self._send(link, message["id"], 0, json.dumps(refused).encode(), True, 400, "application/json")
            return
        body = message.get("body")
        headers = {
            "Authorization": f"Bearer {self._key}",
            protocol.PROTOCOL_HEADER: str(message.get("protocol", "")),
            "Accept-Encoding": "identity",
        }
        if body is not None:
            headers["Content-Type"] = "application/json"
        data = body if isinstance(body, str) or body is None else json.dumps(body)
        try:
            response = session.request(
                method,
                self._local_url + path,
                data=data.encode() if data is not None else None,
                headers=headers,
                timeout=(CONNECT_TIMEOUT_S, LOCAL_READ_TIMEOUT_S),
                allow_redirects=False,
                stream=True,
            )
        except requests.RequestException as exc:
            logger.warning("Couldn't run the app's {} {}: {}", method, path, type(exc).__name__)
            self._send(link, message["id"], 0, b"", True, 502, "text/plain")
            return
        with response:
            try:
                self._stream(link, message["id"], response)
            except (requests.RequestException, HTTPError, OSError) as exc:
                # No last piece: the app gives the answer up as cut short.
                logger.warning("Couldn't read this node's answer to {} {}: {}", method, path, type(exc).__name__)

    def _stream(self, link: Link, message_id: str, response: requests.Response) -> None:
        content_type = response.headers.get("Content-Type", "application/octet-stream")
        piece, number = _read_piece(response.raw), 0
        while True:
            # Read one ahead, to know whether this piece is the last.
            following = _read_piece(response.raw)
            last = not following
            if not self._send(link, message_id, number, piece, last, response.status_code, content_type) or last:
                return
            piece, number = following, number + 1

    def _send(
        self, link: Link, message_id: str, number: int, data: bytes, last: bool, status: int, content_type: str
    ) -> bool:
        """Send one piece until the app has it. False once the rest of the answer isn't wanted or can't get there."""
        headers = {
            "Authorization": f"Bearer {link.key}",
            wire.NODE_HEADER: link.node_id,
            wire.PROCESS_HEADER: self._process,
            wire.PIECE_HEADER: str(number),
            "Content-Type": content_type if number == 0 else "application/octet-stream",
        }
        if number == 0:
            headers[wire.STATUS_HEADER] = str(status)
        if last:
            headers[wire.LAST_HEADER] = "1"
        route = f"{wire.ROUTE_ANSWER}/{urllib.parse.quote(message_id, safe='')}"
        give_up_at = None
        while not self.abandon.is_set():
            try:
                with self._slots:
                    self._app.post(route, data=data, headers=headers, timeout=(CONNECT_TIMEOUT_S, PIECE_READ_TIMEOUT_S))
                return True
            except AppProblem as problem:
                if problem.kind not in ("", wire.KIND_BUSY, wire.KIND_RATE_LIMITED):
                    return False  # gone, or a refusal that another try gets again
            now = time.monotonic()
            give_up_at = give_up_at or now + self._timing.piece_retry_s
            if now >= give_up_at or self._stopping.wait(self._timing.piece_retry_delay_s):
                break
        return False
