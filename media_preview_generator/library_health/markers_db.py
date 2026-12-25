"""Read-only access to markers.db for the health check."""

from __future__ import annotations

import os
import sqlite3
import unicodedata
import urllib.parse

from loguru import logger

from ..utils import get_config_dir
from .models import Feature

_NOTHING_FOUND_SQL = (
    "SELECT f.canonical_path, d.type FROM files f JOIN decisions d ON d.file_id = f.id "
    "WHERE d.type IN ('intro','credits') AND d.status IN ('no_evidence','needs_review')"
)


class MarkersDbError(Exception):
    """markers.db is there but can't be read. The text is fit to show on the page."""


def path_key(path: str) -> str:
    """The form a path is matched in: a name with accents can be stored composed (NFC) or decomposed (NFD)."""
    return unicodedata.normalize("NFC", path)


def markers_db_path() -> str:
    """Where the live app keeps markers.db (same rule as ``get_marker_store``)."""
    from ..markers.store import markers_db_file

    return markers_db_file(get_config_dir())


def nothing_found(db_path: str) -> dict[str, set[Feature]]:
    """Files whose intro/credits search ended with no marker.

    Args:
        db_path: Path to markers.db.

    Returns:
        ``path_key`` of the canonical path -> the INTRO and/or CREDITS features with a no_evidence/needs_review decision.
        Empty when there is no file: no Intro & Credits job has run yet.

    Raises:
        MarkersDbError: The file is there but can't be read. Without its answers every file already searched would
            count as to do.
    """
    if not os.path.isfile(db_path):
        logger.debug("markers.db not found at {}; no 'nothing found' counts", db_path)
        return {}
    found: dict[str, set[Feature]] = {}
    try:
        # mode=ro so the health check can never write to or lock-upgrade the live markers database
        conn = sqlite3.connect(f"file:{urllib.parse.quote(os.path.abspath(db_path))}?mode=ro", uri=True, timeout=5)
        try:
            for path, kind in conn.execute(_NOTHING_FOUND_SQL):
                found.setdefault(path_key(path), set()).add(Feature(kind))
        finally:
            conn.close()
    except sqlite3.Error as exc:
        logger.warning("Library Health: couldn't read the Intro & Credits results in {}: {}", db_path, exc)
        raise MarkersDbError(f"Couldn't read the Intro & Credits results: {exc}") from exc
    return found
