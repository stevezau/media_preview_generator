"""Who this node is: a stable id, a display name, and the key the app must send.

``<CONFIG_DIR>/node.json`` holds ``{"id", "key", "announced"}``, written with mode 0600. The id never changes, so the
app can tell this node from another one answering at the same address. The key the node expects is, in order: the one
passed in, ``NODE_KEY``, ``AGENT_TOKEN`` (what a Plex helper was set up with), else the generated one in node.json,
shown once in the console the first time it is the one in use (``announced`` records that it was).
"""

from __future__ import annotations

import json
import os
import secrets
import socket
import sys
import uuid
from dataclasses import dataclass
from typing import Any

from loguru import logger

from ...utils import atomic_json_save
from ...wrong_key_limit import WrongKeyLimit
from ..protocol import KEY_MAX_LEN, sendable_key
from .nodelog import SECRET_EXTRA

IDENTITY_FILE = "node.json"
# The examples in the docs and compose files once carried keys with this in them; a key copied from there is public.
PLACEHOLDER_MARK = "change-me"
# A key set with NODE_KEY is new, so it must be long enough not to be guessed. A Plex helper's AGENT_TOKEN predates the
# rule: it keeps working whatever its length (with a warning), so an upgrade never locks the app out.
MIN_KEY_LENGTH = 16
MAKE_A_KEY = "openssl rand -hex 24"
_WRONG_KEYS_EXTENSION = "mpg_node_wrong_keys"
_HELD_BACK = (
    "Too many wrong keys came from {}, so this node asks everything there to wait, even with the right key. "
    "Something there has an old key: give it the right one, or stop it."
)


def wrong_key_limit(app: Any) -> WrongKeyLimit:
    """The node app's one :class:`WrongKeyLimit`, shared by the node routes' guard and the Plex database role's."""
    return app.extensions.setdefault(_WRONG_KEYS_EXTENSION, WrongKeyLimit(held_back=_HELD_BACK))


def key_accepted(authorization: str, key: bytes, wrong_keys: WrongKeyLimit, caller: str) -> bool:
    """Whether a request carries the node's key; one that doesn't is counted against its caller.

    Args:
        authorization: The request's ``Authorization`` header ("" without one).
        key: The node's key, UTF-8 encoded.
        wrong_keys: The node app's limit (:func:`wrong_key_limit`).
        caller: The caller's address as the server saw it.
    """
    offered = authorization[7:].strip() if authorization.startswith("Bearer ") else ""
    # Compared as BYTES: werkzeug decodes headers as latin-1, and compare_digest raises TypeError on a str holding
    # anything above U+007F, so a stray non-ASCII byte would 500 on the auth path instead of 401.
    ok = bool(offered) and secrets.compare_digest(offered.encode("utf-8", "surrogateescape"), key)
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
    key_generated: bool

    def __repr__(self) -> str:
        return f"NodeIdentity(id={self.id!r}, name={self.name!r}, key_source={self.key_source!r})"


def default_config_dir() -> str:
    """``CONFIG_DIR``, or ``/config`` (the image's volume)."""
    return os.environ.get("CONFIG_DIR", "").strip() or "/config"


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


def _load_or_create(config_dir: str) -> tuple[dict[str, Any], bool]:
    path = os.path.join(config_dir, IDENTITY_FILE)
    # Regenerating would silently give the node a new id and key, and every app that added it would refuse it; so the
    # node stops, and says what deleting the file costs.
    rekeys = "Deleting it gives the node a new id and key, and every app that added it has to add it again."
    try:
        with open(path, encoding="utf-8") as handle:
            stored = json.load(handle)
    except FileNotFoundError:
        stored = None
    except OSError as exc:
        raise SystemExit(_unreadable(path, exc)) from exc
    except ValueError as exc:
        raise SystemExit(f"{path} isn't valid JSON; restore it from a backup and restart. {rekeys}") from exc
    if stored is not None:
        if (
            not isinstance(stored, dict)
            or not isinstance(stored.get("id"), str)
            or not stored["id"].strip()
            or not isinstance(stored.get("key"), str)
        ):
            raise SystemExit(f"{path} isn't a node identity file; restore it from a backup and restart. {rekeys}")
        return {"id": stored["id"], "key": stored["key"], "announced": stored.get("announced") is True}, False
    data = {"id": uuid.uuid4().hex, "key": secrets.token_urlsafe(32), "announced": False}
    try:
        _write_private(path, data)
    except OSError as exc:
        raise SystemExit(
            f"Can't write {path} ({exc.strerror or type(exc).__name__}); make the config folder writable for "
            f"{node_user()} and restart."
        ) from exc
    return data, True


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
    stored, _created = _load_or_create(config_dir)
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
    stored, _created = _load_or_create(config_dir)
    if not stored["announced"]:
        _mark_announced(config_dir, stored)
    return str(stored["key"])


def load_identity(config_dir: str | None = None, *, key: str | None = None) -> NodeIdentity:
    """Read (or create on first start) this node's identity.

    Args:
        config_dir: Where ``node.json`` lives (default :func:`default_config_dir`).
        key: An explicit key; wins over the environment and node.json.

    Returns:
        The identity.

    Raises:
        SystemExit: node.json can't be read or written, or the key isn't printable ASCII, is a docs example, or
            (from ``NODE_KEY``) is shorter than :data:`MIN_KEY_LENGTH`.
    """
    folder = config_dir or default_config_dir()
    stored, created = _load_or_create(folder)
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
        if not stored["announced"]:
            _announce_key(chosen, folder)
            _mark_announced(folder, stored)
    return NodeIdentity(
        id=stored["id"], name=name, key=chosen, key_source=source, key_generated=created and source == IDENTITY_FILE
    )
