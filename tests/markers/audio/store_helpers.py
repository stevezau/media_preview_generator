"""Writing what a season audio test needs into markers.db: a file's record and its fingerprints.

The video frame rate is a separate step (``store.set_frame_rate``): a file with none recorded was never read, which
the season step treats differently from a file read and found to have no rate.
"""

from __future__ import annotations

import os

import numpy as np

from media_preview_generator.markers.audio import fingerprint
from media_preview_generator.markers.models import FileIdentity
from media_preview_generator.markers.store import MarkerStore
from media_preview_generator.markers.store_rows import FileRecord
from tests.markers.audio.helpers import DUR


def on_disk_identity(path: str) -> tuple[int, int]:
    """The size and mtime the file has now."""
    stat = os.stat(path)
    return stat.st_size, stat.st_mtime_ns


def record(store: MarkerStore, path: str, *, season_key: str | None = None) -> FileRecord:
    """The file's record as it is on disk now: an episode of ``DUR`` milliseconds."""
    identity = FileIdentity(path, *on_disk_identity(path))
    return store.upsert_file(identity, duration_ms=DUR, season_key=season_key, is_movie=False)


def set_fingerprint(store: MarkerStore, rec: FileRecord, points: np.ndarray, *, window: str = "intro") -> None:
    """Cache ``points`` as the file's fingerprint for ``window``."""
    store.set_fingerprint(rec.id, size=rec.size, mtime_ns=rec.mtime_ns, window=window, start_s=0.0,
                          length_s=fingerprint.window_s(DUR), algorithm=1, points=points.tobytes())  # fmt: skip


def store_fingerprint(
    store: MarkerStore, path: str, points: np.ndarray, *, season_key: str | None = None
) -> FileRecord:
    """The file's record with ``points`` cached as its intro fingerprint."""
    rec = record(store, path, season_key=season_key)
    set_fingerprint(store, rec, points)
    return rec
