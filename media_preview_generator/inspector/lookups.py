"""How the Inspector asks media servers about one file.

Each server is asked on a thread of a small shared pool, and all of them together are waited for once. A server that
doesn't answer costs only its own row, and rests before it is asked again.
"""

from __future__ import annotations

import os
import threading
import time
import unicodedata
from collections.abc import Callable
from concurrent.futures import Future, ThreadPoolExecutor, wait
from dataclasses import dataclass, field
from enum import Enum
from typing import Any

from loguru import logger

from ..rating_key import bare_rating_key
from ..servers.base import ServerConfig
from ..servers.ownership import OwnershipMatch
from ..servers.path_mapping import apply_path_mappings
from ..utils import log_failure

Owner = tuple[ServerConfig, Any, list[OwnershipMatch]]

# The longest a page waits for its servers, all of them together (Plex previews: the item, then its parts).
LOOKUP_TIMEOUT_S = 8.0
# Lookups in flight at once across every page. A server that doesn't answer holds a thread until its own request
# timeout; the page has stopped waiting long before.
_POOL = ThreadPoolExecutor(max_workers=8, thread_name_prefix="inspector-lookup")
# How long a server that didn't answer in time isn't asked again (its rows say it couldn't be reached). It rests for
# longer while a lookup that timed out still holds a thread, so one hung server can't fill the pool and make healthy
# servers' lookups queue past their own deadline.
REST_S = 30.0


class NoAnswer(Enum):
    """Why a server gave no row."""

    RESTING = "resting"
    TIMED_OUT = "timed_out"
    FAILED = "failed"


@dataclass
class _Silence:
    """A server that didn't answer in time: when its rest ends, and its timed-out lookups that may still be running."""

    until: float = 0.0
    running: list[Future[dict]] = field(default_factory=list)


_silent: dict[str, _Silence] = {}
_silent_lock = threading.Lock()


def is_resting(server_id: str) -> bool:
    """Whether a server isn't to be asked now, because it didn't answer in time a moment ago."""
    with _silent_lock:
        silence = _silent.get(server_id)
        if silence is None:
            return False
        silence.running = [lookup for lookup in silence.running if not lookup.done()]
        if silence.running or time.monotonic() < silence.until:
            return True
        del _silent[server_id]
        return False


def _give_up_on(server_id: str, lookup: Future[dict]) -> None:
    """Rest the server of a lookup that ran past the deadline.

    One that never started waited for a thread, not for its server, so it says nothing about that server.
    """
    if lookup.cancel():
        return
    with _silent_lock:
        silence = _silent.setdefault(server_id, _Silence())
        silence.until = time.monotonic() + REST_S
        silence.running.append(lookup)


def _answered(server_id: str) -> None:
    """End a server's rest: it answered another page's lookup. Its timed-out lookups still count."""
    with _silent_lock:
        silence = _silent.get(server_id)
        if silence is not None:
            silence.until = 0.0


def ask_each(
    owners: list[Owner],
    ask: Callable[[ServerConfig, Any, list[OwnershipMatch]], dict],
    *,
    no_answer: Callable[[ServerConfig, NoAnswer], dict],
    what: str,
    needs_server: Callable[[ServerConfig], bool] = lambda cfg: True,
    timeout_s: float = LOOKUP_TIMEOUT_S,
) -> list[dict]:
    """One row per owning server, in the owners' order.

    Args:
        owners: ``owning_servers(path, registry)``.
        ask: Builds a server's row; called as ``ask(cfg, server, matches)``.
        no_answer: The row of a server that is resting, didn't answer in time, or whose ``ask`` raised.
        what: What is looked up, for the log.
        needs_server: Whether ``ask`` sends this server a request. A row that needs none is built on the calling
            thread, so it never waits behind another server's lookups.
        timeout_s: The longest to wait for all the servers together.

    Returns:
        The rows.
    """
    lookups = [
        _POOL.submit(ask, cfg, server, matches) if needs_server(cfg) and not is_resting(cfg.id) else None
        for cfg, server, matches in owners
    ]
    # One deadline for all of them: each server has a thread of its own, so N slow servers cost timeout_s, not N times
    # it.
    deadline = time.monotonic() + timeout_s
    rows: list[dict] = []
    for (cfg, server, matches), lookup in zip(owners, lookups, strict=True):
        if lookup is None and needs_server(cfg):
            rows.append(no_answer(cfg, NoAnswer.RESTING))
            continue
        if lookup is not None and not wait([lookup], timeout=max(0.0, deadline - time.monotonic())).done:
            _give_up_on(cfg.id, lookup)
            logger.debug("Inspector: {} lookup on {} took longer than {:.0f} s", what, cfg.name, timeout_s)
            rows.append(no_answer(cfg, NoAnswer.TIMED_OUT))
            continue
        try:
            row = lookup.result() if lookup is not None else ask(cfg, server, matches)
        except Exception as exc:
            log_failure("DEBUG", f"Inspector: {what} lookup on {cfg.name} failed", exc)
            rows.append(no_answer(cfg, NoAnswer.FAILED))
            continue
        if lookup is not None:
            _answered(cfg.id)
        rows.append(row)
    return rows


def find_item_id(server: Any, path: str, matches: list[OwnershipMatch]) -> str:
    """A server's id of the item that holds ``path``, looked for in the libraries that own it; "" when it has none.

    Raises:
        ItemLookupError: The server couldn't be asked; ``ask_each`` turns that into its "couldn't reach" row.
    """
    return str(server.find_item_id(path, library_ids=[m.library_id for m in matches]) or "")


class PlexFileError(LookupError):
    """Plex has no item or part that is exactly this file; the message says which, for the page."""


@dataclass(frozen=True)
class PlexFile:
    """One file as Plex lists it."""

    item_id: str
    parts: list[tuple[Any, Any]]  # each matching Part element with its Media element


def _comparable(path: str) -> str:
    return unicodedata.normalize("NFC", os.path.normpath(path.replace("\\", "/")))


def plex_file(
    cfg: ServerConfig, server: Any, path: str, matches: list[OwnershipMatch], item_id: str | None
) -> PlexFile:
    """The Plex item that holds ``path``, and its parts whose file is exactly ``path``.

    Args:
        cfg: The Plex server's config.
        server: Its live client.
        path: The file's local path.
        matches: The server's libraries holding the file.
        item_id: The item's id when the page's preview lookup already found it.

    Returns:
        The item's rating key and the matching parts, never none.

    Raises:
        PlexFileError: Plex doesn't list the file, or no part of the item is exactly this file.
    """
    # Only a rating key can form the metadata URL, including when the lookup gave the item's API path.
    key = bare_rating_key(str(item_id or find_item_id(server, path, matches)).rstrip("/"))
    if key is None:
        raise PlexFileError("Plex doesn't list this file yet.")
    metadata = server.query(f"/library/metadata/{key}")
    items = [item for item in metadata.findall("Video") if item.get("ratingKey") == key]
    if len(items) != 1:
        raise PlexFileError("Plex returned no single item for this file.")
    parts = [
        (media, part)
        for media in items[0].findall("Media")
        for part in media.findall("Part")
        if part.get("file")
        and any(
            _comparable(local) == _comparable(path)
            for local in apply_path_mappings(part.get("file"), cfg.path_mappings or [])
        )
    ]
    if not parts:
        raise PlexFileError("Plex did not return an exact matching file part.")
    return PlexFile(key, parts)


def part_file_name(part: Any) -> str:
    """The file name of a Plex part, whichever way its server writes paths."""
    return (part.get("file") or "").replace("\\", "/").rsplit("/", 1)[-1]
