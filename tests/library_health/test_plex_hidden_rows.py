"""The health queries leave out what Plex has trashed, and the copies Plex made itself (Optimised versions)."""

from __future__ import annotations

import sqlite3

import pytest

from tests.helpers.plex_rows import read_rows

from .plex_fixture import build_plex_db

_SHORT, _LONG = 100, 900


def _two_versions(path) -> None:
    """A movie (item 1) with two versions (media and part 1 and 2), one chapter, the second version the longer."""
    build_plex_db(
        path,
        [
            {
                "section": 1,
                "type": 1,
                "title": "A",
                "parts": [{"file": "/m/a.mkv"}],
                "more_versions": [[{"file": "/m/a - 4k.mkv"}]],
                "duration": _SHORT,
                "chapters": [(0, "")],
            }
        ],
    )
    conn = sqlite3.connect(path)
    with conn:
        conn.execute("UPDATE media_items SET duration = ? WHERE id = 2", (_LONG,))
    conn.close()


def _rows(path, hide: str | None) -> dict:
    _two_versions(path)
    conn = sqlite3.connect(path)
    try:
        if hide is not None:
            conn.executescript(hide)
        return read_rows(conn, [1], want_markers=False, want_chapters=True)
    finally:
        conn.close()


def _part_ids(rows: dict) -> list[int]:
    return [row[3] for row in rows["parts"]]


def test_both_versions_count_when_nothing_is_hidden(tmp_path):
    rows = _rows(tmp_path / "plex.db", None)

    assert _part_ids(rows) == [1, 2]
    assert [row[0] for row in rows["chapters"]] == [1]
    assert [row[0] for row in rows["chapter_versions"]] == [1]
    assert rows["durations"] == [[1, _LONG]]


def test_a_trashed_title_is_not_counted(tmp_path):
    rows = _rows(tmp_path / "plex.db", "UPDATE metadata_items SET deleted_at = 1 WHERE id = 1")

    assert (_part_ids(rows), rows["chapters"], rows["chapter_versions"]) == ([], [], [])


@pytest.mark.parametrize(
    "hide",
    [
        "UPDATE media_items SET deleted_at = 1 WHERE id = 2",
        "UPDATE media_items SET proxy_type = 42 WHERE id = 2; "
        "UPDATE media_parts SET file = '/movies/Plex Versions/Optimized for TV/a.mp4' WHERE id = 2",
    ],
    ids=["trashed", "optimised"],
)
def test_a_hidden_version_is_not_counted_and_leaves_a_single_version_title(tmp_path, hide):
    rows = _rows(tmp_path / "plex.db", hide)

    assert _part_ids(rows) == [1]
    assert rows["chapter_versions"] == []


def test_a_version_marked_a_proxy_outside_a_plex_versions_folder_is_still_counted(tmp_path):
    rows = _rows(tmp_path / "plex.db", "UPDATE media_items SET proxy_type = 42 WHERE id = 2")

    assert _part_ids(rows) == [1, 2]
    assert [row[0] for row in rows["chapter_versions"]] == [1]


def test_a_trashed_versions_duration_is_ignored(tmp_path):
    rows = _rows(tmp_path / "plex.db", "UPDATE media_items SET deleted_at = 1 WHERE id = 2")

    assert rows["durations"] == [[1, _SHORT]]


def test_a_trashed_file_is_not_counted(tmp_path):
    rows = _rows(tmp_path / "plex.db", "UPDATE media_parts SET deleted_at = 1 WHERE id = 2")

    assert _part_ids(rows) == [1]
