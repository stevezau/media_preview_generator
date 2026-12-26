"""The one rule for Plex's optimized copies, in SQL and in Python."""

import sqlite3

import pytest

from media_preview_generator.plex_versions import is_optimized_copy, not_optimized_copy_sql

CASES = {
    "optimized": (42, "/data/tv/Plex Versions/Optimized for TV/e.mp4", True),
    "optimized-windows-path": (42, "D:\\tv\\Plex Versions\\Optimized for TV\\e.mp4", True),
    "marked-outside-the-folder": (42, "/data/tv/e - 4K.mkv", False),
    "folder-without-the-mark": (None, "/data/tv/Plex Versions/e.mp4", False),
    "mark-zero": (0, "/data/tv/Plex Versions/e.mp4", False),
    "name-inside-a-folder-name": (42, "/data/tv/My Plex Versions Backup/e.mkv", False),
    "other-case": (42, "/data/tv/plex versions/e.mp4", False),
    "no-path": (42, None, False),
}


@pytest.mark.parametrize(("proxy_type", "file", "optimized"), CASES.values(), ids=CASES)
def test_sql_and_python_tell_an_optimized_copy_alike(proxy_type, file, optimized):
    conn = sqlite3.connect(":memory:")
    conn.execute("CREATE TABLE i (proxy_type INTEGER, file TEXT)")
    conn.execute("INSERT INTO i VALUES (?, ?)", (proxy_type, file))

    kept = conn.execute(f"SELECT COUNT(*) FROM i mi JOIN i mp ON mp.rowid = mi.rowid WHERE {not_optimized_copy_sql()}")

    assert kept.fetchone()[0] == (0 if optimized else 1)
    assert is_optimized_copy(proxy_type, file) is optimized
