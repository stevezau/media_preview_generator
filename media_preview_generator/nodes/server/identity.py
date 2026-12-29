"""Who this node is: a stable id, a display name, and the key the app must send.

``<CONFIG_DIR>/node.json`` holds ``{"id", "key", "announced"}``, and ``"app"`` once a node that calls the app has
paired with it (:class:`Link`). It is written with mode 0600. The id never changes, so the
app can tell this node from another one answering at the same address. The key the node expects is, in order: the one
passed in, ``NODE_KEY``, ``AGENT_TOKEN`` (what a Plex helper was set up with), else the generated one in node.json,
shown once in the console the first time it is the one in use (``announced`` records that it was).
"""

from __future__ import annotations

import ipaddress
import json
import math
import os
import secrets
import socket
import sys
import threading
import time
import uuid
from collections.abc import Callable, Mapping
from dataclasses import asdict, dataclass
from typing import Any

from loguru import logger

from ...utils import atomic_json_save, get_config_dir
from ..protocol import IDENTITY_FILE, KEY_MAX_LEN, ROLE_PLEX_DB, ROLE_WORKER, sendable_key
from .nodelog import SECRET_EXTRA

# The examples in the docs and compose files once carried keys with this in them; a key copied from there is public.
PLACEHOLDER_MARK = "change-me"
# A key set with NODE_KEY is new, so it must be long enough not to be guessed. A Plex helper's AGENT_TOKEN predates the
# rule: it keeps working whatever its length (with a warning), so an upgrade never locks the app out.
MIN_KEY_LENGTH = 16

# A key at least this long can't be guessed at any rate, so the right one is taken from an address that is held back.
# The keys the app and the node make are longer.
UNGUESSABLE_KEY_LENGTH = 32
MAKE_A_KEY = "openssl rand -hex 24"
# Wrong keys one caller address may send at once, then one more every WRONG_KEY_REFILL_S: guessing even a short
# AGENT_TOKEN runs at 20 keys a minute instead of hundreds a second. The app sends the right key and spends none, but
# shares an address's limit with anything else there (NAT, a proxy, an old copy with an old key). While the address is
# held back, only a right key of UNGUESSABLE_KEY_LENGTH or more gets in. Any other, right or wrong, is answered 429 with
# Retry-After -- a wait, never "wrong key", so the answer says nothing about a short one.
WRONG_KEY_BURST = 20
WRONG_KEY_REFILL_S = 3.0
# An IPv6 machine is usually handed a whole /64 and can use a new address in it for every request, and the other
# machines of its network share that /64 (or its ULA or link-local one). So each address has its own limit, and its /64
# as a whole one this many times looser (burst and refill): a device with an old key holds back only itself, and one
# taking a new address for every key guesses this many times faster than one address, no more.
WRONG_KEY_NETWORK_FACTOR = 10
# Addresses remembered at most; past it, those owing nothing are forgotten, then the longest quiet of those not held
# back. One held back is never forgotten: wrong keys from other addresses would otherwise give it its whole burst again.
WRONG_KEY_ADDRESSES_MAX = 4096
_WRONG_KEYS_EXTENSION = "mpg_node_wrong_keys"


def caller_key(address: str) -> str:
    """What one caller's wrong keys and connections are counted by: its address.

    Args:
        address: The caller's address as the server saw it.

    Returns:
        The address (an IPv4-mapped IPv6 address as plain IPv4, IPv6 in its short form), or ``address`` unchanged when
        it isn't an IP address.
    """
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return address
    if isinstance(ip, ipaddress.IPv6Address) and ip.ipv4_mapped is not None:
        return str(ip.ipv4_mapped)
    return str(ip)


def caller_network(address: str) -> str | None:
    """The /64 an IPv6 caller's address is in, counted as a whole too (:data:`WRONG_KEY_NETWORK_FACTOR`).

    Args:
        address: The caller's address as the server saw it.

    Returns:
        The /64 network, or None for an IPv4 (or IPv4-mapped) address and anything that isn't an IP address.
    """
    try:
        ip = ipaddress.ip_address(address)
    except ValueError:
        return None
    if not isinstance(ip, ipaddress.IPv6Address) or ip.ipv4_mapped is not None:
        return None
    return str(ipaddress.IPv6Network((int(ip) >> 64 << 64, 64)))


class WrongKeyLimit:
    """The wrong keys each caller address (:func:`caller_key`) and IPv6 /64 (:func:`caller_network`) sent lately, so a
    node's guards stop comparing keys from one that sends too many and tell it to wait (thread-safe).

    Args:
        burst: Wrong keys an address may send at once.
        refill_s: How long until it may send one more.
        clock: For tests.
    """

    def __init__(
        self,
        *,
        burst: int = WRONG_KEY_BURST,
        refill_s: float = WRONG_KEY_REFILL_S,
        clock: Callable[[], float] = time.monotonic,
    ) -> None:
        self._burst, self._refill_s, self._clock = burst, refill_s, clock
        # Address or /64 -> (wrong keys not yet refilled, as of when).
        self._owed: dict[str, tuple[float, float]] = {}
        # Those already named in the log for this run of wrong keys, so one that keeps sending them is named once.
        self._logged: set[str] = set()
        self._lock = threading.Lock()

    def _limits(self, counted: str) -> tuple[float, float]:
        """``(burst, refill_s)`` for an address, or the looser ones of a /64 (its key holds the "/")."""
        if "/" in counted:
            return self._burst * WRONG_KEY_NETWORK_FACTOR, self._refill_s / WRONG_KEY_NETWORK_FACTOR
        return self._burst, self._refill_s

    def _owing(self, counted: str, now: float) -> float:
        owed, since = self._owed.get(counted, (0.0, now))
        return max(0.0, owed - (now - since) / self._limits(counted)[1])

    def _wait_s(self, counted: str, now: float) -> float:
        burst, refill_s = self._limits(counted)
        return max(0.0, self._owing(counted, now) - (burst - 1)) * refill_s

    @staticmethod
    def _counted(address: str) -> list[str]:
        network = caller_network(address)
        return [caller_key(address), *([network] if network else [])]

    def blocked_for(self, address: str) -> int:
        """Whole seconds until ``address`` may send a key again; 0 when it may now.

        While it is above 0 the guards answer 429 without comparing the key, so a guesser learns nothing.
        """
        with self._lock:
            now = self._clock()
            wait_s = max(self._wait_s(counted, now) for counted in self._counted(address))
        return max(1, math.ceil(wait_s)) if wait_s > 0 else 0

    def note_wrong(self, address: str) -> None:
        """Count one wrong (or missing) key from ``address``; the first time it is held back, say so in the log."""
        named: list[str] = []
        with self._lock:
            now = self._clock()
            for counted in self._counted(address):
                before = self._owing(counted, now)
                if not before:
                    self._logged.discard(counted)
                self._owed[counted] = (before + 1, now)
                if before + 1 > self._limits(counted)[0] - 1 and counted not in self._logged:
                    self._logged.add(counted)
                    named.append(counted)
            if len(self._owed) > WRONG_KEY_ADDRESSES_MAX:
                owing = {c: self._owing(c, now) for c in self._owed}
                held = {c: v for c, v in self._owed.items() if owing[c] > self._limits(c)[0] - 1}
                room = max(0, WRONG_KEY_ADDRESSES_MAX // 2 - len(held))
                rest = sorted(
                    ((c, v) for c, v in self._owed.items() if 0 < owing[c] <= self._limits(c)[0] - 1),
                    key=lambda item: item[1][1],
                )
                self._owed = {**dict(rest[-room:] if room else []), **held}
                self._logged &= set(self._owed)
        for counted in named:
            logger.warning(
                "Too many wrong keys came from {}, so this node asks callers there to wait. Something there has an old "
                "key: give it the right one, or stop it.",
                f"addresses in {counted}" if "/" in counted else counted,
            )


def wrong_key_limit(app: Any) -> WrongKeyLimit:
    """The node app's one :class:`WrongKeyLimit`, shared by the node routes' guard and the Plex database role's."""
    return app.extensions.setdefault(_WRONG_KEYS_EXTENSION, WrongKeyLimit())


def _key_matches(authorization: str, key: bytes) -> bool:
    """Whether an ``Authorization`` header carries ``key``."""
    offered = authorization[7:].strip() if authorization.startswith("Bearer ") else ""
    # Compared as BYTES: werkzeug decodes headers as latin-1, and compare_digest raises TypeError on a str holding
    # anything above U+007F, so a stray non-ASCII byte would 500 on the auth path instead of 401.
    return bool(offered) and secrets.compare_digest(offered.encode("utf-8", "surrogateescape"), key)


def seconds_to_wait(authorization: str, key: bytes, wrong_keys: WrongKeyLimit, caller: str) -> int:
    """How long this caller is held back for wrong keys; 0 when its key may be checked now.

    The right key is let through, or a stranger at the same address (behind the same proxy, or a Docker that hides the
    callers' addresses) could cut the app off. Not a short one: there, a right guess would show through the limit.

    Args:
        authorization: The request's ``Authorization`` header ("" without one).
        key: The node's key, UTF-8 encoded.
        wrong_keys: The node app's limit (:func:`wrong_key_limit`).
        caller: The caller's address as the server saw it.
    """
    if len(key) >= UNGUESSABLE_KEY_LENGTH and _key_matches(authorization, key):
        return 0
    return wrong_keys.blocked_for(caller)


def key_accepted(authorization: str, key: bytes, wrong_keys: WrongKeyLimit, caller: str) -> bool:
    """Whether a request carries the node's key; one that doesn't is counted against its caller.

    Args:
        authorization: The request's ``Authorization`` header ("" without one).
        key: The node's key, UTF-8 encoded.
        wrong_keys: The node app's limit (:func:`wrong_key_limit`).
        caller: The caller's address as the server saw it.
    """
    ok = _key_matches(authorization, key)
    if not ok:
        wrong_keys.note_wrong(caller)
    return ok


@dataclass(frozen=True)
class NodeIdentity:
    """This node's id, name and expected key (``key_source`` says where the key came from, never the key)."""

    id: str
    name: str
    key: str
    key_source: str

    def __repr__(self) -> str:
        return f"NodeIdentity(id={self.id!r}, name={self.name!r}, key_source={self.key_source!r})"


def check_key(key: str, source: str, *, min_length: int = 0) -> str:
    """A key this node may use, refused at start rather than by a 401 on every request.

    The app refuses to store a key outside printable ASCII without spaces, so such a key could never match one it sends,
    and each request would fail like a typo on the app's side.

    Args:
        key: The key, without surrounding whitespace.
        source: Where it came from, as the start of the message.
        min_length: The fewest characters it may have.

    Returns:
        ``key``.

    Raises:
        SystemExit: The app can't send it, it is a docs example, or it is too short or too long.
    """
    if not sendable_key(key):
        raise SystemExit(
            f"{source} must be printable ASCII with no spaces: the app can't send a key with any other character."
        )
    if PLACEHOLDER_MARK in key.lower():
        raise SystemExit(
            f"{source} is the example key from the docs, so anyone can read it. Remove {source} and the node makes "
            f"a key of its own (shown once in its log), or set a random one, made with: {MAKE_A_KEY}"
        )
    if len(key) < min_length:
        raise SystemExit(
            f"{source} is too short to be safe ({len(key)} characters; use at least {min_length}). Remove it and the "
            f"node makes a key of its own (shown once in its log), or set a random one, made with: {MAKE_A_KEY}"
        )
    if len(key) > KEY_MAX_LEN:
        raise SystemExit(
            f"{source} is too long ({len(key)} characters; the app takes at most {KEY_MAX_LEN}). Remove it and the "
            f"node makes a key of its own (shown once in its log), or set a random one, made with: {MAKE_A_KEY}"
        )
    return key


def _write_private(path: str, data: dict[str, Any]) -> None:
    """Write ``node.json`` so that only this node's user can read its key."""
    atomic_json_save(path, data, permissions=0o600)


def node_user() -> str:
    """The user this node runs as, and where that is chosen, for the messages that ask to give it a file.

    The main image applies PUID/PGID itself. The Plex database image runs as a fixed user and ignores them (its compose
    file hands them to ``user:``), so with ``docker run`` only ``--user`` changes it.
    """
    if sys.platform == "win32":
        return "the Windows account running the node"
    if sys.platform == "darwin":
        return "the macOS user running the node"
    if os.environ.get("NODE_IMAGE_ROLES"):
        return "this container's user (`user:` in compose, `--user` with docker run)"
    return "this container's user (PUID/PGID)"


def _unreadable(path: str, exc: OSError) -> str:
    """Why ``node.json`` can't be read, and the fix (a changed container user is the usual cause)."""
    if not isinstance(exc, PermissionError):
        return f"Can't read {path} ({exc.strerror or type(exc).__name__}); fix it and restart."
    running = getattr(os, "geteuid", lambda: None)()  # Windows has no uids
    try:
        owner: int | None = os.stat(path).st_uid
    except OSError:
        owner = None
    whose = f"it belongs to user {owner} and this node runs as user {running}" if None not in (owner, running) else ""
    return (
        f"Can't read {path}{f' ({whose})' if whose else ''}. Run the node as the user that made it again, or give it "
        f"to {node_user()}, and restart."
    )


def named_roles(environ: Mapping[str, str]) -> list[str]:
    """The roles ``NODE_ROLES`` names, as written (the worker role when it is empty); ``app`` checks them."""
    raw = environ.get("NODE_ROLES", "").strip() or ROLE_WORKER
    return [role.strip() for role in raw.split(",")]


def links_to_app(environ: Mapping[str, str], roles: list[str] | None = None) -> bool:
    """Whether this node calls the app (``APP_URL``) instead of being added by its address.

    A node with the Plex database role is always added by its address.

    Args:
        environ: The environment, its ``FILE__`` values already read.
        roles: The roles the node serves (default ``NODE_ROLES``).
    """
    if not environ.get("APP_URL", "").strip():
        return False
    return ROLE_PLEX_DB not in (roles if roles is not None else named_roles(environ))


def _read(path: str) -> dict[str, Any] | None:
    """What ``node.json`` holds, every field of it, or None when there is no file.

    Raises:
        SystemExit: It can't be read, or isn't a node identity file.
    """
    # Regenerating would silently give the node a new id and key, and every app that added it would refuse it; so the
    # node stops, and says what deleting the file costs.
    rekeys = "Deleting it gives the node a new id and key, and every app that added it has to add it again."
    try:
        with open(path, encoding="utf-8") as handle:
            stored = json.load(handle)
    except FileNotFoundError:
        return None
    except OSError as exc:
        raise SystemExit(_unreadable(path, exc)) from exc
    except ValueError as exc:
        raise SystemExit(f"{path} isn't valid JSON; restore it from a backup and restart. {rekeys}") from exc
    if (
        not isinstance(stored, dict)
        or not isinstance(stored.get("id"), str)
        or not stored["id"].strip()
        or not isinstance(stored.get("key"), str)
    ):
        raise SystemExit(f"{path} isn't a node identity file; restore it from a backup and restart. {rekeys}")
    return stored


def _load_or_create(config_dir: str) -> dict[str, Any]:
    path = os.path.join(config_dir, IDENTITY_FILE)
    stored = _read(path)
    if stored is not None:
        # Whatever else it holds goes back with it at the next write.
        return {**stored, "announced": stored.get("announced") is True}
    data = {"id": uuid.uuid4().hex, "key": secrets.token_urlsafe(32), "announced": False}
    try:
        _write_private(path, data)
    except OSError as exc:
        raise SystemExit(
            f"Can't write {path} ({exc.strerror or type(exc).__name__}); make the config folder writable for "
            f"{node_user()} and restart."
        ) from exc
    return data


def _announce_key(key: str, config_dir: str) -> None:
    lines = [
        "This node made its key (shown once, now; it is kept in " + os.path.join(config_dir, IDENTITY_FILE) + "):",
        "",
        f"    {key}",
        "",
        "Paste it into Add node on the app's Nodes page, or set NODE_KEY to a key of your own.",
    ]
    width = max(len(line) for line in lines) + 2
    box = ["+" + "-" * width + "+", *(f"| {line.ljust(width - 2)} |" for line in lines), "+" + "-" * width + "+"]
    logger.bind(**{SECRET_EXTRA: True}).warning("\n" + "\n".join(box))


def _mark_announced(config_dir: str, stored: dict[str, Any]) -> None:
    path = os.path.join(config_dir, IDENTITY_FILE)
    try:
        _write_private(path, {**stored, "announced": True})
    except OSError as exc:
        # The key still works; it is only shown again at the next start.
        logger.warning("Couldn't note in {} that its key was shown ({}); it is shown again next start", path, exc)


def store_key(config_dir: str, key: str) -> None:
    """Keep ``key`` in node.json as this node's key from now on (an installer's ``NODE_KEY``), marked as shown.

    Args:
        config_dir: Where ``node.json`` lives.
        key: The key, checked like ``NODE_KEY``.

    Raises:
        SystemExit: The key fails :func:`check_key`, or node.json can't be read or written.
    """
    chosen = check_key(key.strip(), "NODE_KEY", min_length=MIN_KEY_LENGTH)
    stored = _load_or_create(config_dir)
    path = os.path.join(config_dir, IDENTITY_FILE)
    try:
        _write_private(path, {**stored, "key": chosen, "announced": True})
    except OSError as exc:
        raise SystemExit(f"Can't write {path} ({exc.strerror or type(exc).__name__}).") from exc


def stored_key(config_dir: str) -> str:
    """The key in node.json (made now when there is none yet), marked as shown: for an installer to print.

    Args:
        config_dir: Where ``node.json`` lives.

    Returns:
        The key.

    Raises:
        SystemExit: node.json can't be read or written.
    """
    stored = _load_or_create(config_dir)
    if not stored["announced"]:
        _mark_announced(config_dir, stored)
    return str(stored["key"])


@dataclass(frozen=True)
class Link:
    """What pairing gave a node that calls the app. ``code_hash`` names the code it was paired with, so the same one
    left in the node's settings isn't used again."""

    url: str
    key: str
    node_id: str
    code_hash: str

    def __repr__(self) -> str:
        return f"Link(url={self.url!r}, node_id={self.node_id!r})"


def load_link(config_dir: str) -> Link | None:
    """The link in node.json, or None when the node has none. Makes no file.

    Raises:
        SystemExit: node.json can't be read, or isn't a node identity file.
    """
    block = (_read(os.path.join(config_dir, IDENTITY_FILE)) or {}).get("app")
    if not isinstance(block, dict):
        return None
    values = {name: block.get(name) for name in ("url", "key", "node_id", "code_hash")}
    if not all(isinstance(value, str) for value in values.values()):
        return None
    link = Link(**values)  # type: ignore[arg-type]
    return link if sendable_key(link.key) and sendable_key(link.node_id) else None


def store_link(config_dir: str, link: Link) -> None:
    """Keep ``link`` in node.json, beside everything it holds.

    Raises:
        OSError: node.json can't be written.
        SystemExit: node.json can't be read.
    """
    stored = _load_or_create(config_dir)
    _write_private(os.path.join(config_dir, IDENTITY_FILE), {**stored, "app": asdict(link)})


def load_identity(config_dir: str | None = None, *, key: str | None = None, announce_key: bool = True) -> NodeIdentity:
    """Read (or create on first start) this node's identity.

    Args:
        config_dir: Where ``node.json`` lives (default :func:`~media_preview_generator.utils.get_config_dir`).
        key: An explicit key; wins over the environment and node.json.
        announce_key: False for a node that calls the app: nobody types its key, so it isn't shown.

    Returns:
        The identity.

    Raises:
        SystemExit: node.json can't be read or written, or the key isn't printable ASCII, is a docs example, or
            (from ``NODE_KEY``) is shorter than :data:`MIN_KEY_LENGTH`.
    """
    folder = config_dir or get_config_dir()
    stored = _load_or_create(folder)
    name = os.environ.get("NODE_NAME", "").strip() or socket.gethostname()
    if key is not None:
        chosen, source = check_key(key.strip(), "The node key"), "argument"
    elif os.environ.get("NODE_KEY", "").strip():
        chosen = check_key(os.environ["NODE_KEY"].strip(), "NODE_KEY", min_length=MIN_KEY_LENGTH)
        source = "NODE_KEY"
    elif os.environ.get("AGENT_TOKEN", "").strip():
        chosen, source = check_key(os.environ["AGENT_TOKEN"].strip(), "AGENT_TOKEN"), "AGENT_TOKEN"
        if len(chosen) < MIN_KEY_LENGTH:
            logger.warning(
                "AGENT_TOKEN is only {} characters, short enough to be guessed. Set NODE_KEY to a longer one "
                "(made with: {}) and paste it into the app's node too.",
                len(chosen),
                MAKE_A_KEY,
            )
    else:
        chosen, source = check_key(stored["key"], os.path.join(folder, IDENTITY_FILE) + "'s key"), IDENTITY_FILE
        # Not "when created": a node first started with NODE_KEY and later without it runs on this key from then on.
        if announce_key and not stored["announced"]:
            _announce_key(chosen, folder)
            _mark_announced(folder, stored)
    return NodeIdentity(id=stored["id"], name=name, key=chosen, key_source=source)
