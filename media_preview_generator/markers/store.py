"""SQLite store for Intro & Credits.

Writes go through one connection under the store's lock, several statements in a ``BEGIN IMMEDIATE`` transaction.
Reads run on pooled read-only connections and, with WAL, wait for neither the lock nor a writer. Only a thread inside
its own transaction reads on the writing connection, so it sees what it has written.
"""

from __future__ import annotations

import hashlib
import json
import os
import sqlite3
import threading
from collections.abc import Iterable

from ..marker_types import Marker
from ..utils import get_config_dir
from .store_audio import AudioMixin
from .store_decisions import DecisionsMixin
from .store_evidence import EvidenceMixin
from .store_files import FilesMixin
from .store_publish import PublishMixin
from .store_schema import MarkerStoreUnavailable, apply_pending_restore, upgrade_copy
from .store_share import ShareMixin


class MarkerStore(FilesMixin, EvidenceMixin, ShareMixin, DecisionsMixin, PublishMixin, AudioMixin):
    """Thread-safe access to ``markers.db``.

    Attributes:
        data_generation: Moves on every committed write to a table a check's reads come from (``_READ_TABLES``). A
            value cached while it was at N is out of date once it isn't N.
        season_generation: Moves with ``data_generation``, except for a write of a server's marker answer alone, which
            nothing a job keeps of a season (``season_cache.SeasonResults``) is read from. About one done file in
            thirty has its Plex markers read again, and each would otherwise end every season's kept reads.
    """

    @staticmethod
    def markers_hash(markers: Iterable[Marker]) -> str:
        """Stable hash of what a server should show (type + times only)."""
        payload = sorted((m.type.value, m.start_ms, m.end_ms) for m in markers)
        return hashlib.sha1(json.dumps(payload).encode(), usedforsecurity=False).hexdigest()


_store: MarkerStore | None = None
_store_lock = threading.Lock()


def markers_db_file(config_dir: str) -> str:
    """The ``markers.db`` inside ``config_dir``."""
    return os.path.join(config_dir, "markers.db")


def get_marker_store() -> MarkerStore:
    """Process-wide store at ``<CONFIG_DIR>/markers.db``.

    Raises:
        MarkerStoreUnavailable: The database was made by a newer version, or is damaged.
    """
    global _store
    with _store_lock:
        if _store is None:
            db_path = markers_db_file(get_config_dir())
            apply_pending_restore(db_path)
            try:
                _store = MarkerStore(db_path)
            except sqlite3.DatabaseError as exc:
                # Only these two say the file itself is bad; a lock or a full disk passes.
                if not getattr(exc, "sqlite_errorname", "").startswith(("SQLITE_CORRUPT", "SQLITE_NOTADB")):
                    raise
                copy = upgrade_copy(db_path)
                hint = f" {os.path.basename(copy)} is the copy made before an upgrade." if copy else ""
                raise MarkerStoreUnavailable(
                    f"markers.db is damaged ({exc}). Stop the app and put a backup back as markers.db.{hint}"
                ) from exc
        return _store


def reset_marker_store() -> None:
    """Close and forget the singleton (tests)."""
    global _store
    with _store_lock:
        if _store is not None:
            _store.close()
        _store = None
