"""The contract of a link: how a worker node that calls the app gets its messages and sends its answers.

The messages themselves are the node protocol's (``nodes.protocol``), unchanged: a link only carries them over
requests the node makes. Both sides import this module, so nothing here holds any state.

The node pairs once with a code (:data:`ROUTE_PAIR`) and gets a key of its own. From then on it asks for messages
(:data:`ROUTE_NEXT`), a request the app holds until there is one, and posts each answer in numbered pieces
(:data:`ROUTE_ANSWER`).
"""

from __future__ import annotations

import secrets
import urllib.parse

# The link this build speaks, sent by the node when it pairs and with every request for messages.
LINK_VERSION = 1

# Under the app's address, with one prefix so that a proxy with a login needs one rule to let nodes through.
ROUTE_PREFIX = "/api/node-link"
ROUTE_PAIR = f"{ROUTE_PREFIX}/pair"
ROUTE_NEXT = f"{ROUTE_PREFIX}/next"
ROUTE_ANSWER = f"{ROUTE_PREFIX}/answer"  # then "/<message id>"
ROUTE_BYE = f"{ROUTE_PREFIX}/bye"

# The app's id of the node, beside "Authorization: Bearer <the link's key>".
NODE_HEADER = "X-MPG-Link-Node"
# On an answer's pieces. The process id is a new one each time the node starts.
PROCESS_HEADER = "X-MPG-Link-Process"
PIECE_HEADER = "X-MPG-Link-Piece"  # 0, 1, 2 ...
LAST_HEADER = "X-MPG-Link-Last"  # "1" on the last piece
STATUS_HEADER = "X-MPG-Link-Status"  # the answer's HTTP status, on piece 0

# Why the app refused a request (``{"error": {"kind", "message"}}``), with the HTTP status each is sent with.
KIND_REQUEST = "request"
KIND_AUTH = "auth"
KIND_CODE = "code"
KIND_LINK_VERSION = "link"
KIND_VERSION = "version"
KIND_BUILD = "build"
KIND_ROLE = "role"
KIND_OTHER_NODE = "other_node"
KIND_OTHER_MACHINE = "other_machine"
KIND_GONE = "gone"
KIND_RATE_LIMITED = "rate_limited"
KIND_BUSY = "busy"
KIND_STATUS = {
    KIND_REQUEST: 400,
    KIND_AUTH: 401,
    KIND_CODE: 403,
    KIND_LINK_VERSION: 409,
    KIND_VERSION: 409,
    KIND_BUILD: 409,
    KIND_ROLE: 409,
    KIND_OTHER_NODE: 409,
    KIND_OTHER_MACHINE: 409,
    KIND_GONE: 410,
    KIND_RATE_LIMITED: 429,
    KIND_BUSY: 503,
}

# How long the app holds a request for messages. Short, so a connection that died without either side hearing of it
# (a laptop on another network) is replaced soon.
HOLD_S = 10.0
NEXT_READ_TIMEOUT_S = HOLD_S + 5.0
# No request from the node for this long: it isn't connected. Longer than a node takes to notice a dead connection and
# ask again (:data:`NEXT_READ_TIMEOUT_S`, then the first of :data:`RETRY_DELAYS_S`).
GONE_S = 20.0
# Below the app's own limit for a request, and nginx's default one, of 1 MiB each.
PIECE_BYTES = 900 * 1024
# How many pieces of one answer the app keeps for its reader before the node has to wait.
PIECES_AHEAD = 4
# How long a piece waits for the reader to make room before the node is told to send it again. Short for the same reason
# as HOLD_S: pieces stuck in a dead connection keep the node's other answers waiting.
PIECE_HOLD_S = 8.0
# The rest is for a slow uplink: two pieces at once take 15 s over 1 Mbit/s, and most of that counts as waiting.
PIECE_READ_TIMEOUT_S = PIECE_HOLD_S + 12.0
# Between tries of a node that can't reach the app; the last one repeats.
RETRY_DELAYS_S = (1.0, 2.0, 4.0, 8.0, 10.0)

CODE_TTL_S = 30 * 60.0
CODE_LENGTH = 8
# Without 0, O, 1, I and L, which are easy to misread, and U, so a code is less likely to spell a word.
CODE_ALPHABET = "23456789ABCDEFGHJKMNPQRSTVWXYZ"

APP_URL_MAX_LEN = 500
# The longest id a node process may give itself.
PROCESS_MAX_LEN = 64

# Said by the app to a node that pairs, and by the node itself.
CODE_GONE = "This code no longer works. Open Add node in the app and copy a new command."
PLEX_DB_NODE = "This node also opens Plex's database, so add it by its address."


class Refused(Exception):
    """The app turned a node's request away.

    Args:
        kind: One of ``KIND_*``.
        message: Why, for the user and the node's log.
    """

    def __init__(self, kind: str, message: str) -> None:
        super().__init__(message)
        self.kind = kind


def other_machine(name: str) -> str:
    """Why a machine is refused while another one is connected with the same config folder."""
    return f"Another machine is already connected as {name}. Give this one its own config folder and a new command."


def new_code() -> str:
    """A random one-time code as the user sees it, ``K7QF-29XM``."""
    code = "".join(secrets.choice(CODE_ALPHABET) for _ in range(CODE_LENGTH))
    return f"{code[:4]}-{code[4:]}"


def clean_code(raw: object) -> str:
    """A typed or pasted code in the form codes are compared in.

    Args:
        raw: What was sent as the code.

    Returns:
        The code in upper case without dashes and spaces, or "" when ``raw`` can't be a code.
    """
    if not isinstance(raw, str) or len(raw) > 4 * CODE_LENGTH:
        return ""
    code = "".join(raw.split()).replace("-", "").upper()
    return code if len(code) == CODE_LENGTH and all(ch in CODE_ALPHABET for ch in code) else ""


def clean_app_url(raw: str) -> tuple[str | None, str]:
    """Validate the app's address as a node is given it (``APP_URL``).

    Args:
        raw: The address. It may have a path, for an app served under one by a proxy.

    Returns:
        ``(address without a trailing slash, "")`` or ``(None, message)``.
    """
    url = raw.strip().rstrip("/")
    shape = "APP_URL must be the app's http(s) address, like http://192.168.1.10:8080"
    try:
        parsed = urllib.parse.urlsplit(url)
        port = parsed.port  # raises ValueError when it isn't a number from 0 to 65535
    except ValueError:
        return None, shape
    if (
        parsed.scheme.lower() not in ("http", "https")
        or not parsed.hostname
        or port == 0
        or len(url) > APP_URL_MAX_LEN
        or any(ch.isspace() or not ch.isprintable() for ch in url)
    ):
        return None, shape
    if "@" in parsed.netloc or "?" in url or "#" in url:
        return None, "APP_URL must be a plain address with no username, password or query"
    return url, ""


def error_body(kind: str, message: str) -> dict:
    """The JSON body of a refused request; send it with ``KIND_STATUS[kind]``."""
    return {"error": {"kind": kind, "message": message}}
