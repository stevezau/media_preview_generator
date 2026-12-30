"""Put a markers store into a state no single app call writes, for tests that start from it."""

from __future__ import annotations

from datetime import UTC, datetime

from media_preview_generator.marker_types import FileIdentity, Marker, MarkerType, Source
from media_preview_generator.markers.store import MarkerStore
from media_preview_generator.markers.store_evidence import DURATION_REMEASURE_VERSION

# A credit text version from before every entry of ``CREDITS_TEXT_CHANGES``: a redo reads its answers again, whatever
# they hold. The version before today's may have changed nothing.
OLDER_CREDITS_VERSION = 1


def lock_marker(store: MarkerStore, file_id: int, markers: tuple[Marker, ...]) -> None:
    """Lock a type's spans without recording a decision (the editor's ``save_user_markers`` records one too)."""
    with store._tx() as conn:
        store._write_lock(conn, file_id, markers, datetime.now(UTC).isoformat())


def set_detector_run(store: MarkerStore, file_id: int, source: Source, signature: str) -> None:
    """Record what a local detector's answer was based on, leaving the answer itself as it is."""
    with store._tx() as conn:
        conn.execute(
            "INSERT OR REPLACE INTO detector_runs (file_id, source, signature, run_at) VALUES (?,?,?,?)",
            (file_id, source.value, signature, datetime.now(UTC).isoformat()),
        )


def duration_remeasured(store: MarkerStore, file_id: int) -> bool:
    """Whether a stored length was measured again, under the current rule, for the file as it is."""
    stamp = store.duration_remeasure_stamp(file_id)
    return stamp is not None and stamp >= DURATION_REMEASURE_VERSION


def count_rows(store: MarkerStore, table: str) -> int:
    """How many rows a markers.db table holds."""
    with store._reading() as conn:
        return int(conn.execute(f"SELECT COUNT(*) FROM {table}").fetchone()[0])


T = MarkerType

INTRO = Marker(T.INTRO, 10_000, 40_000, ("chapters",))


def _published(store, server_id, item_id, path, *, markers=(INTRO,), kept=None, files=None):
    rec = store.upsert_file(FileIdentity(path, 1, 1), duration_ms=120_000, season_key=None, is_movie=False)
    store.set_publish_state(rec.id, server_id, item_id=item_id, markers=list(markers), status="written")
    store.set_item_publish_state(server_id, item_id, list(markers), "written", kept_types=kept, item_files=files)
