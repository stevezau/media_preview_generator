"""Markers, payloads and fixtures shared by the Plex database publisher tests."""

from __future__ import annotations

import contextlib
import json
import sqlite3
import threading
from unittest.mock import patch

import pytest

from media_preview_generator.markers.models import Marker, MarkerType
from media_preview_generator.plex_db import locks
from media_preview_generator.plex_db.database import LocalPlexDb
from tests.markers.plex_db_fixture import (
    DUR,
    NATIVE_CREDITS,
    NATIVE_INTROS,
)

T = MarkerType


INTRO = Marker(T.INTRO, 11_000, 37_000, ("chapters",))


CREDITS_FINAL = Marker(T.CREDITS, 1_299_000, DUR, ("chapters",))


CREDITS_NONFINAL = Marker(T.CREDITS, 1_200_000, 1_250_000, ("theintrodb", "skipdb"))


def _plex_json(d: dict) -> str:
    # Plex stores compact JSON; the capability sample's LIKE '%"pv:intros":"{%' only matches that form.
    return json.dumps(d, separators=(",", ":"))


BOTH_NATIVE = _plex_json({"pv:credits": NATIVE_CREDITS, "pv:intros": NATIVE_INTROS, "url": "z"})


INTROS_V6_VALUE = NATIVE_INTROS.replace('"version":5', '"version":6')


INTROS_V6 = _plex_json({"pv:intros": INTROS_V6_VALUE})


# What we store for INTRO / CREDITS_FINAL (credits start = served - 2000 ms).
INTRO_PAYLOAD = (
    '{"MediaPartMarkersArray":{"attributeName":"intros","version":5,'
    '"MediaPartMarker":[{"startTimeOffset":11000,"endTimeOffset":37000}]}}'
)


CREDITS_FINAL_PAYLOAD = (
    '{"MediaPartMarkersArray":{"attributeName":"credits","version":4,'
    '"MediaPartMarker":[{"startTimeOffset":1297000,"endTimeOffset":1320000,"final":true}]}}'
)


@pytest.fixture(autouse=True)
def short_wait_slice(monkeypatch):
    """Lock waits poll every 50 ms, not 1 s: a timeout or cancel is noticed that much sooner, so tests can wait less."""
    monkeypatch.setattr(locks, "WAIT_SLICE_S", 0.05)


@contextlib.contextmanager
def _committed_once_the_publisher_asks_for_the_lock(locker: sqlite3.Connection):
    """Commit ``locker``'s open write (another program holding Plex's write lock) as soon as the publisher asks for
    that lock (``LocalPlexDb.begin_write``): after the publisher's read before the lock, and before it holds the lock,
    however slow the machine. A timer let a slow start read after the commit, so the lock was never waited for."""
    asked = threading.Event()
    begin_write = LocalPlexDb.begin_write

    def asking(conn, deadline):
        asked.set()
        begin_write(conn, deadline)

    def commit():
        asked.wait()
        locker.execute("COMMIT")
        locker.close()

    committer = threading.Thread(target=commit, daemon=True)
    with patch.object(LocalPlexDb, "begin_write", staticmethod(asking)):
        committer.start()
        try:
            yield
        finally:
            asked.set()  # a publisher that never asked: the other program's write still lands
            committer.join(timeout=30)
