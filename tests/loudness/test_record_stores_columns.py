"""Every record store names the columns it writes, so a column a later release adds doesn't stop this build's writes."""

from __future__ import annotations

import sqlite3

import pytest

from media_preview_generator.loudness import silent, undecodable
from media_preview_generator.voice import written
from tests.loudness.conftest import record_at

STORES = {
    "measured_streams_by_server": lambda path: record_at(1, "plex1", "h1", 1, "aac", path, fingerprint="f"),
    "silent_streams": lambda path: silent.record("h1", 1, "aac", path),
    "undecodable_streams": lambda path: undecodable.record("h1", 1, "aac", "no decoder", "ffmpeg 8", path),
    "written_by_server": lambda path: written.record("plex1", "h1", "a" * 64, path),
}


@pytest.mark.parametrize("table", STORES)
def test_a_record_is_written_into_a_table_with_a_newer_column(tmp_path, table):
    path = str(tmp_path / "records.db")
    record = STORES[table]
    assert record(path) is True
    with sqlite3.connect(path) as conn:
        conn.execute(f"ALTER TABLE {table} ADD COLUMN added_later TEXT")

    assert record(path) is True
