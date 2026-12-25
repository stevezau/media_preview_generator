"""The Library Health rows of a database, as a Plex database node answers them."""

from __future__ import annotations

import sqlite3

from media_preview_generator.library_health import plex_rows


def read_rows(conn: sqlite3.Connection, section_ids: list[int], *, want_markers: bool, want_chapters: bool) -> dict:
    """``plex_rows.query_rows``' keys, each a list of row lists exactly as SQLite returned them."""
    queries = plex_rows.query_rows(conn, section_ids, want_markers=want_markers, want_chapters=want_chapters)
    return {key: [list(row) for row in rows] for key, rows in queries.items()}
