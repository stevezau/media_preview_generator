"""The app's HTTP client for one node.

Every call raises one of the ``Node*Error`` classes below on anything but a clean answer, so callers branch on the
class, never on status codes or message text. The key is sent only in the Authorization header and never logged.
"""

from __future__ import annotations

import socket
import ssl
import threading
import time
from collections.abc import Callable, Iterator
from dataclasses import dataclass
from functools import partial
from json import loads as parse_json
from typing import Any
from urllib.parse import urlsplit

import requests
from loguru import logger
from requests.adapters import HTTPAdapter
from urllib3.connection import HTTPConnection, HTTPSConnection
from urllib3.connectionpool import HTTPConnectionPool, HTTPSConnectionPool
from urllib3.exceptions import HTTPError, NameResolutionError, NewConnectionError, ProtocolError, ReadTimeoutError
from urllib3.poolmanager import PoolManager

from .. import __version__
from . import protocol

# Connect fast (a LAN node either answers or it doesn't); read long enough for a busy node to answer a poll.
CONNECT_TIMEOUT_S = 3.0
READ_TIMEOUT_S = 10.0
# The read timeout is the longest wait for the next byte, so an answer sent a byte at a time never ran out of it. Each
# answer must arrive whole within the connect and read timeouts together, counted from when its headers arrive (a slow
# start doesn't take the body's time): what a node that sends nothing gets. Its largest real answer (a poll's 1.3 MB)
# takes 0.1 s on a 100 Mbit link.
# /v1/info waits at most a few seconds for the first GPU detection and never for a re-check, so a node that doesn't
# answer it this fast is stuck; three tries of it then call a hung node offline within a minute, however slowly it
# sends, while the files it dropped are held back from it.
INFO_TIMEOUT_S = 10.0
# A rescan runs GPU detection and the Vulkan probe while the request waits (measured 0.7-1.3 s). FFmpeg's own time
# limits can add up to about 100 s on a slow or wedged GPU; giving up earlier would leave a lost GPU unnoticed.
GPU_RESCAN_TIMEOUT_S = 120.0
# The longest wait for the next byte of a task's frames. The node sends the tar it already wrote, so bytes start at
# once and keep coming however slow the link: this long with none is a stalled link. A job's cancel, or the app's
# stop, is seen at the next piece of a flowing download, and waits for a stalled one no longer than this.
ARTIFACT_TIMEOUT_S = 30.0
# The longest wait for the artifact's headers: a busy node answers a queued request once the earlier ones finish, and
# the finished work isn't redone if this gives up first. A cancel or stop isn't seen until the headers come.
ARTIFACT_HEADERS_TIMEOUT_S = 120.0
# The longest plausible preview (a 4-hour film at the 1 s interval: 14,400 frames of tens of KB each) is well under
# this; a node sending more is refused rather than held in memory.
MAX_ARTIFACT_BYTES = 1024 * 1024 * 1024
# The whole artifact must arrive within this, from its headers on: MAX_ARTIFACT_BYTES does at 1.2 MB/s (10 Mbit/s).
ARTIFACT_DEADLINE_S = 15 * 60.0
# JSON parses into ~25x its size here (each 3-byte ``[],`` is a 64-byte list), so each answer gets a cap that fits it.
# Most answers are one small object: health 164 bytes and info under 1 KB measured, a few KB with many GPUs.
MAX_ANSWER_BYTES = 1024 * 1024
# A poll carries up to 2000 log lines and the task's result; the node's log 2000 lines; an access check 200 files.
# Measured: 2000 log lines with a traceback each 1.3 MB, the largest credits result of 43,144 real files 235 KB, an
# access check of 200 files 49 KB. The costliest 8 MB of JSON parses into ~220 MB.
MAX_LIST_ANSWER_BYTES = 8 * 1024 * 1024


class NodeError(Exception):
    """Base class for every node client failure."""


# Why nothing answered (``NodeUnreachableError.reason``), so a caller can say what to check.
UNREACHABLE_REFUSED = "refused"
UNREACHABLE_TIMEOUT = "timeout"
UNREACHABLE_DNS = "dns"
UNREACHABLE_TLS = "tls"
# It answered over https, but this app refused its certificate (self-signed, a private authority, another name).
UNREACHABLE_TLS_CERTIFICATE = "tls_certificate"
# It answered, but holds this app's address back after too many wrong keys (429).
UNREACHABLE_RATE_LIMITED = "rate_limited"
# A node that calls this app (``nodes.link``) isn't asking for work.
UNREACHABLE_NOT_CALLING = "not_calling"


def unreachable_advice(
    reason: str, url: str, name: str = "It", *, was_seen: bool = False, connected: bool = False, stalled: bool = False
) -> str:
    """What to check when a node didn't answer, in plain words: Add node and the node's card both say this.

    Args:
        reason: One of the ``UNREACHABLE_*`` codes, or "" when it isn't known.
        url: The address that was tried.
        name: Who starts a sentence about the node: "It" in Add node, the node's name on its card.
        was_seen: The node answered at this address before, so a name that no longer resolves more likely means it
            stopped or was renamed than that the name was typed wrong.
        connected: The connection was made but no answer came (``NodeTimeoutError``). Over http that is a stuck node,
            not a firewall; over https it is what a node without an https proxy in front looks like.
        stalled: The answer began (its headers came) and then stopped (``NodeStalledError``): the address is right.

    Returns:
        One or two sentences.
    """
    https = url.lower().startswith("https:")
    if connected and not https:
        return f"{name} accepts connections but doesn't answer. It may be stuck or overloaded: restart it."
    if stalled:
        # The headers came, so whatever is there speaks the scheme used (a working https proxy, say): not a wrong
        # scheme.
        return f"{name} stopped answering partway. It may be stuck or overloaded: try again, or restart it."
    if reason == UNREACHABLE_DNS:
        host = urlsplit(url).hostname or "that machine"
        if was_seen:
            # Docker's DNS drops a stopped container's name from a shared network.
            return f"Can't find {host}. {name} may be stopped or renamed. Check it is running, or use its IP address."
        return f"Can't find {host}. Check the name, or use the node's IP address."
    if reason == UNREACHABLE_TLS or (reason == UNREACHABLE_TIMEOUT and https):
        # A node without an https proxy in front never answers the TLS handshake: https to it times out.
        start = f"{name} doesn't answer over https" if reason == UNREACHABLE_TLS else "No answer over https in time"
        return f"{start}. A node speaks http unless you put it behind an https proxy: use http:// instead."
    if reason == UNREACHABLE_TLS_CERTIFICATE:
        return (
            f"{name} answers over https, but this app doesn't trust its certificate (self-signed, or from your own "
            "certificate authority). Let this app trust it with REQUESTS_CA_BUNDLE (see the guide), or use http://."
        )
    if reason == UNREACHABLE_REFUSED:
        return (
            f"Nothing is listening on that port. Check the port ({protocol.DEFAULT_PORT} unless the installer printed "
            "another or you set NODE_PORT), and that the node is running."
        )
    if reason == UNREACHABLE_TIMEOUT:
        return (
            "No answer in time. Check the address, that the node is running, and that a firewall lets this app "
            "reach it."
        )
    if reason == UNREACHABLE_RATE_LIMITED:
        return (
            "The node is holding back requests from this address after too many wrong keys. Wait a minute and try "
            "again. If it keeps happening, something else reaching the node from the same address (or through the "
            "same proxy) is using an old key."
        )
    return "Nothing answered at this address. Check the address and port, and that the node is running."


class NodeUnreachableError(NodeError):
    """No answer: connection refused, timed out, DNS, TLS, or a 5xx from something in between.

    Args:
        message: What went wrong, in plain words.
        reason: One of the ``UNREACHABLE_*`` codes, or "" when it isn't known.
    """

    def __init__(self, message: str, *, reason: str = "") -> None:
        super().__init__(message)
        self.reason = reason


class NodeStoppingError(NodeUnreachableError):
    """The node is stopping (503 ``node_stopping``): it took nothing, and is back once it has restarted."""


class NodeRateLimitedError(NodeUnreachableError):
    """The node asks this app's address to wait (429): too many wrong keys came from it, maybe from something else
    sharing it. The key wasn't compared and nothing ran, so this is a wait, not a refused key.

    Args:
        message: What went wrong, in plain words.
    """

    def __init__(self, message: str) -> None:
        super().__init__(message, reason=UNREACHABLE_RATE_LIMITED)


class NodeTimeoutError(NodeUnreachableError):
    """The request reached the node but no answer came: it didn't come in time, or the connection dropped before it
    did. Unlike a refused connection, the node may have acted on it."""


class NodeStalledError(NodeTimeoutError):
    """The answer's headers came, then no byte for a whole read timeout: the address and scheme are right."""


class NodeAuthError(NodeError):
    """The node refused the key (401)."""


class NodeProtocolError(NodeError):
    """The node speaks another protocol, or answered with something that isn't this protocol.

    Args:
        message: What went wrong.
        node: The ``node`` block of a node that refused this app's protocol (it names the node's version); None when
            whatever answered isn't a node of this app (an older Plex helper answers without one).
        update: That refusal's ``update`` block, from a node that can update itself.
        web_page: What answered sent a web page (HTML), not a node's JSON.
        app_instance: What answered is this app's web side (``protocol.APP_INSTANCE_HEADER``): its instance id.
    """

    def __init__(
        self,
        message: str,
        *,
        node: dict | None = None,
        update: object = None,
        web_page: bool = False,
        app_instance: str = "",
    ) -> None:
        super().__init__(message)
        self.node = node
        self.update = update
        self.web_page = web_page
        self.app_instance = app_instance


class NodeUnknownTaskError(NodeError):
    """The node doesn't know the task (it restarted, or expired the task)."""


class NodeRequestError(NodeError):
    """The node refused the request (400, kind ``request``): it is malformed, or asks for a role the node wasn't
    started with (a GPU rescan or an access check on a node without the worker role); or it hasn't what was asked for
    (404, kind ``request``: the artifact of a task that made none)."""


class NodeCantStartError(NodeError):
    """The node couldn't take the task (400, kind ``failed``: its temp folder is full or can't be written). Nothing
    ran, so the file can go to another worker."""


class NodeTaskDeletedError(NodeError):
    """The node refused a start whose task id this app had already deleted (409 ``task_deleted``): nothing ran."""


class NodeUpdateRunningError(NodeError):
    """The node is already updating itself (409 ``failed``): nothing new was started."""


class NodeVersionError(NodeError):
    """The node took the task but runs another version or build than this app: it was replaced since its last health
    check, which would hold it. The task runs there until it is deleted, and other code may give another result."""


class NotCallingError(requests.ConnectionError):
    """A link's message the node never took (``nodes.link.session``)."""


def unreachable(base: str, exc: requests.RequestException) -> NodeUnreachableError:
    """A request that got no answer, saying why in plain words (never the exception's class name)."""
    if isinstance(exc, NotCallingError):
        return NodeUnreachableError(f"{base} isn't calling this app", reason=UNREACHABLE_NOT_CALLING)
    cause = getattr(exc.args[0], "reason", None) if exc.args else None
    if isinstance(exc, requests.exceptions.SSLError) and _certificate_refused(cause):
        return NodeUnreachableError(
            f"{base} answered over https, but its certificate isn't trusted by this app",
            reason=UNREACHABLE_TLS_CERTIFICATE,
        )
    if isinstance(exc, requests.exceptions.SSLError):
        return NodeUnreachableError(f"{base} didn't answer over https", reason=UNREACHABLE_TLS)
    if isinstance(cause, NameResolutionError):
        host = base.split("://", 1)[-1].split("/", 1)[0].rsplit(":", 1)[0]
        return NodeUnreachableError(
            f"{base} didn't answer (no machine called {host} was found)", reason=UNREACHABLE_DNS
        )
    if isinstance(exc, requests.Timeout):
        cls = NodeTimeoutError if isinstance(exc, requests.ReadTimeout) else NodeUnreachableError
        return cls(f"{base} didn't answer in time", reason=UNREACHABLE_TIMEOUT)
    if isinstance(cause, NewConnectionError) and "refused" in str(cause).lower():
        return NodeUnreachableError(f"{base} didn't answer (connection refused)", reason=UNREACHABLE_REFUSED)
    return NodeUnreachableError(f"{base} didn't answer (no connection)")


def _certificate_refused(cause: object) -> bool:
    """Whether a TLS failure was this app refusing the certificate, so the address does speak https.

    urllib3 wraps the handshake's ``ssl.SSLCertVerificationError`` in its own ``SSLError``.
    """
    return any(isinstance(error, ssl.SSLCertVerificationError) for error in (cause, *getattr(cause, "args", ())))


def _answer_lost(exc: requests.ConnectionError) -> bool:
    """Whether the connection dropped after it was made (closed or reset mid-request), so the node may have the
    request; a connection never made (refused, DNS) reaches requests as ``MaxRetryError`` instead."""
    reason = exc.args[0] if exc.args else None
    return any(isinstance(cause, ProtocolError | ConnectionResetError) for cause in (reason, exc.__context__))


def _set_body_timeout(response: Any, seconds: float) -> None:
    """Make the wait for the next byte of the body ``seconds`` (the request's timeout covered the headers).

    urllib3 keeps the connection of a streamed answer on ``raw``. One the node closes after its answer (``Connection:
    close``) has no socket left on it once the headers are read, so its body keeps the request's timeout.
    """
    sock = getattr(getattr(getattr(response, "raw", None), "_connection", None), "sock", None)
    if sock is not None:
        sock.settimeout(seconds)
    # A link's answer has no socket (``nodes.link.session``).
    set_read_timeout = getattr(getattr(response, "raw", None), "set_read_timeout", None)
    if set_read_timeout is not None:
        set_read_timeout(seconds)


class _HeadersDeadline:
    """A connection whose answer's status line and headers must all arrive within its read timeout.

    The socket's timeout bounds each read, not their sum, so headers sent a byte at a time, each just inside it, held
    the calling thread for as long as the sender liked (the body has its own deadline: ``answer_pieces``). At the
    deadline the socket is shut down, which wakes the blocked read; the request then fails as a read timeout, and
    urllib3 closes the connection rather than pooling it.

    Through an http proxy, an https request's CONNECT reply is read while connecting, before this: it is bounded only
    per read.
    """

    timeout: Any
    sock: Any

    def getresponse(self) -> Any:
        """The answer once its headers have come, as urllib3's; a read timeout once they haven't by the deadline.

        Raises:
            TimeoutError: The headers didn't all arrive within the read timeout (urllib3 makes it a read timeout).
        """
        budget = self.timeout
        sock = self.sock
        if not isinstance(budget, int | float) or sock is None:
            return super().getresponse()  # type: ignore[misc]
        lock = threading.Lock()
        expired = finished = False

        def expire() -> None:
            nonlocal expired
            # Shut under the lock: once ``finished`` the connection may be closed and its descriptor reused elsewhere.
            with lock:
                if finished:
                    return
                expired = True
                _shut_down(sock)

        timer = threading.Timer(budget, expire)
        timer.daemon = True
        try:
            timer.start()
        except RuntimeError:
            # No thread to spare (a process limit, or the interpreter shutting down): each read is still bounded.
            logger.warning("No thread for a node answer's headers deadline; waiting on the read timeout alone")
            return super().getresponse()  # type: ignore[misc]
        try:
            response = super().getresponse()  # type: ignore[misc]
        finally:
            timer.cancel()
            # Under the lock, so a watchdog firing just as the headers came either shut the socket and is seen here,
            # or sees ``finished`` and leaves alone a socket whose body is still to be read.
            with lock:
                finished = True
                gave_up = expired
            if gave_up:
                # A shut socket ends the headers early (http.client reads its EOF as their end) or fails the read.
                raise TimeoutError(f"the answer's headers didn't arrive within {budget} s")
        return response


def _shut_down(sock: Any) -> None:
    """Shut ``sock`` down for reading and writing, waking a read blocked on it in another thread.

    ``ssl.SSLSocket.shutdown`` also drops its TLS state, which the thread inside the read still uses; the plain
    socket's shutdown leaves that alone. Through an https proxy the TLS layer wraps the socket as ``.socket``.
    """
    raw = getattr(sock, "socket", sock)
    if isinstance(raw, socket.socket):
        try:
            socket.socket.shutdown(raw, socket.SHUT_RDWR)
        except OSError:
            pass  # already closed


class _HeadersDeadlineHTTPConnection(_HeadersDeadline, HTTPConnection):
    pass


class _HeadersDeadlineHTTPSConnection(_HeadersDeadline, HTTPSConnection):
    pass


class _HeadersDeadlineHTTPPool(HTTPConnectionPool):
    ConnectionCls = _HeadersDeadlineHTTPConnection


class _HeadersDeadlineHTTPSPool(HTTPSConnectionPool):
    ConnectionCls = _HeadersDeadlineHTTPSConnection


_HEADERS_DEADLINE_POOLS = {"http": _HeadersDeadlineHTTPPool, "https": _HeadersDeadlineHTTPSPool}


class _HeadersDeadlineAdapter(HTTPAdapter):
    """requests' adapter, with connections that give up on headers that don't arrive within the read timeout."""

    def init_poolmanager(self, *args: Any, **kwargs: Any) -> None:
        super().init_poolmanager(*args, **kwargs)
        self.poolmanager.pool_classes_by_scheme = _HEADERS_DEADLINE_POOLS

    def proxy_manager_for(self, proxy: str, **proxy_kwargs: Any) -> PoolManager:
        manager = super().proxy_manager_for(proxy, **proxy_kwargs)
        # A SOCKS proxy's manager brings its own connection classes; only an http(s) proxy's uses urllib3's.
        if manager.pool_classes_by_scheme.get("https") is HTTPSConnectionPool:
            manager.pool_classes_by_scheme = _HEADERS_DEADLINE_POOLS
        return manager


def new_session() -> requests.Session:
    """A ``requests.Session`` for talking to nodes: an answer's headers, like its body, have a deadline.

    Returns:
        The session.
    """
    session = requests.Session()
    adapter = _HeadersDeadlineAdapter()
    session.mount("http://", adapter)
    session.mount("https://", adapter)
    return session


class DownloadCancelledError(NodeError):
    """The caller's ``cancel_check`` turned true while an answer was arriving."""


class AnswerTooSlowError(requests.Timeout):
    """An answer that didn't arrive whole by its deadline (``answer_pieces``)."""


def answer_pieces(
    response: Any, chunk_bytes: int, deadline: float, cancel_check: Callable[[], bool] | None = None
) -> Iterator[bytes]:
    """A streamed answer's body as it arrives, given up on once ``deadline`` (``time.monotonic()``) has passed.

    ``iter_content`` waits for a whole chunk, which an answer sent a byte at a time never fills; urllib3's ``read1``
    hands over what one read of the socket brought, so the answer is given up on at most one read (one read timeout)
    past the deadline.

    Args:
        response: A ``requests`` answer, opened with ``stream=True``.
        chunk_bytes: The most bytes one piece holds.
        deadline: When to give up.
        cancel_check: Asked after each piece; true gives the answer up.

    Raises:
        DownloadCancelledError: ``cancel_check`` turned true before the answer ended.
        AnswerTooSlowError: The deadline passed before the answer ended.
        requests.RequestException: The connection timed out, dropped or broke mid-answer.
    """
    pieces: Iterator[bytes] = iter(partial(response.raw.read1, chunk_bytes), b"")
    while True:
        try:
            piece = next(pieces, b"")
        # read1 raises urllib3's errors, which iter_content wraps in requests' own (these, as it does).
        except ReadTimeoutError as exc:
            raise requests.ConnectionError(exc) from exc
        except HTTPError as exc:
            raise requests.exceptions.ChunkedEncodingError(exc) from exc
        if not piece:
            return
        if time.monotonic() >= deadline:
            raise AnswerTooSlowError("the answer didn't arrive whole in time")
        if cancel_check is not None and cancel_check():
            raise DownloadCancelledError("the download was cancelled")
        yield piece


@dataclass(frozen=True)
class NodeAddress:
    """Where a node is and the key it expects."""

    url: str
    key: str
    # What messages call the node, when its address isn't something to show.
    label: str = ""

    @property
    def name(self) -> str:
        return self.label or self.base

    @property
    def base(self) -> str:
        return self.url.rstrip("/")


class NodeClient:
    """Calls one node's routes. Safe to share between threads: each thread gets its own ``requests.Session``.

    The health loop and every job thread running a task on the node use one client, and ``requests`` doesn't promise
    that a ``Session`` (its cookie jar and connection pool) is safe to use from several threads at once.

    Args:
        address: The node's URL and key.
        session: Used by every thread (a link's session, or a test's).
        gone_after_s: How long the node may be silent before a task on it is given up; None for the executor's own.
    """

    def __init__(
        self, address: NodeAddress, *, session: requests.Session | None = None, gone_after_s: float | None = None
    ) -> None:
        self._address = address
        self.gone_after_s = gone_after_s
        self._shared_session = session
        self._local = threading.local()

    @property
    def _session(self) -> requests.Session:
        if self._shared_session is not None:
            return self._shared_session
        session = getattr(self._local, "session", None)
        if session is None:
            session = self._local.session = new_session()
        return session

    def _headers(self) -> dict[str, str]:
        return {"Authorization": f"Bearer {self._address.key}", protocol.PROTOCOL_HEADER: str(protocol.NODE_PROTOCOL)}

    def _call(
        self, method: str, path: str, *, json: dict | None = None, read_timeout: float | None = None,
        raw: bool = False, limit: int = MAX_ANSWER_BYTES, deadline_s: float | None = None,
        cancel_check: Callable[[], bool] | None = None,
    ) -> Any:  # fmt: skip
        if read_timeout is None:
            read_timeout = READ_TIMEOUT_S
        # The whole body's time, from when the headers arrive: by default the connect and read timeouts together, or
        # ARTIFACT_DEADLINE_S for a raw answer (the artifact).
        if deadline_s is None:
            deadline_s = ARTIFACT_DEADLINE_S if raw else CONNECT_TIMEOUT_S + read_timeout
        # An artifact's headers wait for a busy node's queue; once its bytes flow, a stall is read_timeout long.
        headers_timeout = ARTIFACT_HEADERS_TIMEOUT_S if raw else read_timeout
        # A node never compresses its answers, and requests would inflate a compressed one in memory past any cap.
        headers = {"Accept-Encoding": "identity", **self._headers()}
        try:
            response = self._session.request(
                method,
                self._address.base + path,
                json=json,
                headers=headers,
                timeout=(CONNECT_TIMEOUT_S, headers_timeout),
                # A redirect would carry the task (paths, mappings) to a host that isn't the node.
                allow_redirects=False,
                stream=True,
            )
        except requests.ConnectionError as exc:
            if _answer_lost(exc) and not isinstance(exc, requests.exceptions.SSLError):
                raise NodeTimeoutError(f"{self._address.name} dropped the connection before answering") from exc
            raise unreachable(self._address.name, exc) from exc
        except requests.RequestException as exc:
            raise unreachable(self._address.name, exc) from exc
        except (HTTPError, ValueError, UnicodeError) as exc:
            # urllib3 refuses some addresses requests prepared (an empty host label: LocationParseError) before it
            # connects; such a node can never answer.
            raise NodeUnreachableError(f"{self._address.name} can't be reached: {type(exc).__name__}") from exc
        with response:
            if headers_timeout != read_timeout:
                _set_body_timeout(response, read_timeout)
            return self._answer(
                response, path, raw=raw, limit=limit, deadline=time.monotonic() + deadline_s, cancel_check=cancel_check
            )

    def _read(
        self,
        response: requests.Response,
        limit: int,
        deadline: float,
        cancel_check: Callable[[], bool] | None = None,
    ) -> bytearray:
        """The body, refused once it passes ``limit`` bytes (returned as read: a copy of an artifact is ~1 GB), or
        once ``deadline`` has passed."""
        body = bytearray()
        try:
            for chunk in answer_pieces(response, 1024 * 1024, deadline, cancel_check):
                body += chunk
                if len(body) > limit:
                    raise NodeProtocolError(f"{self._address.name} sent more than {limit // (1024 * 1024)} MB")
        # The answer had started, so the node may have acted on the request.
        except AnswerTooSlowError as exc:
            raise NodeTimeoutError(f"{self._address.name} didn't answer in time", reason=UNREACHABLE_TIMEOUT) from exc
        except requests.RequestException as exc:
            if exc.args and isinstance(exc.args[0], ReadTimeoutError):
                # It waited out its whole read timeout, like no answer at all: asking again waits as long again.
                raise NodeStalledError(
                    f"{self._address.name} stopped sending partway through its answer", reason=UNREACHABLE_TIMEOUT
                ) from exc
            raise NodeTimeoutError(f"{self._address.name} dropped the connection while answering") from exc
        return body

    def _error_kind(self, response: requests.Response, deadline: float) -> str:
        """The ``error.kind`` of a node's JSON answer, or "" when the answer isn't one (a proxy's error page)."""
        try:
            body = parse_json(self._read(response, MAX_ANSWER_BYTES, deadline))
        except (ValueError, RecursionError, NodeError):  # RecursionError: JSON nested deeper than the parser goes
            return ""
        error = body.get("error") if isinstance(body, dict) else None
        return str(error.get("kind") or "") if isinstance(error, dict) else ""

    def _answer(
        self,
        response: requests.Response,
        path: str,
        *,
        raw: bool,
        limit: int,
        deadline: float,
        cancel_check: Callable[[], bool] | None = None,
    ) -> Any:
        """The node's answer to ``path``: the JSON body (refused unparsed past ``limit`` bytes), or the bytes when
        ``raw``; anything else, or an answer still arriving at ``deadline``, raises."""
        app_instance = str(response.headers.get(protocol.APP_INSTANCE_HEADER) or "")
        if app_instance:
            raise NodeProtocolError(
                f"{self._address.name} is this app's web page, not a node", app_instance=app_instance
            )
        if response.status_code == 401:
            raise NodeAuthError(f"{self._address.name} refused the key")
        if response.status_code == 429:
            raise NodeRateLimitedError(
                f"{self._address.name} asks this app to wait: too many wrong keys came from here"
            )
        if response.status_code >= 500:
            if response.status_code == 503 and self._error_kind(response, deadline) == protocol.KIND_NODE_STOPPING:
                raise NodeStoppingError(f"{self._address.name} is restarting")
            raise NodeUnreachableError(f"{self._address.name} answered HTTP {response.status_code}")
        if 300 <= response.status_code < 400:
            raise NodeProtocolError(f"{self._address.name} answered with a redirect (HTTP {response.status_code})")
        encoding = str(response.headers.get("Content-Encoding") or "identity").strip().lower()
        if encoding != "identity":
            raise NodeProtocolError(f"{self._address.name} sent a {encoding}-compressed answer")
        if raw and response.status_code == 200:
            return self._read(response, MAX_ARTIFACT_BYTES, deadline, cancel_check)
        try:
            body = parse_json(self._read(response, limit, deadline))
        except (ValueError, RecursionError) as exc:  # RecursionError: JSON nested deeper than Python's parser goes
            web_page = "html" in str(response.headers.get("Content-Type") or "").lower()
            raise NodeProtocolError(
                f"{self._address.name} didn't answer as a node (HTTP {response.status_code})", web_page=web_page
            ) from exc
        if not isinstance(body, dict):
            raise NodeProtocolError(f"{self._address.name} didn't answer as a node")
        raw_error = body.get("error")
        error: dict = raw_error if isinstance(raw_error, dict) else {}
        kind = error.get("kind")
        message = protocol.relayed_text(str(error.get("message") or kind or f"HTTP {response.status_code}"))
        if response.status_code == 404 and kind == protocol.KIND_UNKNOWN_TASK:
            raise NodeUnknownTaskError(message)
        if response.status_code == 404 and kind == protocol.KIND_REQUEST:
            # The node knows the route but hasn't what was asked for (the artifact of a task that made none).
            raise NodeRequestError(message)
        if response.status_code == 404:
            # A Plex helper from before nodes existed answers its own routes but 404s the node ones.
            raise NodeProtocolError(f"{self._address.name} doesn't know {path} (an older Plex database node?)")
        if response.status_code == 409 and kind == protocol.KIND_PROTOCOL:
            node = body.get("node")
            raise NodeProtocolError(message, node=node if isinstance(node, dict) else None, update=body.get("update"))
        if response.status_code == 409 and kind == protocol.KIND_TASK_DELETED:
            raise NodeTaskDeletedError(message)
        if response.status_code == 409 and kind == protocol.KIND_FAILED:
            raise NodeUpdateRunningError(message)
        if response.status_code == 400 and kind == protocol.KIND_FAILED:
            raise NodeCantStartError(message)
        if response.status_code == 400:
            raise NodeRequestError(message)
        if response.status_code >= 400:
            raise NodeProtocolError(f"{self._address.name} answered HTTP {response.status_code}: {message}")
        return body

    def info(self) -> dict:
        """``GET /v1/info``: identity, roles, GPUs, CPU/RAM/temp, Plex database facts."""
        return self._call("GET", protocol.ROUTE_INFO, read_timeout=INFO_TIMEOUT_S)

    def rescan_gpus(self) -> dict:
        """``POST /v1/gpus/rescan``: run GPU detection again and answer with the fresh list."""
        return self._call("POST", protocol.ROUTE_GPUS_RESCAN, json={}, read_timeout=GPU_RESCAN_TIMEOUT_S)

    def update(self, version: str, commit: str) -> dict:
        """``POST /v1/update``: install ``version``, built from ``commit``, in the background.

        Raises:
            NodeUpdateRunningError: It is already updating.
            NodeRequestError: It can't update itself.
        """
        return self._call("POST", protocol.ROUTE_UPDATE, json={"version": version, "commit": commit})

    def access_check(self, mappings: list[protocol.PathMapping], files: list[dict]) -> dict:
        """``POST /v1/access-check`` for up to a few dozen ``{"path", "size", "mtime_ns"}`` files."""
        body = {"mapping": [m.to_json() for m in mappings], "files": files}
        return self._call(
            "POST", protocol.ROUTE_ACCESS_CHECK, json=body, read_timeout=30.0, limit=MAX_LIST_ANSWER_BYTES
        )

    def start_task(self, spec: dict) -> str:
        """``POST /v1/tasks``; returns the task id (the spec's ``client_task_id`` when it carries one).

        Raises:
            NodeVersionError: The node took the task but doesn't run this app's version and build. The caller deletes
                the task by the ``client_task_id`` it sent.
            NodeError: The node didn't take the task, or didn't answer.
        """
        body = self._call("POST", protocol.ROUTE_TASKS, json=spec)
        task_id = body.get("id")
        if not isinstance(task_id, str) or not task_id:
            raise NodeProtocolError(f"{self._address.name} started a task without an id")
        self._refuse_another_version(body)
        return task_id

    def _refuse_another_version(self, answer: dict) -> None:
        """Hold a worker to the health check's version and build rule (``NodeRegistry._read_info``), by the ``node``
        block each of its answers carries."""
        block = answer.get("node")
        node: dict = block if isinstance(block, dict) else {}
        version, build = protocol.relayed_text(node.get("version")), protocol.relayed_text(node.get("build"))
        if version != __version__:
            raise NodeVersionError(
                f"{self._address.name} runs version {version or 'unknown'} and this app runs {__version__}"
            )
        app_build = protocol.build_sha()
        if not protocol.same_build(build, app_build):
            raise NodeVersionError(
                f"{self._address.name} runs another build of version {version} ({build[:7]}) than this app "
                f"({app_build[:7]})"
            )

    def poll_task(self, task_id: str, *, log_from: int = 0) -> dict:
        """``GET /v1/tasks/<id>?log_from=N``: the task state with log lines from ``log_from`` on."""
        return self._call(
            "GET", f"{protocol.ROUTE_TASKS}/{task_id}?log_from={int(log_from)}", limit=MAX_LIST_ANSWER_BYTES
        )

    def cancel_task(self, task_id: str) -> None:
        """``POST /v1/tasks/<id>/cancel``."""
        self._call("POST", f"{protocol.ROUTE_TASKS}/{task_id}/cancel", json={})

    def pause_task(self, task_id: str) -> None:
        """``POST /v1/tasks/<id>/pause``: the task's ``pause_check()`` reads True until it is resumed."""
        self._call("POST", f"{protocol.ROUTE_TASKS}/{task_id}/pause", json={})

    def resume_task(self, task_id: str) -> None:
        """``POST /v1/tasks/<id>/resume``."""
        self._call("POST", f"{protocol.ROUTE_TASKS}/{task_id}/resume", json={})

    def fetch_artifact(self, task_id: str, cancel_check: Callable[[], bool] | None = None) -> bytes | bytearray:
        """``GET /v1/tasks/<id>/artifact``: the task's artifact bytes (a preview's frames as a tar).

        Args:
            task_id: The node's task id.
            cancel_check: Asked after each piece of the body; true raises ``DownloadCancelledError``.
        """
        return self._call(
            "GET",
            f"{protocol.ROUTE_TASKS}/{task_id}/artifact",
            read_timeout=ARTIFACT_TIMEOUT_S,
            raw=True,
            cancel_check=cancel_check,
        )

    def delete_task(self, task_id: str, *, read_timeout: float = READ_TIMEOUT_S) -> None:
        """``DELETE /v1/tasks/<id>``: free the task's temp dir on the node."""
        self._call("DELETE", f"{protocol.ROUTE_TASKS}/{task_id}", read_timeout=read_timeout)

    def log(self, lines: int = 200) -> dict:
        """``GET /v1/log?lines=N``: the node's own recent log."""
        return self._call("GET", f"{protocol.ROUTE_LOG}?lines={int(lines)}", limit=MAX_LIST_ANSWER_BYTES)
