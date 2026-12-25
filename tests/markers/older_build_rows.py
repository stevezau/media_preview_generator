"""Store rows as older builds left them: edits no store method makes, kept in one place for the schema to move under."""

from __future__ import annotations

import sqlite3
from pathlib import Path
from unittest.mock import patch

from media_preview_generator.markers.store import DURATION_REMEASURED, MarkerStore


def forget_frame_rates(db_path: Path) -> None:
    """Files probed before frame rates were kept."""
    with sqlite3.connect(db_path) as conn:
        conn.execute("DELETE FROM frame_rates")


def forget_item_state(store: MarkerStore, item_id: str) -> None:
    """An item a run wrote markers around but kept no record of."""
    with store._tx() as conn:
        conn.execute("DELETE FROM item_publish_state WHERE item_id=?", (item_id,))


def probed_at(store: MarkerStore, file_id: int, when: str) -> None:
    """When the file's chapters were read."""
    with store._tx() as conn:
        conn.execute("UPDATE evidence SET fetched_at=? WHERE file_id=? AND source='chapters'", (when, file_id))


def stamp_v1(store: MarkerStore, file_id: int) -> None:
    """The stamp the first remeasure rule left."""
    with patch("media_preview_generator.markers.store.DURATION_REMEASURE_VERSION", 1):
        store.mark_duration_remeasured(file_id)


def unstamp(store: MarkerStore, file_id: int) -> None:
    """A file stored by a build from before the stamp existed (and before the first rule shipped)."""
    with store._tx() as conn:
        conn.execute("DELETE FROM evidence_versions WHERE file_id=? AND origin=?", (file_id, DURATION_REMEASURED))
    probed_at(store, file_id, "2026-01-01T00:00:00+00:00")
