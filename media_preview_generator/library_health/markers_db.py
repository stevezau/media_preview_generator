"""Read-only access to markers.db for the health check."""

from __future__ import annotations

import json
import os
import sqlite3
import unicodedata

from loguru import logger

from ..markers.decide_model import DecisionStatus
from ..markers.decision_rules import Rule
from ..markers.settings import GlobalMarkersSettings
from ..markers.versions import older_answer_paths
from ..sqlite_maintenance import open_readonly
from ..utils import get_config_dir
from .models import Feature

# One row for the lot: each row costs a turn of the GIL, so a row per file crawls while jobs run.
_NOTHING_FOUND_SQL = (
    "SELECT json_group_array(json_array(f.canonical_path, d.type)) FROM files f JOIN decisions d ON d.file_id = f.id "
    "WHERE d.type IN ('intro','credits') AND d.status IN ('no_evidence','needs_review')"
)

# The two ways a server's own marker is on record: held back from a publish, or left undecided because of it.
_KEPT_ITEMS_SQL = (
    "SELECT json_group_array(json_array(item_id, type)) FROM ("
    "SELECT item_id, type FROM item_kept_types WHERE server_id = :server "
    "UNION SELECT p.item_id, d.type FROM publish_state p JOIN decisions d ON d.file_id = p.file_id "
    "WHERE p.server_id = :server AND p.item_id IS NOT NULL AND d.status = :disabled AND d.rule = :kept_own"
    ") WHERE type IN ('intro','credits')"
)
_KEPT_OWN = {"disabled": DecisionStatus.DISABLED.value, "kept_own": Rule.KEPT_OWN.value}


class MarkersDbError(Exception):
    """markers.db is there but can't be read. The text is fit to show on the page."""


def nfc_path(path: str) -> str:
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
        ``nfc_path`` of the canonical path -> the INTRO and/or CREDITS features with a no_evidence/needs_review
        decision. Empty when there is no file: no Intro & Credits job has run yet.

    Raises:
        MarkersDbError: The file is there but can't be read. Without its answers every file already searched would
            count as to do.
    """
    if not os.path.isfile(db_path):
        logger.debug("markers.db not found at {}; no 'nothing found' counts", db_path)
        return {}
    found: dict[str, set[Feature]] = {}
    try:
        # Read-only, so the health check can never write to or lock-upgrade the live markers database.
        conn = open_readonly(db_path)
        try:
            (rows,) = conn.execute(_NOTHING_FOUND_SQL).fetchone()
            for path, kind in json.loads(rows):
                found.setdefault(nfc_path(path), set()).add(Feature(kind))
        finally:
            conn.close()
    except sqlite3.Error as exc:
        logger.warning("Library Health: couldn't read the Intro & Credits results in {}: {}", db_path, exc)
        raise MarkersDbError(f"Couldn't read the Intro & Credits results: {exc}") from exc
    return found


def older_answers(db_path: str, settings: GlobalMarkersSettings) -> dict[Feature, frozenset[str]]:
    """Files whose intro/credits answer an earlier version made, from a detector these settings run.

    Args:
        db_path: Path to markers.db.
        settings: The Intro & Credits settings.

    Returns:
        The INTRO and/or CREDITS feature -> ``nfc_path`` of each canonical path. Empty when there is no file.

    Raises:
        MarkersDbError: The file is there but can't be read.
    """
    if not os.path.isfile(db_path):
        return {}
    older = older_answer_paths(db_path, settings)
    if older is None:
        raise MarkersDbError(f"Couldn't read the Intro & Credits results in {db_path}")
    return {Feature(mtype.value): frozenset(map(nfc_path, paths)) for mtype, paths in older.items()}


def kept_items(db_path: str, server_id: str) -> dict[Feature, frozenset[str]]:
    """The server items a job last left showing the server's own intro or credits marker instead of ours.

    Rows stay when the server is set back to restore, so the caller asks only for a server set to keep its own.

    Args:
        db_path: Path to markers.db.
        server_id: The server.

    Returns:
        The INTRO and/or CREDITS feature -> item ids. Empty when there is no file.

    Raises:
        MarkersDbError: The file is there but can't be read.
    """
    if not os.path.isfile(db_path):
        return {}
    kept: dict[Feature, set[str]] = {}
    try:
        conn = open_readonly(db_path)
        try:
            (rows,) = conn.execute(_KEPT_ITEMS_SQL, {**_KEPT_OWN, "server": server_id}).fetchone()
        finally:
            conn.close()
    except sqlite3.Error as exc:
        raise MarkersDbError(f"Couldn't read the Intro & Credits results in {db_path}: {exc}") from exc
    for item_id, kind in json.loads(rows):
        kept.setdefault(Feature(kind), set()).add(item_id)
    return {feature: frozenset(item_ids) for feature, item_ids in kept.items()}
