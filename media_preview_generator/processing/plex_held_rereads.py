"""Plex re-read requests waiting for Plex's maintenance window or for room in the queue, in a file a restart keeps."""

from __future__ import annotations

import json
import sqlite3
import threading
import time
from collections.abc import Iterator
from contextlib import contextmanager
from dataclasses import dataclass
from pathlib import Path
from typing import TYPE_CHECKING, cast

from loguru import logger

from ..servers.plex_scheduled_jobs import read_settings, should_hold
from ..utils import get_config_dir

if TYPE_CHECKING:
    from ..servers.plex import PlexServer

_DB_NAME = "plex_held_rereads.db"
_lock = threading.Lock()
_SCHEMA = (
    "CREATE TABLE IF NOT EXISTS held ("
    "server_id TEXT NOT NULL, canonical_path TEXT NOT NULL, payload TEXT NOT NULL, held_at REAL NOT NULL, "
    "PRIMARY KEY (server_id, canonical_path))"
)
# Held requests a flush leaves unsent so the notification queue keeps room for jobs that are publishing.
_QUEUE_HEADROOM = 32
# ValueError covers a stored entry that isn't JSON and a file name that isn't valid UTF-8, which sqlite can't store.
_LIST_ERRORS = (sqlite3.Error, OSError, ValueError)


@dataclass(frozen=True)
class HeldReread:
    """One re-read request waiting for its server's maintenance window, or for room in the queue."""

    server_id: str
    canonical_path: str
    item_id: str | None
    library_id: str | None
    held_at: float


@contextmanager
def _connect() -> Iterator[sqlite3.Connection]:
    """A connection to the held list in CONFIG_DIR, committed and closed on exit."""
    conn = sqlite3.connect(Path(get_config_dir()) / _DB_NAME, timeout=10)
    try:
        with conn:
            conn.execute(_SCHEMA)
            yield conn
    finally:
        conn.close()


def _from_row(server_id: str, canonical_path: str, payload: str, held_at: float) -> HeldReread:
    data = json.loads(payload)
    return HeldReread(
        server_id=server_id,
        canonical_path=canonical_path,
        item_id=data.get("item_id"),
        library_id=data.get("library_id"),
        held_at=held_at,
    )


def hold(server_id: str, canonical_path: str, *, item_id: str | None, library_id: str | None) -> None:
    """Remember a request to re-read ``canonical_path`` later, replacing any earlier one for it.

    A list that can't be written is logged: the preview itself is saved, and a later job asks Plex again.
    """
    payload = json.dumps({"item_id": item_id, "library_id": library_id})
    try:
        with _lock, _connect() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO held (server_id, canonical_path, payload, held_at) VALUES (?, ?, ?, ?)",
                (server_id, canonical_path, payload, time.time()),
            )
    except _LIST_ERRORS as exc:
        logger.warning("Couldn't save {!r} to show in Plex later: {}. The next job asks again.", canonical_path, exc)


def release(server_id: str, canonical_path: str) -> bool:
    """Forget a held request, if there is one. False when the list can't be written, so the request may still be in
    it."""
    try:
        with _lock, _connect() as conn:
            conn.execute("DELETE FROM held WHERE server_id = ? AND canonical_path = ?", (server_id, canonical_path))
    except _LIST_ERRORS as exc:
        logger.warning("Couldn't take {!r} off the list of previews waiting for Plex: {}", canonical_path, exc)
        return False
    return True


def entries(server_id: str | None = None) -> list[HeldReread]:
    """Held requests, for one server or all of them; an unreadable list counts as empty."""
    query = "SELECT server_id, canonical_path, payload, held_at FROM held"
    args: tuple[str, ...] = ()
    if server_id is not None:
        query += " WHERE server_id = ?"
        args = (server_id,)
    try:
        with _lock, _connect() as conn:
            rows = conn.execute(query, args).fetchall()
        return [_from_row(*row) for row in rows]
    except _LIST_ERRORS as exc:
        logger.warning(
            "Could not read {}: {}. Held Plex re-reads are forgotten; the next job asks again.", _DB_NAME, exc
        )
        return []


def is_held(server_id: str, canonical_path: str) -> bool:
    """Whether a request for this file is in the held list; an unreadable list says no."""
    try:
        with _lock, _connect() as conn:
            row = conn.execute(
                "SELECT 1 FROM held WHERE server_id = ? AND canonical_path = ?", (server_id, canonical_path)
            ).fetchone()
    except _LIST_ERRORS as exc:
        logger.debug("Could not read {}: {}", _DB_NAME, exc)
        return False
    return row is not None


def held_paths(server_id: str) -> set[str]:
    """The canonical paths with a held request on this server."""
    return {e.canonical_path for e in entries(server_id)}


def _enabled_plex_servers() -> dict[str, PlexServer]:
    from ..servers import ServerRegistry, ServerType
    from ..web.settings_manager import get_settings_manager

    registry = ServerRegistry.from_settings(list(get_settings_manager().get("media_servers") or []))
    servers: dict[str, PlexServer] = {}
    for config in registry.configs():
        server = registry.get(config.id)
        if config.enabled and config.type is ServerType.PLEX and server is not None:
            servers[config.id] = cast("PlexServer", server)
    return servers


def flush_held_rereads() -> None:
    """Re-read every Plex server's job settings, then send the held requests that are due. Runs on the scheduler.

    The settings are read even with nothing held, so the job log can say a preview is held without contacting Plex
    while publishing. A server that doesn't answer keeps its list: each request would fail and drop its file.
    """
    servers = _enabled_plex_servers()
    offline = {server_id for server_id, server in servers.items() if read_settings(server, fresh=True) is None}
    held = entries()
    for server_id in offline:
        waiting = sum(1 for entry in held if entry.server_id == server_id)
        if waiting:
            logger.info(
                "{} isn't answering; {} preview(s) keep waiting to show there", servers[server_id].name, waiting
            )
    _send_due([entry for entry in held if entry.server_id not in offline], servers)


def send_due_rereads(server_ids: set[str]) -> None:
    """Send these servers' held requests that are due. The queue's worker calls it each time the queue runs dry."""
    held = [entry for entry in entries() if entry.server_id in server_ids]
    if held:
        _send_due(held, _enabled_plex_servers())


def _send_due(held: list[HeldReread], servers: dict[str, PlexServer]) -> None:
    """Queue the held requests whose server's maintenance window is open, or that only waited for room in the queue.

    Requests for servers that are gone or disabled are dropped. At most as many requests as the queue has room for
    (minus some headroom) are sent, and files already queued are skipped; the rest wait for the next call.
    """
    from .plex_refresh import enqueue_plex_refresh, free_plex_refresh_slots, is_plex_refresh_queued

    slots = free_plex_refresh_slots() - _QUEUE_HEADROOM
    ready: dict[str, list[HeldReread]] = {}
    must_wait: dict[tuple[str, str | None], bool] = {}
    for entry in held:
        server = servers.get(entry.server_id)
        if server is None:
            release(entry.server_id, entry.canonical_path)
            continue
        library = (entry.server_id, entry.library_id)
        if library not in must_wait:
            must_wait[library] = should_hold(server, entry.library_id)
        if not must_wait[library] and not is_plex_refresh_queued(entry.server_id, entry.canonical_path):
            ready.setdefault(entry.server_id, []).append(entry)
    for server_id, due in ready.items():
        server = servers[server_id]
        due = due[: max(slots, 0)]
        if not due:
            continue
        logger.info("Asking {} to show {} waiting preview(s)", server.name, len(due))
        for entry in due:
            enqueue_plex_refresh(
                server,
                entry.canonical_path,
                entry.item_id,
                library_id=entry.library_id,
            )
        slots -= len(due)
