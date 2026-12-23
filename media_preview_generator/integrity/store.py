"""Where file check results are kept, so a file is checked again only when it changes."""

from __future__ import annotations

import json
import os
import sqlite3
import time

from .scan import SCAN_VERSION

# The decode of a file is redone when this changes.
DECODE_VERSION = 1

_SCHEMA = """CREATE TABLE IF NOT EXISTS files (
    path TEXT PRIMARY KEY, size INTEGER NOT NULL, mtime_ns INTEGER NOT NULL, state TEXT NOT NULL,
    scan_version INTEGER NOT NULL, checked_at REAL NOT NULL, detail TEXT NOT NULL,
    video_state TEXT NOT NULL DEFAULT '', video_version INTEGER, video TEXT)"""

_BAD = "(state IN ('damaged', 'truncated', 'read_error') OR video_state = 'errors')"
_WHERE = {
    "problems": _BAD,
    "suspect": "(NOT " + _BAD + " AND (state = 'suspect' OR video_state = 'few_errors'))",
    "all": "1",
}


def _key(path: str) -> str:
    """The path as valid text: old files can have names that are not UTF-8, which SQLite refuses."""
    return os.fsencode(path).decode("utf-8", "backslashreplace")


class IntegrityStore:
    """Results keyed by path: what reading the file found, and what playing it through found.

    A store is used by the thread that opened it.
    """

    def __init__(self, path: str) -> None:
        self._db = sqlite3.connect(path, timeout=60)
        self._db.execute(_SCHEMA)
        self._db.commit()

    def __enter__(self) -> IntegrityStore:
        return self

    def __exit__(self, *_exc: object) -> None:
        self.close()

    def get(self, path: str, size: int, mtime_ns: int, since: float = 0.0) -> tuple:
        """Return ``(detail, video)`` of the file as it is now; either is None when that part is still to do.

        A result from before ``since`` (a time in seconds) counts as none.
        """
        row = self._db.execute(
            "SELECT size, mtime_ns, scan_version, detail, video_version, video, checked_at FROM files WHERE path=?",
            (_key(path),),
        ).fetchone()
        if row is None or row[:3] != (size, mtime_ns, SCAN_VERSION) or row[6] < since:
            return None, None
        return json.loads(row[3]), json.loads(row[5]) if row[5] and row[4] == DECODE_VERSION else None

    def save(self, path: str, detail: dict, video: dict | None = None) -> None:
        """Store a result, replacing any earlier one for the path."""
        row = (
            _key(path),
            detail["size"],
            detail["mtime_ns"],
            detail["state"],
            SCAN_VERSION,
            time.time(),
            json.dumps(detail),
            video["state"] if video else "",
            DECODE_VERSION if video else None,
            json.dumps(video) if video else None,
        )
        with self._db:
            self._db.execute(
                "INSERT OR REPLACE INTO files (path, size, mtime_ns, state, scan_version, checked_at, detail, "
                "video_state, video_version, video) VALUES (?,?,?,?,?,?,?,?,?,?)",
                row,
            )

    def forget_missing(self, path: str) -> None:
        """Drop the results of files that are gone from ``path``'s folder, such as one replaced under another name.

        An empty or missing folder can be a share that isn't mounted, so its results stay, unless the folder above
        still has other files: then the whole folder was deleted.
        """
        folder = os.path.dirname(path)
        try:
            names = os.listdir(folder)
        except FileNotFoundError:
            try:
                if not os.listdir(os.path.dirname(folder)):
                    return
            except OSError:
                return
            names = []
        except OSError:
            return
        else:
            if not names:
                return
        prefix = _key(folder.rstrip("/")) + "/"
        present = {prefix + _key(name) for name in names}
        # "0" is the character after "/", so the range is everything below the folder.
        rows = self._db.execute("SELECT path FROM files WHERE path > ? AND path < ?", (prefix, prefix[:-1] + "0"))
        gone = [(row[0],) for row in rows if "/" not in row[0][len(prefix) :] and row[0] not in present]
        if gone:
            with self._db:
                self._db.executemany("DELETE FROM files WHERE path=?", gone)

    def summary(self) -> dict:
        """How many files there are, how many have been played through, and how many each filter holds."""
        row = self._db.execute(
            "SELECT COUNT(*), COALESCE(SUM(video_state != ''), 0), COALESCE(SUM(" + _WHERE["problems"] + "), 0), "
            "COALESCE(SUM(" + _WHERE["suspect"] + "), 0) FROM files"
        ).fetchone()
        return {"files": row[0], "played": row[1], "problems": row[2], "suspect": row[3]}

    def page(self, show: str, query: str, offset: int, limit: int) -> tuple:
        """One page of results, the most recently checked first.

        Args:
            show: ``problems``, ``suspect`` or ``all``.
            query: Text the path must contain, "" for any.
            offset: Rows to skip.
            limit: Most rows to return.

        Returns:
            How many match, and the rows as dicts with ``detail`` and ``video`` parsed.
        """
        where = _WHERE[show]
        values: tuple = ()
        if query:
            where += " AND instr(lower(path), lower(?)) > 0"
            values = (query,)
        total = self._db.execute("SELECT COUNT(*) FROM files WHERE " + where, values).fetchone()[0]
        rows = self._db.execute(
            "SELECT path, size, checked_at, detail, video FROM files WHERE "
            + where
            + " ORDER BY checked_at DESC, path LIMIT ? OFFSET ?",
            values + (limit, offset),
        )
        return total, [
            {
                "path": path,
                "size": size,
                "checked_at": checked_at,
                "detail": json.loads(detail),
                "video": json.loads(video) if video else None,
            }
            for path, size, checked_at, detail, video in rows
        ]

    def close(self) -> None:
        """Close the database."""
        self._db.close()
