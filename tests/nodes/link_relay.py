"""A TCP relay between a node and the app that can cut, refuse or silently lose their connections."""

from __future__ import annotations

import socket
import threading

_CHUNK = 64 * 1024
_JOIN_S = 5.0


def _end(sock: socket.socket) -> None:
    """Close both directions, waking a thread blocked on the socket."""
    try:
        sock.shutdown(socket.SHUT_RDWR)
    except OSError:
        pass  # already gone


class _Pair:
    def __init__(self, near: socket.socket, far: socket.socket, dead: bool) -> None:
        self.near = near
        self.far = far
        # Bytes are read and lost, and neither side hears of the other's end. A dead pair stays dead.
        self.dead = dead

    def end(self) -> None:
        _end(self.near)
        _end(self.far)


class Relay:
    """Listens on 127.0.0.1 and passes bytes to and from ``port``; :attr:`url` is what the node is given."""

    def __init__(self, port: int) -> None:
        self._port = port
        self._lock = threading.Lock()
        self._pairs: list[_Pair] = []
        self._threads: list[threading.Thread] = []
        self._swallowing = False
        self._closed = False
        # New connections are closed as soon as they are made.
        self.refusing = False
        # Bytes lost on the way to the node and to the app.
        self.lost_to_node = 0
        self.lost_to_app = 0
        # Set once :meth:`cut_after` has cut.
        self.cut_partway = threading.Event()
        self._cut_after: int | None = None
        self._listener = socket.create_server(("127.0.0.1", 0))
        self.url = f"http://127.0.0.1:{self._listener.getsockname()[1]}"
        self._start(self._accept)

    def cut(self) -> None:
        """Break every open connection; both sides hear of it."""
        with self._lock:
            pairs, self._pairs = self._pairs, []
        for pair in pairs:
            pair.end()

    def cut_after(self, sent_by_node: int) -> None:
        """:meth:`cut` once the node has sent this many more bytes, losing the chunk that reaches the count."""
        with self._lock:
            self._cut_after = sent_by_node

    def swallow(self) -> None:
        """A dead network: nothing gets through, on open connections or new ones, and nothing is closed."""
        with self._lock:
            self._swallowing = True
            for pair in self._pairs:
                pair.dead = True

    def restore(self) -> None:
        """New connections work again; the ones that were swallowed stay dead, as after a change of network."""
        with self._lock:
            self._swallowing = False

    def close(self) -> None:
        with self._lock:
            self._closed = True
        _end(self._listener)
        self._listener.close()
        self.cut()
        for thread in list(self._threads):
            thread.join(_JOIN_S)
            assert not thread.is_alive(), f"{thread.name} didn't stop"

    def _start(self, target, *args) -> None:
        thread = threading.Thread(target=target, args=args, name=f"relay-{target.__name__}", daemon=True)
        with self._lock:
            self._threads.append(thread)
        thread.start()

    def _accept(self) -> None:
        while True:
            try:
                near, _address = self._listener.accept()
            except OSError:
                return
            if self.refusing:
                near.close()
                continue
            try:
                far = socket.create_connection(("127.0.0.1", self._port), timeout=_JOIN_S)
            except OSError:
                near.close()
                continue
            far.settimeout(None)
            with self._lock:
                if self._closed:
                    near.close()
                    far.close()
                    return
                pair = _Pair(near, far, self._swallowing)
                self._pairs.append(pair)
            self._start(self._pump, pair, near, far, True)
            self._start(self._pump, pair, far, near, False)

    def _pump(self, pair: _Pair, source: socket.socket, sink: socket.socket, from_node: bool) -> None:
        while True:
            try:
                data = source.recv(_CHUNK)
            except OSError:
                data = b""
            if not data:
                break
            with self._lock:
                if pair.dead:
                    if from_node:
                        self.lost_to_app += len(data)
                    else:
                        self.lost_to_node += len(data)
                    continue
                trip = False
                if from_node and self._cut_after is not None:
                    self._cut_after -= len(data)
                    trip = self._cut_after <= 0
                    if trip:
                        self._cut_after = None
            if trip:
                self.cut()
                self.cut_partway.set()
                break
            try:
                sink.sendall(data)
            except OSError:
                break
        if not pair.dead:
            pair.end()
