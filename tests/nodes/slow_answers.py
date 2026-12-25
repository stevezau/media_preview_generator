"""Listeners that answer slowly: a body a byte at a time (JSON allows leading spaces), or the headers."""

from __future__ import annotations

import socket
import ssl
import threading
from collections.abc import Callable, Iterator
from contextlib import contextmanager


@contextmanager
def _listening(handle: Callable[[socket.socket, threading.Event], None], *, scheme: str = "http") -> Iterator[str]:
    """Run ``handle(conn, stop)`` on a thread per connection to a loopback listener; yield its URL.

    ``stop`` is set when the block ends, so a handler mid-wait ends then. Leaving the block closes the listener and joins
    every thread, so no socket outlives the test that opened it.
    """
    server = socket.create_server(("127.0.0.1", 0))
    stop = threading.Event()
    handlers: list[threading.Thread] = []

    def serve() -> None:
        while True:
            try:
                conn, _ = server.accept()
            except OSError:
                return
            thread = threading.Thread(target=handle, args=(conn, stop), daemon=True)
            handlers.append(thread)
            thread.start()

    acceptor = threading.Thread(target=serve, daemon=True)
    acceptor.start()
    try:
        yield f"{scheme}://127.0.0.1:{server.getsockname()[1]}"
    finally:
        stop.set()
        try:
            server.shutdown(socket.SHUT_RDWR)  # wakes the accept() waiting in serve()
        except OSError:
            pass
        server.close()
        acceptor.join(timeout=5)
        for thread in list(handlers):
            thread.join(timeout=5)


@contextmanager
def dripping_server(body: bytes, *, drip_s: float, gap_s: float, sent_at_once: int = 0) -> Iterator[str]:
    """Answer every request with a 200 whose body is a space every ``gap_s`` for ``drip_s``, then ``body``.

    Args:
        body: What the answer ends with.
        drip_s: How long the spaces go on.
        gap_s: The time between two spaces: far under any read timeout, so no single read times out.
        sent_at_once: How many answers go out whole at once before the dripping starts.

    Yields:
        The listener's URL.
    """
    answered = [0]

    def handle(conn: socket.socket, stop: threading.Event) -> None:
        with conn:
            received = b""
            try:
                while b"\r\n\r\n" not in received:
                    chunk = conn.recv(65536)
                    if not chunk:
                        return
                    received += chunk
                spaces = 0 if answered[0] < sent_at_once else round(drip_s / gap_s)
                answered[0] += 1
                conn.sendall(
                    b"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\n"
                    + f"Content-Length: {spaces + len(body)}\r\nConnection: close\r\n\r\n".encode()
                )
                for _ in range(spaces):
                    conn.sendall(b" ")
                    if stop.wait(gap_s):
                        return
                conn.sendall(body)
            except OSError:
                return  # the app hung up

    with _listening(handle) as url:
        yield url


@contextmanager
def answering_late(*, wait_s: float, pieces: list[bytes], gap_s: float = 0.0) -> Iterator[str]:
    """A listener that answers one GET only after ``wait_s`` (a busy node), then sends ``pieces`` ``gap_s`` apart.

    Yields:
        The listener's URL.
    """

    def handle(conn: socket.socket, stop: threading.Event) -> None:
        with conn:
            received = b""
            while b"\r\n\r\n" not in received:
                chunk = conn.recv(65536)
                if not chunk:
                    return
                received += chunk
            if stop.wait(wait_s):
                return
            length = sum(len(piece) for piece in pieces)
            head = f"HTTP/1.1 200 OK\r\nContent-Type: application/json\r\nContent-Length: {length}\r\n\r\n"
            try:
                conn.sendall(head.encode())
                for piece in pieces:
                    conn.sendall(piece)
                    if stop.wait(gap_s):
                        return
            except OSError:
                pass  # the app gave up

    with _listening(handle) as url:
        yield url


@contextmanager
def headers_dripping_server(
    body: bytes, *, drip_s: float, gap_s: float, tls: ssl.SSLContext | None = None, dripped: int | None = None
) -> Iterator[str]:
    """Answer every request with a 200 whose status line and headers come a byte every ``gap_s`` for ``drip_s``.

    Args:
        body: The body sent once the headers are done.
        drip_s: How long the status line and headers take to arrive.
        gap_s: The time between two bytes: far under any read timeout, so no single read times out.
        tls: Serve https with this context.
        dripped: How many answers drip before the rest go out whole at once (None: all of them).

    Yields:
        The listener's URL.

    Raises:
        ValueError: ``drip_s / gap_s`` asks for fewer bytes than the status line and headers have.
    """
    start, end = b"HTTP/1.1 200 OK\r\nX-Pad: ", b"\r\nContent-Type: application/json\r\n"
    padding = round(drip_s / gap_s) - len(start) - len(end)
    if padding < 1:
        raise ValueError(f"drip_s / gap_s must be at least {len(start) + len(end) + 1}: a shorter drip can't be sent")
    head = start + b"a" * padding + end
    answered = [0]

    def handle(conn: socket.socket, stop: threading.Event) -> None:
        try:
            if tls is not None:
                conn = tls.wrap_socket(conn, server_side=True)
            with conn:
                received = b""
                while b"\r\n\r\n" not in received:
                    chunk = conn.recv(65536)
                    if not chunk:
                        return
                    received += chunk
                drips = dripped is None or answered[0] < dripped
                answered[0] += 1
                if drips:
                    for byte in head:
                        conn.sendall(bytes([byte]))
                        if stop.wait(gap_s):
                            return
                else:
                    conn.sendall(head)
                conn.sendall(f"Content-Length: {len(body)}\r\nConnection: close\r\n\r\n".encode() + body)
        except OSError:
            return  # the app hung up

    with _listening(handle, scheme="https" if tls is not None else "http") as url:
        yield url
