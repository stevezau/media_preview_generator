"""Serve a node with waitress: ``python -m media_preview_generator.nodes.server.wsgi`` (``MODE=node`` in wrapper.sh,
and the Plex database image).

One process: the task table lives in its memory, so a second process would answer polls for tasks it never started,
and the Plex database role's "one writer at a time" is a lock inside it. waitress reads each request whole in its own
event loop before a thread takes it, so connections that send a request slowly, or never finish one, hold no thread:
``/v1/health`` and the app's polls keep answering. Nothing here needs the key, so anyone who can reach the port could
otherwise freeze the node with a few half-sent requests. Nor can they hold every connection the node takes: one
address gets :data:`CONNECTIONS_PER_ADDRESS` at once and an IPv6 /64 :data:`CONNECTIONS_PER_NETWORK` (past that, one of
their idle keep-alives makes room), and each request must arrive whole within :data:`REQUEST_READ_S`. Nor fill its
memory: requests being read hold :data:`REQUEST_BYTES_BUDGET` at most beyond their first :data:`REQUEST_BYTES_FREE`, and
one caller's :data:`REQUEST_BYTES_PER_CALLER` of it.
"""

from __future__ import annotations

import argparse
import logging
import os
import select
import signal
import socket
import sys
import threading
import time
from collections.abc import Mapping
from types import FrameType
from typing import Any

from loguru import logger

from ...memory_trim import start_memory_trim
from ...utils import get_config_dir
from ...worker_groups import MAX_CPU_WORKERS, MAX_GPU_WORKERS
from ..link.wire import clean_app_url
from ..protocol import DEFAULT_PORT
from .app import (
    CONTAINER_SETTINGS,
    EXTENSION,
    FILE_ENV_PREFIX,
    MAX_REQUEST_BODY_BYTES,
    SERVER_THREADS,
    create_node_app,
    env_from_files,
)
from .identity import caller_key, caller_network, links_to_app

# This module's clock, so a test can move it without moving every thread's.
_monotonic = time.monotonic

# Every interface: the app on another machine is the whole point.
DEFAULT_HOST = "0.0.0.0"  # nosec B104
# A node that calls the app is only asked by itself: its link and its health check.
LINKED_HOST = "127.0.0.1"
DEFAULT_THREADS = 16
# A connection with no whole request for this long is closed: one sending a request slowly can't keep its slot.
CHANNEL_TIMEOUT_S = 60
# Far above what the apps that use a node keep open (a few per running task), and what bounds a flood of idle
# connections; poll() instead of select() so it isn't capped at 1024 file descriptors.
CONNECTION_LIMIT = 1000
# Windows has no poll(), and its select() takes at most 512 sockets: room is left for the listener and waitress's own.
# macOS uses select() too: its poll() flags ordinary sockets with POLLPRI, and waitress warns "unhandled incoming
# priority event" for each one (seen on every request in macos-node.yml).
SELECT_CONNECTION_LIMIT = 500
USE_POLL = hasattr(select, "poll") and sys.platform != "darwin"
# Connections one address may hold at once. Each of the app's workers running a file here keeps one open (a keep-alive
# per worker thread), and one app can give a node up to MAX_CPU_WORKERS + MAX_GPU_WORKERS of them, plus its checks,
# clean-ups and pages (a few dozen at most). An address at the limit only loses an idle keep-alive, which it opens
# again, so this needn't be more; it leaves room for six such machines (three on Windows) before the node is full
# (waitress has no per-address limit of its own).
CONNECTIONS_PER_ADDRESS = MAX_CPU_WORKERS + MAX_GPU_WORKERS + 32
# Connections one IPv6 /64 may hold at once (``identity.caller_network``): a machine there can take a new address for
# every connection, and every other machine of its network shares the /64. Half of Windows' smaller limit.
CONNECTIONS_PER_NETWORK = SELECT_CONNECTION_LIMIT // 2
# A request (headers and body) must arrive whole within this long of its first byte. CHANNEL_TIMEOUT_S only closes a
# connection that went quiet, so one header line every few seconds would otherwise hold a connection forever.
REQUEST_READ_S = 30
# A node refusing connections says so at most this often.
REFUSED_WARNING_S = 60.0
# waitress reads a request's whole body before the app (and its key check) sees it, so anyone who can reach the port
# makes the node hold up to app.MAX_REQUEST_BODY_BYTES per connection.
# Bodies up to this size stay in memory; waitress writes a larger one to a temp file while it arrives (its default is
# 512 KB: 4 MB bodies from a thousand connections held 4 GB of the node's temp disk for REQUEST_READ_S). Twice the
# body limit, as a chunked body is cut off up to one read past it: no body is ever written out.
INBUF_OVERFLOW_BYTES = 2 * MAX_REQUEST_BODY_BYTES
# How much of an answer may wait for a slow app before the thread sending it waits too (waitress's own default, named
# here for OUTBUF_OVERFLOW_BYTES).
OUTBUF_HIGH_WATERMARK_BYTES = 16 * 1024 * 1024
# waitress moves what waits past this to a temp file (its default is 1 MB), and a Plex database node may run with
# --read-only, without one: Library Health's answer (~1 KB a file) went past it whenever the app read slower than the
# node sent, and the answer stopped partway. Twice the high watermark, so the waiting part plus one more piece of an
# answer (a few MB at most; an artifact is sent from its file) stays in memory.
OUTBUF_OVERFLOW_BYTES = 2 * OUTBUF_HIGH_WATERMARK_BYTES
# waitress reads each request whole in memory before the app checks its key, so a thousand connections sending bodies
# near MAX_REQUEST_BODY_BYTES would hold half a gigabyte of a small node's memory. The bytes of requests being read (or
# waiting for a thread) beyond the first REQUEST_BYTES_FREE of each count against REQUEST_BYTES_BUDGET; a connection
# whose request would take more than is left is closed. The app's requests are tens of KB, so they only meet the budget
# while something else holds it.
REQUEST_BYTES_FREE = 64 * 1024
REQUEST_BYTES_BUDGET = 64 * 1024 * 1024
# One caller's share of it, so one machine sending large bodies on many connections can't leave every other caller's
# large request closed. A caller is an address, or an IPv6 /64 as a whole: a machine there can take an address per
# connection.
REQUEST_BYTES_PER_CALLER = REQUEST_BYTES_BUDGET // 4
# How long a stopping node waits for its cancelled tasks (and their FFmpeg) to stop, inside Docker's 10 s stop timeout;
# in the image s6 kills the node sooner, 3 s after the SIGTERM (see tasks.STOP_TELL_WAIT_S).
SHUTDOWN_WAIT_S = 5.0
STOP_POLL_S = 0.2
# How long a stopping node gives the answers it is sending to the app before it says goodbye.
LINK_STOP_WAIT_S = 2.0
# Windows only (None elsewhere). Without it another program there can bind the port this node listens on, with the
# SO_REUSEADDR that waitress itself sets, and answer the app in the node's place.
_SO_EXCLUSIVEADDRUSE = getattr(socket, "SO_EXCLUSIVEADDRUSE", None)


def _setup_logging() -> None:
    level = os.environ.get("LOG_LEVEL", "INFO").strip().upper() or "INFO"
    from ...logging_config import setup_logging

    setup_logging(log_level=level)


def _quiet(channel: Any) -> bool:
    """Whether a connection sits open with nothing on it: no request being read, run or answered, and none arriving.

    Args:
        channel: A waitress ``HTTPChannel``.

    Returns:
        True when closing it loses nothing (a client's keep-alive between requests, or one its peer closed).
    """
    if channel.requests or channel.request is not None or channel.total_outbufs_len:
        return False
    if channel.will_close or channel.close_when_flushed:
        return False
    try:
        # A request already on its way, not yet read: closing now would drop it.
        waiting = channel.socket.recv(1, socket.MSG_PEEK)
    except BlockingIOError:
        return True
    except OSError:
        return True  # a broken connection: nothing to lose either
    return not waiting


def _limited_channels(listen_map: dict) -> Any:
    """A waitress ``channel_class`` that holds an address to :data:`CONNECTIONS_PER_ADDRESS` connections (an IPv6 /64
    to :data:`CONNECTIONS_PER_NETWORK`), closes one whose request hasn't arrived whole within :data:`REQUEST_READ_S`,
    and one whose request would take more of :data:`REQUEST_BYTES_BUDGET` than is left, or its caller past
    :data:`REQUEST_BYTES_PER_CALLER`.

    At a limit, one of the address's (or the /64's) idle keep-alives is closed to make room, and only one whose every
    connection is busy (reading, running or answering a request) is refused: a client keeping more keep-alives than
    the limit then only loses idle ones, which it opens again. The one closed is the one most recently busy: the
    app's workers poll on a timer, so its owner is the furthest from sending on it again.

    Args:
        listen_map: The server's socket map: every open connection is in it.

    Returns:
        What the server calls for each accepted connection.
    """
    from waitress.channel import HTTPChannel

    # Request bytes counted against the budget now (waitress's loop thread changes it; its service threads don't).
    budget_used = [0]
    # The same bytes by caller (an address, or an IPv6 /64): only callers holding some are in it.
    caller_used: dict[str, int] = {}
    warned_at: dict[str, float] = {}

    def warn(what: str, message: str, *args: Any) -> None:
        now = _monotonic()
        if now - warned_at.get(what, -REFUSED_WARNING_S - 1) > REFUSED_WARNING_S:
            warned_at[what] = now
            logger.warning(message, *args)

    class NodeChannel(HTTPChannel):
        reading_since: float | None = None
        will_close: bool  # waitress sets it; its package has no types
        caller = ""
        network: str | None = None
        held_bytes = 0

        def _charge(self) -> int:
            return max(0, self.held_bytes - REQUEST_BYTES_FREE)

        def _sender(self) -> str:
            return self.network or self.caller

        def _release(self) -> None:
            charge = self._charge()
            if charge:
                budget_used[0] -= charge
                left = caller_used.pop(self._sender(), 0) - charge
                if left > 0:
                    caller_used[self._sender()] = left
            self.held_bytes = 0

        def received(self, data: bytes) -> bool:
            if not data or self.will_close or self.close_when_flushed:
                return super().received(data)  # nothing it keeps
            if self.request is None and not self.requests:
                self._release()  # the last request was answered: its bytes are gone
            before = self._charge()
            self.held_bytes += len(data)
            added = self._charge() - before
            full = budget_used[0] + added > REQUEST_BYTES_BUDGET
            if full or caller_used.get(self._sender(), 0) + added > REQUEST_BYTES_PER_CALLER:
                self.held_bytes -= len(data)
                self._release()
                self.will_close = True
                if full:
                    warn(
                        "budget",
                        "Closed a connection from {}: requests being read already hold {} MB of the node's memory",
                        self.caller,
                        REQUEST_BYTES_BUDGET >> 20,
                    )
                else:
                    warn(
                        "caller budget",
                        "Closed a connection from {}: requests being read from there already hold {} MB of the node's "
                        "memory, the most one caller may",
                        f"addresses in {self.network}" if self.network else self.caller,
                        REQUEST_BYTES_PER_CALLER >> 20,
                    )
                return False
            if added:
                budget_used[0] += added
                caller_used[self._sender()] = caller_used.get(self._sender(), 0) + added
            if self.request is None:
                self.reading_since = _monotonic()
            done = super().received(data)
            if self.request is None:
                self.reading_since = None
            return done

        def readable(self) -> bool:
            # waitress asks every connection this on each pass of its loop (at least once a second).
            if self.held_bytes and self.request is None and not self.requests:
                self._release()
            if self.reading_since is not None and _monotonic() - self.reading_since > REQUEST_READ_S:
                self.will_close = True
            return super().readable()

        def del_channel(self, map: dict | None = None) -> None:
            self._release()
            super().del_channel(map)

    def room(held: list[NodeChannel], limit: int) -> bool:
        """Whether one more connection fits under ``limit``, closing the most recently busy idle one of ``held``
        (removed from it) when they are at it."""
        if len(held) >= limit:
            quiet = next((d for d in sorted(held, key=lambda d: -d.last_activity) if _quiet(d)), None)
            if quiet is not None:
                # waitress's loop calls this, so the channel is closed here and now (it leaves the map at once).
                quiet.handle_close()
                held.remove(quiet)
        return len(held) < limit

    def accept(server: Any, sock: Any, addr: Any, adj: Any, map: dict | None = None) -> NodeChannel | None:
        address = addr[0] if isinstance(addr, tuple) else str(addr)
        peer, network = caller_key(address), caller_network(address)
        open_now = [d for d in list(listen_map.values()) if isinstance(d, NodeChannel)]
        refused: tuple[str, int] | None = None
        if not room([d for d in open_now if d.caller == peer], CONNECTIONS_PER_ADDRESS):
            refused = peer, CONNECTIONS_PER_ADDRESS
        elif network is not None:
            # ``connected``: one closed just above to make room is still in ``open_now``.
            same_network = [d for d in open_now if d.network == network and d.connected]
            if not room(same_network, CONNECTIONS_PER_NETWORK):
                refused = f"addresses in {network}", CONNECTIONS_PER_NETWORK
        if refused is None:
            channel = NodeChannel(server, sock, addr, adj, map=map)
            channel.caller, channel.network = peer, network
            return channel
        sock.close()
        warn("connections", "Refused connections from {}: {} are open from there to this node already", *refused)
        return None

    return accept


class QueueDepthWarnings(logging.Filter):
    """Lets waitress's "Task queue depth" warning through at most once every :data:`REFUSED_WARNING_S`; the next one let
    through says how many were held back since the last.

    waitress warns once per request that arrives with every thread taken, and an app's workers send a few dozen at once:
    thousands of lines for a queue that empties in moments.
    """

    def __init__(self) -> None:
        super().__init__()
        self._lock = threading.Lock()
        self._warned_at = -REFUSED_WARNING_S - 1
        self._held_back = 0
        self._deepest = 0

    def filter(self, record: logging.LogRecord) -> bool:
        depth = record.args[0] if isinstance(record.args, tuple) and record.args else 0
        with self._lock:
            self._deepest = max(self._deepest, depth if isinstance(depth, int) else 0)
            now = _monotonic()
            if now - self._warned_at <= REFUSED_WARNING_S:
                self._held_back += 1
                return False
            if self._held_back:
                record.msg = "Task queue depth is %d (%d more such warnings since the last one, deepest %d)"
                record.args = (depth, self._held_back, self._deepest)
            self._warned_at, self._held_back, self._deepest = now, 0, 0
            return True


def _exclusive_sockets(host: str, port: int, exclusive: int) -> list[socket.socket]:
    """Sockets no other program can bind beside, one per address ``host`` names (as waitress would bind them itself).

    The option can't be added to a server waitress has made: it binds in its constructor.

    Raises:
        OSError: An address can't be bound (most often: the port is taken).
    """
    sockets: list[socket.socket] = []
    try:
        for family, socktype, proto, _, address in socket.getaddrinfo(
            host.strip("[]"), port, type=socket.SOCK_STREAM, proto=socket.IPPROTO_TCP, flags=socket.AI_PASSIVE
        ):
            listener = socket.socket(family, socktype, proto)
            sockets.append(listener)
            if family == socket.AF_INET6:
                listener.setsockopt(socket.IPPROTO_IPV6, socket.IPV6_V6ONLY, 1)
            listener.setsockopt(socket.SOL_SOCKET, exclusive, 1)
            listener.bind(address)
    except OSError:
        for listener in sockets:
            listener.close()
        raise
    return sockets


def create_node_server(app: Any, *, host: str, port: int, threads: int, ident: str = "mpg-node") -> Any:
    """The waitress server for a node app, with the limits that keep slow or oversized requests from tying it up.

    Both entry points use it: this module and the Windows Plex database node.

    Args:
        app: The node's WSGI app.
        host: The interface to listen on.
        port: The port to listen on.
        threads: How many requests are served at once.
        ident: The ``Server`` header.

    Returns:
        The server, listening; ``run()`` serves until it is closed.

    Raises:
        OSError: When it can't listen there (most often: the port is taken).
    """
    from waitress import create_server

    queue_logger = logging.getLogger("waitress.queue")
    if not any(isinstance(f, QueueDepthWarnings) for f in queue_logger.filters):
        queue_logger.addFilter(QueueDepthWarnings())
    config = getattr(app, "config", None)
    if isinstance(config, dict):
        # The Plex database role leaves some of them free for the requests that never wait on Plex (plex_db.py).
        config[SERVER_THREADS] = threads
    listen_map: dict = {}
    listen: dict[str, Any] = {"host": host, "port": port}
    if _SO_EXCLUSIVEADDRUSE is not None:
        listen = {"sockets": _exclusive_sockets(host, port, _SO_EXCLUSIVEADDRUSE)}
    server = create_server(
        app,
        map=listen_map,
        **listen,
        threads=threads,
        channel_timeout=CHANNEL_TIMEOUT_S,
        connection_limit=CONNECTION_LIMIT if USE_POLL else SELECT_CONNECTION_LIMIT,
        asyncore_use_poll=USE_POLL,
        max_request_body_size=MAX_REQUEST_BODY_BYTES,
        inbuf_overflow=INBUF_OVERFLOW_BYTES,
        outbuf_high_watermark=OUTBUF_HIGH_WATERMARK_BYTES,
        outbuf_overflow=OUTBUF_OVERFLOW_BYTES,
        ident=ident,
    )
    accept = _limited_channels(listen_map)
    # One listener per address it listens on (a host name can resolve to both IPv4 and IPv6), all in the one map.
    for dispatcher in list(listen_map.values()):
        if hasattr(dispatcher, "channel_class"):
            dispatcher.channel_class = accept
    return server


def listen_address(environ: Mapping[str, str]) -> tuple[str, str]:
    """Where the node listens, by its settings (``healthcheck`` asks there).

    Args:
        environ: The environment, its ``FILE__`` values already read.

    Returns:
        The host, and the port as it was written (:func:`_port` checks it). ``AGENT_PORT`` is the Plex marker agent's
        name for the port, still read when ``NODE_PORT`` isn't set.
    """
    host = LINKED_HOST if links_to_app(environ) else environ.get("NODE_HOST", "").strip() or DEFAULT_HOST
    port = environ.get("NODE_PORT", "").strip() or environ.get("AGENT_PORT", "").strip() or str(DEFAULT_PORT)
    return host, port


def _parse(argv: list[str] | None) -> argparse.Namespace:
    parser = argparse.ArgumentParser(description="Media Preview Generator node")
    host, port = listen_address(os.environ)
    parser.add_argument("--host", default=host)
    # Checked in _serve, once logging is up: a bad NODE_PORT is one logged line, not argparse's usage or a traceback.
    parser.add_argument("--port", default=port)
    parser.add_argument("--threads", type=int, default=DEFAULT_THREADS, help="requests served at once")
    return parser.parse_args(argv)


def _port(value: str) -> int | None:
    """``value`` as a port to listen on, or None when it isn't one.

    Args:
        value: NODE_PORT or ``--port``; spaces and a Windows line ending (an env file saved with CRLF) around it are
            ignored.

    Returns:
        The port (1-65535), or None.
    """
    text = value.strip()
    if not (text.isascii() and text.isdigit()):
        return None
    port = int(text)
    return port if 1 <= port <= 65535 else None


def host_port(host: str, port: int | str) -> str:
    """``host:port`` as a URL writes it: an IPv6 address in brackets (``[::]:9494``, not ``:::9494``)."""
    return f"[{host}]:{port}" if ":" in host else f"{host}:{port}"


def _link_runner(state: Any, port: int) -> Any:
    """What calls the app; only a node with APP_URL loads what that takes."""
    from .link import LinkRunner

    url, _ = clean_app_url(os.environ["APP_URL"])  # create_node_app refused one that isn't an address
    runner = LinkRunner(
        str(url),
        os.environ.get("NODE_CODE", "").strip(),
        get_config_dir(),
        state.identity,
        f"http://{host_port(LINKED_HOST, port)}",
        state.roles,
    )
    state.link = runner
    return runner


def main(argv: list[str] | None = None) -> int:
    """Start the node and serve until SIGTERM or SIGINT.

    Args:
        argv: Command-line arguments (default ``sys.argv[1:]``).

    Returns:
        The exit code: 1 when the node refused to start (the reason is logged once) or couldn't listen.
    """
    # wrapper.sh sets it in the image; a node started some other way is one too: its log hints name the app's screens
    # for it, and its FFmpeg dies with it (utils.is_node_mode).
    os.environ.setdefault("MODE", "node")
    try:
        return _serve(argv)
    finally:
        logger.complete()  # the console sinks are queued: their last lines must reach docker logs before the exit


def _logging_settings() -> tuple[str | None, str | None]:
    return os.environ.get("LOG_LEVEL"), os.environ.get("LOG_FORMAT")


def _serve(argv: list[str] | None) -> int:
    # Logging first: setup_logging's first call removes every handler, and create_node_app adds the node's own.
    _setup_logging()
    # The FILE__ values before any setting is read here (the log level, port and host), so each works like the rest.
    logging_was = _logging_settings()
    try:
        env_from_files()
    except SystemExit as exc:
        logger.error("The node didn't start: {}", exc)
        return 1
    if _logging_settings() != logging_was:
        _setup_logging()
    for name in CONTAINER_SETTINGS:
        if os.environ.get(FILE_ENV_PREFIX + name):
            logger.warning(
                "{}{} is ignored: the container reads {} before the node starts. Set {} itself.",
                FILE_ENV_PREFIX,
                name,
                name,
                name,
            )
    args = _parse(argv)
    port = _port(args.port)
    if port is None:
        logger.error("The node didn't start: NODE_PORT is {!r}, which isn't a port number from 1 to 65535", args.port)
        return 1
    args.port = port
    linked = links_to_app(os.environ)
    if linked:
        args.host = LINKED_HOST  # --host too: nothing off this machine has to reach it
    try:
        app = create_node_app()
    except SystemExit as exc:
        logger.error("The node didn't start: {}", exc)
        return 1
    state = app.extensions[EXTENSION]
    start_memory_trim()

    try:
        server = create_node_server(app, host=args.host, port=args.port, threads=args.threads)
    except OSError as exc:
        logger.error("The node couldn't listen on {}: {}", host_port(args.host, args.port), exc)
        state.close()
        return 1
    # waitress's loop runs in a thread of its own and the main thread waits for SIGTERM/SIGINT, so the stop below can
    # cancel the tasks before closing the server. The handler only appends to a list: it takes no lock, so it is safe
    # whatever the main thread is doing when the signal lands.
    stopping: list[str] = []

    def on_signal(signum: int, _frame: FrameType | None) -> None:
        stopping.append(signal.Signals(signum).name)

    def serve() -> None:
        try:
            server.run()
        except Exception:  # the node must still stop its tasks below
            logger.opt(exception=True).error("The node's server stopped with an error")

    # Made before anything is served, so the health answer never goes without it.
    runner = _link_runner(state, args.port) if linked else None
    signal.signal(signal.SIGTERM, on_signal)
    signal.signal(signal.SIGINT, on_signal)
    logger.info("Listening on http://{} ({} threads)", host_port(args.host, args.port), args.threads)
    serving = threading.Thread(target=serve, name="node-server", daemon=True)
    serving.start()
    if runner is not None:
        runner.start()  # once the node's own routes answer
    while not stopping and serving.is_alive():
        serving.join(STOP_POLL_S)
    signal.signal(signal.SIGTERM, signal.SIG_DFL)
    signal.signal(signal.SIGINT, signal.SIG_DFL)
    logger.info("Stopping ({}): cancelling running tasks", stopping[0] if stopping else "the server ended")
    # Tasks first: their FFmpeg must stop even if Docker kills the process soon after.
    state.close(wait_s=SHUTDOWN_WAIT_S)
    # Still serving, so the app hears the tasks were stopped by a restart rather than finding them gone afterwards.
    state.tasks.wait_until_told()
    if runner is not None:
        runner.stop(LINK_STOP_WAIT_S)  # after the line above: it carries the app's questions about the tasks
    server.close()
    logger.info("Node stopped")
    return 0


if __name__ == "__main__":
    sys.exit(main())
