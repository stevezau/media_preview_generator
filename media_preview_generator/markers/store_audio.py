"""Season audio's cache: fingerprints, matched pairs and end pictures."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable, Sequence
from datetime import datetime, timedelta

from .store_base import StoreBase, read_memoised
from .store_rows import CachedShare, EndPictureKey, FingerprintCheck, StoredFingerprint
from .store_schema import PAIR_TABLES, write_meta

# ``meta`` key: the last file id whose fingerprint the cache sweep checked (``fingerprint_checks``).
_FINGERPRINT_CHECKED_UP_TO = "fingerprint_checked_up_to"


# A pair's cached runs are versioned ``PAIR_RUNS_VERSION + step × speeds`` (``audio.season_clock.SeasonClock``, which
# takes the step from here): caching a pair drops its rows of another runs version, which nothing reads again.
PAIR_VERSION_STEP = 1_000


# The fingerprint window whose points ``season_pair_runs`` runs are matched from: ``audio.fingerprint.WINDOW`` (which
# imports the store, so it can't be imported here; test_store_audio pins the two together).
SEASON_PAIR_WINDOW = "intro"


class AudioMixin(StoreBase):
    """The season audio cache."""

    def set_fingerprint(
        self,
        file_id: int,
        *,
        size: int,
        mtime_ns: int,
        window: str,
        start_s: float,
        length_s: float,
        algorithm: int,
        points: bytes,
    ) -> bool:
        """Store a fingerprint computed from the file with identity ``(size, mtime_ns)``.

        One that replaces a stored fingerprint (made another way: ``get_fingerprint`` refused it) of a window the
        matcher runs are matched from (the opening, its own or retimed) also drops the runs cached with the old one.

        Returns:
            False (nothing stored) when the file's row has another identity now: the file was replaced while ffmpeg
            ran, and its own next run fingerprints the new file.
        """
        with self._tx() as conn:
            row = conn.execute("SELECT size, mtime_ns FROM files WHERE id=?", (file_id,)).fetchone()
            if row is None or (row["size"], row["mtime_ns"]) != (size, mtime_ns):
                return False
            replaced = conn.execute(
                "SELECT 1 FROM fingerprints WHERE file_id=? AND window=?", (file_id, window)
            ).fetchone()
            matched_from = window == SEASON_PAIR_WINDOW or window.startswith(f"{SEASON_PAIR_WINDOW}@")
            if replaced and matched_from:
                conn.execute("DELETE FROM season_pair_runs WHERE file_a=? OR file_b=?", (file_id, file_id))
            conn.execute(
                "INSERT OR REPLACE INTO fingerprints (file_id, window, start_s, length_s, algorithm, points) "
                "VALUES (?,?,?,?,?,?)",
                (file_id, window, start_s, length_s, algorithm, points),
            )
        return True

    @staticmethod
    def _made_as(row: sqlite3.Row, algorithm: int | None, length_s: float | None) -> bool:
        # length_s is compared to the millisecond: the ffmpeg command passes it with three decimals.
        return (algorithm is None or row["algorithm"] == algorithm) and (
            length_s is None or round(row["length_s"], 3) == round(length_s, 3)
        )

    def get_fingerprint(
        self, file_id: int, window: str, *, algorithm: int | None = None, length_s: float | None = None
    ) -> StoredFingerprint | None:
        """The cached fingerprint of a file.

        Args:
            file_id: The file.
            window: The fingerprinted window.
            algorithm: The chromaprint algorithm it must have been made with (None: any).
            length_s: The window length it must have been made with (None: any).

        Returns:
            The fingerprint, or None when it was never fingerprinted (or changed since), or was made with another
            algorithm or window length (it is computed again).
        """
        with self._reading() as conn:
            r = conn.execute("SELECT * FROM fingerprints WHERE file_id=? AND window=?", (file_id, window)).fetchone()
        if r is None or not self._made_as(r, algorithm, length_s):
            return None
        return StoredFingerprint(
            r["file_id"], r["window"], r["start_s"], r["length_s"], r["algorithm"], bytes(r["points"])
        )

    def fingerprint_stretches(self, file_id: int, *, algorithm: int) -> list[StoredFingerprint]:
        """The stretches of a file fingerprinted on their own (windows named ``SEASON_PAIR_WINDOW`` and ``:``), in the
        order of their start."""
        with self._reading() as conn:
            rows = conn.execute(
                "SELECT * FROM fingerprints WHERE file_id=? AND window LIKE ? AND algorithm=? ORDER BY start_s, window",
                (file_id, f"{SEASON_PAIR_WINDOW}:%", algorithm),
            ).fetchall()
        return [
            StoredFingerprint(
                r["file_id"], r["window"], r["start_s"], r["length_s"], r["algorithm"], bytes(r["points"])
            )
            for r in rows
        ]

    @read_memoised
    def has_fingerprint(
        self, file_id: int, window: str, *, algorithm: int | None = None, length_s: float | None = None
    ) -> bool:
        """Whether ``get_fingerprint`` with the same arguments finds one, without reading its points."""
        with self._reading() as conn:
            r = conn.execute(
                "SELECT algorithm, length_s FROM fingerprints WHERE file_id=? AND window=?", (file_id, window)
            ).fetchone()
        return r is not None and self._made_as(r, algorithm, length_s)

    def fingerprinted_files(self, season_key: str, window: str, algorithm: int) -> list[str]:
        """The files of a season that have a fingerprint of this kind, sorted by path; ones missing from disk are left
        out.

        Args:
            season_key: The season's key (``files.season_key``).
            window: The fingerprinted window.
            algorithm: The algorithm it must have been made with.

        Returns:
            Their paths.
        """
        with self._reading() as conn:
            rows = conn.execute(
                "SELECT f.canonical_path FROM files f JOIN fingerprints p ON p.file_id = f.id AND p.window=? "
                "WHERE f.season_key=? AND p.algorithm=? AND f.missing_since IS NULL ORDER BY f.canonical_path",
                (window, season_key, algorithm),
            ).fetchall()
        return [r["canonical_path"] for r in rows]

    def season_keys(self) -> list[str]:
        """Every season of a stored file, missing from disk or not."""
        with self._reading() as conn:
            rows = conn.execute("SELECT DISTINCT season_key FROM files WHERE season_key IS NOT NULL").fetchall()
        return [r["season_key"] for r in rows]

    def fingerprint_checks(self, limit: int, missing_for: timedelta | None = None) -> list[FingerprintCheck]:
        """The next files with a cached fingerprint for the cache sweep to look for on disk (nothing is marked).

        In file id order from just after the cursor ``finish_fingerprint_checks`` left, wrapping round to the lowest id
        once the highest is passed, so each file is checked once per pass over the cache.

        Args:
            limit: Most files to return.
            missing_for: How long a file has to have been marked missing for ``FingerprintCheck.missing_long``; None
                says it of no file.

        Returns:
            Each file with its row's identity, in that order.
        """
        if limit <= 0:
            return []
        with self._reading(snapshot=True) as conn:
            batch = self._cursor_batch(
                conn,
                "EXISTS (SELECT 1 FROM fingerprints p WHERE p.file_id = files.id)",
                _FINGERPRINT_CHECKED_UP_TO,
                limit,
            )
        marked_before = None if missing_for is None else self._clock() - missing_for
        return [
            FingerprintCheck(
                r["id"],
                r["canonical_path"],
                r["size"],
                r["mtime_ns"],
                missing_long=marked_before is not None
                and r["missing_since"] is not None
                and datetime.fromisoformat(r["missing_since"]) <= marked_before,
            )
            for r in batch
        ]

    def finish_fingerprint_checks(self, checked_up_to: int, gone: Iterable[FingerprintCheck]) -> int:
        """Record a sweep's checks in one transaction: drop the cache of the files found gone, and move the cursor.

        A gone file's fingerprints, the matcher runs cached with them, its end-picture shares and failures, and its
        unreadable-member entries go. Its ``files`` row stays, with the decisions, locked markers and publish records
        tied to it. A file whose row has another identity or path than when it was listed is left alone: a new file
        came to that path, and its own run may already have fingerprinted it, or the file was moved and its row went
        with it (``missing.adopt_moved``).

        Args:
            checked_up_to: The id of the last file checked (``fingerprint_checks`` order); the next sweep starts after
                it.
            gone: Each file found gone, as ``fingerprint_checks`` listed it.

        Returns:
            How many files' cache was dropped.
        """
        dropped = 0
        with self._tx() as conn:
            write_meta(conn, _FINGERPRINT_CHECKED_UP_TO, checked_up_to)
            for check in gone:
                unchanged = conn.execute(
                    "SELECT 1 FROM files WHERE id=? AND size=? AND mtime_ns=? AND canonical_path=?",
                    (check.file_id, check.size, check.mtime_ns, check.canonical_path),
                ).fetchone()
                if unchanged is None:
                    continue
                dropped += 1
                conn.execute("DELETE FROM fingerprints WHERE file_id=?", (check.file_id,))
                for table in PAIR_TABLES:
                    conn.execute(f"DELETE FROM {table} WHERE file_a=? OR file_b=?", (check.file_id, check.file_id))
                for table in ("member_probe_failures", "member_fingerprint_failures", "end_picture_failures"):
                    conn.execute(f"DELETE FROM {table} WHERE canonical_path=?", (check.canonical_path,))
        return dropped

    def get_season_pair(
        self, file_a: int, file_b: int, matcher_version: int
    ) -> list[tuple[float, float, float, float]] | None:
        """Cached matcher runs between two files (``file_a`` was the matcher's first argument); None when not
        computed."""
        with self._reading() as conn:
            r = conn.execute(
                "SELECT runs_json FROM season_pair_runs WHERE file_a=? AND file_b=? AND matcher_version=?",
                (file_a, file_b, matcher_version),
            ).fetchone()
        return None if r is None else [tuple(run) for run in json.loads(r["runs_json"])]

    def set_season_pair(
        self,
        file_a: int,
        file_b: int,
        matcher_version: int,
        runs: list[tuple[float, float, float, float]],
        *,
        identity_a: tuple[int, int],
        identity_b: tuple[int, int],
    ) -> bool:
        """Cache matcher runs between two files.

        Args:
            file_a: The matcher's first file.
            file_b: The second file.
            matcher_version: The version the runs are valid for.
            runs: The runs.
            identity_a: ``(size, mtime_ns)`` of the first file as it was matched.
            identity_b: The same for the second file.

        Returns:
            False (nothing stored) when either file's row has another identity now or its fingerprint is gone: one of
            them was replaced while the season was matched.
        """
        with self._tx() as conn:
            rows = conn.execute(
                "SELECT f.id, f.size, f.mtime_ns FROM files f JOIN fingerprints p ON p.file_id = f.id "
                "AND p.window=? WHERE f.id IN (?, ?)",
                (SEASON_PAIR_WINDOW, file_a, file_b),
            ).fetchall()
            matched = {file_a: tuple(identity_a), file_b: tuple(identity_b)}
            if len(rows) != 2 or any((r["size"], r["mtime_ns"]) != matched[r["id"]] for r in rows):
                return False
            conn.execute(
                "DELETE FROM season_pair_runs WHERE file_a=? AND file_b=? AND matcher_version % ? != ?",
                (file_a, file_b, PAIR_VERSION_STEP, matcher_version % PAIR_VERSION_STEP),
            )
            conn.execute(
                "INSERT OR REPLACE INTO season_pair_runs (file_a, file_b, matcher_version, runs_json) VALUES (?,?,?,?)",
                (file_a, file_b, matcher_version, json.dumps([list(run) for run in runs])),
            )
        return True

    def get_end_picture(self, key: EndPictureKey, check_version: int) -> CachedShare | None:
        """A cached end-picture share between two files (season audio's check); None when not checked yet."""
        with self._reading() as conn:
            r = conn.execute(
                "SELECT share, card_ends FROM season_end_pictures WHERE file_a=? AND file_b=? AND start_ms=? "
                "AND end_ms=? AND offset_ms=? AND check_version=?",
                (*key, check_version),
            ).fetchone()
        if r is None:
            return None
        return CachedShare(r["share"], None if r["card_ends"] is None else tuple(json.loads(r["card_ends"])))

    def set_end_picture(
        self,
        key: EndPictureKey,
        check_version: int,
        share: float | None,
        *,
        card_ends_ms: Sequence[int] | None = None,
        identity_a: tuple[int, int],
        identity_b: tuple[int, int],
    ) -> bool:
        """Cache an end-picture share between two files.

        Args:
            key: The files and the stretch compared.
            check_version: The version the share is valid for.
            share: The share of matching frames, None when no frames could be compared.
            card_ends_ms: Where the cards both files show end, None when they weren't looked for.
            identity_a: ``(size, mtime_ns)`` of the first file as it was decoded.
            identity_b: The same for the second file.

        Returns:
            False (nothing stored) when either file's row has another identity now: one of them was replaced while it
            was decoded.
        """
        with self._tx() as conn:
            rows = conn.execute(
                "SELECT id, size, mtime_ns FROM files WHERE id IN (?, ?)", (key.file_a, key.file_b)
            ).fetchall()
            decoded = {key.file_a: tuple(identity_a), key.file_b: tuple(identity_b)}
            if len(rows) != 2 or any((r["size"], r["mtime_ns"]) != decoded[r["id"]] for r in rows):
                return False
            conn.execute(
                "INSERT OR REPLACE INTO season_end_pictures (file_a, file_b, start_ms, end_ms, offset_ms, "
                "check_version, share, card_ends) VALUES (?,?,?,?,?,?,?,?)",
                (*key, check_version, share, None if card_ends_ms is None else json.dumps(list(card_ends_ms))),
            )
        return True
