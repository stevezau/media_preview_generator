"""Store rows as older builds left them: edits no store method makes, kept in one place for the schema to move under."""

from __future__ import annotations

import sqlite3
from pathlib import Path

from media_preview_generator.markers.store import MarkerStore
from media_preview_generator.markers.store_evidence import DURATION_REMEASURED


def forget_frame_rates(db_path: Path) -> None:
    """Files probed before frame rates were kept."""
    with sqlite3.connect(db_path) as conn:
        conn.execute("DELETE FROM frame_rates")


def forget_item_state(store: MarkerStore, item_id: str) -> None:
    """An item a run wrote markers around but kept no record of."""
    with store._tx() as conn:
        conn.execute("DELETE FROM item_publish_state WHERE item_id=?", (item_id,))


def unstamp(store: MarkerStore, file_id: int) -> None:
    """A file stored by a build from before the stamp existed."""
    with store._tx() as conn:
        conn.execute("DELETE FROM evidence_versions WHERE file_id=? AND origin=?", (file_id, DURATION_REMEASURED))
