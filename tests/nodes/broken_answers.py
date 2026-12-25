"""Listeners whose answer breaks off: the connection is dropped, reset or left silent, before the answer or partway."""

from __future__ import annotations

import socket
import struct
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager

from tests.nodes.slow_answers import _listening

# A 200's headers promising a 10 MB tar, and its first 64 KB: what arrived before the answer broke off.
_PART = b"HTTP/1.1 200 OK\r\nContent-Type: application/octet-stream\r\nContent-Length: 10000000\r\n\r\n" + b"\0" * 65536


@contextmanager
def broken_answer_server(*, sends: str, then: str) -> Iterator[tuple[str, list[float]]]:
    """Read each request, send ``sends`` of an answer, then break off.

    Args:
        sends: ``"nothing"``, or ``"part"`` (the headers and the start of a tar).
        then: ``"close"`` the connection, ``"reset"`` it, or ``"stall"``: hold it open until the block ends.

    Yields:
        The listener's URL, and the time each request came.
    """
    requests_at: list[float] = []

    def handle(conn: socket.socket, stop: threading.Event) -> None:
        with conn:
            received = b""
            while b"\r\n\r\n" not in received:
                chunk = conn.recv(65536)
                if not chunk:
                    return
                received += chunk
            requests_at.append(time.monotonic())
            if sends == "part":
                conn.sendall(_PART)
            if then == "reset":
                conn.setsockopt(socket.SOL_SOCKET, socket.SO_LINGER, struct.pack("ii", 1, 0))
            elif then == "stall":
                stop.wait()

    with _listening(handle) as url:
        yield url, requests_at
