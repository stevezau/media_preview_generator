"""Files in the marker store: identity, moves, replaced and missing files, and reads that failed."""

from __future__ import annotations

import json
import os
import sqlite3
from collections.abc import Iterable
from datetime import datetime
from types import MappingProxyType
from typing import cast

from ..marker_types import Candidate, FileIdentity, Marker, MarkerType, Source
from .decide_model import DecisionStatus
from .store_base import read_memoised
from .store_evidence import DURATION_REMEASURE_VERSION, DURATION_REMEASURED, EvidenceMixin
from .store_rows import JUDGED_STATUSES, FileRecord, PreviousDecision, row_candidate
from .store_schema import IDENTITY_FAILURE_TABLES, PAIR_TABLES, write_meta
from .store_share import ShareMixin

# How far a replaced file's length may be from the new one's for the carry-over (``carry_over``): a snapshot with no
# marker doesn't replace one with a marker unless their lengths are this close (a run over a half-copied file reads a
# wrong length and finds nothing).
REPLACED_LENGTH_TOLERANCE_MS = 1_000


# Tables whose rows go when a file's identity changes (``upsert_file``) and when its answer is forgotten
# (``forget_file``), by ``file_id``. ``theintrodb_shares`` is cleared next to them, except spans already sent.
_PER_FILE_ANSWER_TABLES = (
    "evidence",
    "evidence_versions",
    "fingerprints",
    "decisions",
    "server_kinds",
    "publish_basis",
    "detector_runs",
    "detector_failures",
    "intro_chapter_limits",
    "server_marker_rereads",
    "frame_rates",
    "version_reruns",
)


# ``meta`` keys: the last file id the missing-file sweep checked among files on disk, and among files marked missing
# (``file_checks``).
_FILES_CHECKED_UP_TO = "files_checked_up_to"
_MISSING_CHECKED_UP_TO = "missing_files_checked_up_to"


class FilesMixin(EvidenceMixin, ShareMixin):
    """The ``files`` table and what goes with a file's identity."""

    @staticmethod
    def _file(row: sqlite3.Row) -> FileRecord:
        return FileRecord(
            id=row["id"],
            canonical_path=row["canonical_path"],
            size=row["size"],
            mtime_ns=row["mtime_ns"],
            duration_ms=row["duration_ms"],
            season_key=row["season_key"],
            is_movie=bool(row["is_movie"]),
            missing_since=row["missing_since"],
            original_title=row["original_title"],
        )

    def upsert_file(
        self,
        identity: FileIdentity,
        *,
        duration_ms: int | None,
        season_key: str | None,
        is_movie: bool,
        original_title: str | None = None,
    ) -> FileRecord:
        """Insert or refresh a file; a size/mtime change invalidates derived data (locked markers survive).

        A changed identity clears the file's rows in ``_PER_FILE_ANSWER_TABLES`` and ``PAIR_TABLES``, its unlocked
        markers and its unsent TheIntroDB shares, and every server's ``publish_basis``, so the next run offers the
        markers to every server again even when an in-place replacement (e.g. a Tdarr transcode) lands on identical
        times: the Jellyfin plugin serves nothing for a file whose size changed until it is sent again, and its
        publisher sends it when the stored size differs. ``publish_state`` keeps ``markers_json``/``status`` so that
        publish still knows what to replace. ``duration_ms=None`` on a changed identity stores NULL, since the old
        duration can no longer be trusted; on an unchanged identity it keeps the previous value. Either way the file is
        on disk again, so a ``missing_since`` mark is cleared. ``original_title`` is stored when given and never erased
        by None (a source that doesn't know it). What the replaced identity's decisions were is kept aside first
        (``replaced_decisions``, :meth:`replaced_in_place`), for the carry-over.

        A file already stored exactly like this is returned as it is, with only its ``updated_at`` (when it was last
        looked at) moved.

        Returns:
            The record.
        """
        # One statement decides and writes: a file stored exactly like this only has its updated_at moved. Anything
        # else (a changed identity, a missing mark to clear) matches no row and takes the full path below.
        now = self._now()
        with self._tx(cached_reads_unchanged=True) as conn:
            touched = conn.execute(
                "UPDATE files SET updated_at=? WHERE canonical_path=? AND size=? AND mtime_ns=? "
                "AND (? IS NULL OR duration_ms=?) AND season_key IS ? AND is_movie=? AND missing_since IS NULL "
                "AND (? IS NULL OR original_title IS ?)",
                (
                    now,
                    identity.canonical_path,
                    identity.size,
                    identity.mtime_ns,
                    duration_ms,
                    duration_ms,
                    season_key,
                    int(is_movie),
                    original_title,
                    original_title,
                ),
            ).rowcount
            held = (
                conn.execute("SELECT * FROM files WHERE canonical_path=?", (identity.canonical_path,)).fetchone()
                if touched
                else None
            )
        if held is not None:
            return self._file(held)
        with self._tx() as conn:
            row = conn.execute("SELECT * FROM files WHERE canonical_path=?", (identity.canonical_path,)).fetchone()
            if row is None:
                cur = conn.execute(
                    "INSERT INTO files (canonical_path, size, mtime_ns, duration_ms, season_key, is_movie, updated_at, "
                    "original_title) VALUES (?,?,?,?,?,?,?,?)",
                    (
                        identity.canonical_path,
                        identity.size,
                        identity.mtime_ns,
                        duration_ms,
                        season_key,
                        int(is_movie),
                        now,
                        original_title,
                    ),
                )
                file_id = cur.lastrowid
            else:
                file_id = row["id"]
                if (row["size"], row["mtime_ns"]) != (identity.size, identity.mtime_ns):
                    self._keep_replaced_decisions(conn, row)
                    for table in _PER_FILE_ANSWER_TABLES:
                        conn.execute(f"DELETE FROM {table} WHERE file_id=?", (file_id,))
                    self._clear_unsent_shares(conn, file_id)
                    for table in PAIR_TABLES:
                        conn.execute(f"DELETE FROM {table} WHERE file_a=? OR file_b=?", (file_id, file_id))
                    conn.execute("DELETE FROM markers WHERE file_id=? AND locked=0", (file_id,))
                    conn.execute(
                        "UPDATE files SET size=?, mtime_ns=?, duration_ms=?, season_key=?, is_movie=?, updated_at=?, "
                        "missing_since=NULL, original_title=COALESCE(?, original_title) WHERE id=?",
                        (
                            identity.size,
                            identity.mtime_ns,
                            duration_ms,
                            season_key,
                            int(is_movie),
                            now,
                            original_title,
                            file_id,
                        ),
                    )
                else:
                    conn.execute(
                        "UPDATE files SET size=?, mtime_ns=?, duration_ms=COALESCE(?, duration_ms), season_key=?, "
                        "is_movie=?, updated_at=?, missing_since=NULL, original_title=COALESCE(?, original_title) "
                        "WHERE id=?",
                        (
                            identity.size,
                            identity.mtime_ns,
                            duration_ms,
                            season_key,
                            int(is_movie),
                            now,
                            original_title,
                            file_id,
                        ),
                    )
            new_row = conn.execute("SELECT * FROM files WHERE id=?", (file_id,)).fetchone()
        return self._file(new_row)

    @read_memoised
    def get_file(self, canonical_path: str) -> FileRecord | None:
        """Look a file up by canonical path."""
        with self._reading() as conn:
            row = conn.execute("SELECT * FROM files WHERE canonical_path=?", (canonical_path,)).fetchone()
        return self._file(row) if row else None

    @staticmethod
    def _judged(
        conn: sqlite3.Connection, file_id: int
    ) -> list[tuple[str, tuple[tuple[int, int], ...], tuple[str, ...]]]:
        """A file's decisions of ours per type: its decided markers' times and the sources that decided them, or no
        spans and no sources (no evidence)."""
        markers: dict[str, list[sqlite3.Row]] = {}
        for r in conn.execute("SELECT * FROM markers WHERE file_id=? ORDER BY start_ms", (file_id,)).fetchall():
            markers.setdefault(r["type"], []).append(r)
        judged: list[tuple[str, tuple[tuple[int, int], ...], tuple[str, ...]]] = []
        # ``unlock_markers`` alone stores an empty fingerprint: its "the next job decides this" is no decision.
        for r in conn.execute(
            "SELECT type, status FROM decisions WHERE file_id=? AND settings_fingerprint != ''", (file_id,)
        ).fetchall():
            if r["status"] not in JUDGED_STATUSES:
                continue
            rows = markers.get(r["type"], []) if r["status"] == DecisionStatus.DECIDED.value else []
            spans = tuple((m["start_ms"], m["end_ms"]) for m in rows)
            decided_by = tuple(dict.fromkeys(source for m in rows for source in json.loads(m["decided_by"])))
            judged.append((r["type"], spans, decided_by))
        return judged

    def _keep_replaced_decisions(self, conn: sqlite3.Connection, row: sqlite3.Row) -> None:
        """Keep aside what a file's decisions were before its identity changes (``replaced_decisions``), with the
        versions of the answers that decided them (``replaced_versions``). An identity of unknown length has nothing to
        compare a new one with; one never decided leaves the earlier snapshot, the last decision made at this path; and
        "no marker" leaves a marker kept aside from a file of another length (a run over a half-copied file reads a
        wrong length and finds nothing). Runs before the identity's answers and their versions are cleared."""
        if not row["duration_ms"]:
            return
        stored = self._answer_versions(conn, row["id"])
        for mtype, spans, decided_by in self._judged(conn, row["id"]):
            if not spans:
                held = conn.execute(
                    "SELECT duration_ms FROM replaced_decisions WHERE file_id=? AND type=? AND spans != '[]'",
                    (row["id"], mtype),
                ).fetchone()
                if held is not None and abs(held["duration_ms"] - row["duration_ms"]) > REPLACED_LENGTH_TOLERANCE_MS:
                    continue
            conn.execute(
                "INSERT OR REPLACE INTO replaced_decisions (file_id, type, spans, decided_by, duration_ms, seen_at) "
                "VALUES (?,?,?,?,?,?)",
                (
                    row["id"],
                    mtype,
                    json.dumps([list(span) for span in spans]),
                    json.dumps(list(decided_by)),
                    row["duration_ms"],
                    row["updated_at"],
                ),
            )
            versions = {source: stored[source] for source in decided_by if source in stored}
            conn.execute(
                "INSERT OR REPLACE INTO replaced_versions (file_id, type, seen_at, versions) VALUES (?,?,?,?)",
                (row["id"], mtype, row["updated_at"], json.dumps(versions, sort_keys=True)),
            )

    @staticmethod
    def _answer_versions(conn: sqlite3.Connection, file_id: int) -> dict[str, int]:
        """A file's stored answer version per source (the file's own answers: those under no server's origin)."""
        return {
            r["source"]: r["version"]
            for r in conn.execute(
                "SELECT source, version FROM evidence_versions WHERE file_id=? AND origin=''", (file_id,)
            )
        }

    def moved_here(self, rec: FileRecord) -> bool:
        """Whether a file's identity (size and mtime) is another path's row too: it was moved here from there (a move
        keeps both rows when its row couldn't go with it, ``missing.adopt_moved``), so it didn't replace this path's
        earlier file."""
        with self._reading() as conn:
            return (
                conn.execute(
                    "SELECT 1 FROM files WHERE size=? AND mtime_ns=? AND id != ? LIMIT 1",
                    (rec.size, rec.mtime_ns, rec.id),
                ).fetchone()
                is not None
            )

    def same_identity(self, size: int, mtime_ns: int, *, other_than: str) -> list[FileRecord]:
        """The rows of other paths with this size and mtime: where a file first seen at ``other_than`` may have been
        moved from.

        Args:
            size: The file's size.
            mtime_ns: Its modified time.
            other_than: Its path, left out.

        Returns:
            Their records, the one looked at last first.
        """
        with self._reading() as conn:
            rows = conn.execute(
                "SELECT * FROM files WHERE size=? AND mtime_ns=? AND canonical_path != ? "
                "ORDER BY updated_at DESC, id DESC",
                (size, mtime_ns, other_than),
            ).fetchall()
        return [self._file(r) for r in rows]

    def move_file(self, file_id: int, old_path: str, new_path: str) -> FileRecord | None:
        """Give a moved file's row its new path, keeping everything stored for it (and its failures kept by path). It is
        on disk there, so a missing mark comes off, and an episode's season is its new folder.

        Args:
            file_id: The row.
            old_path: The path it is stored under.
            new_path: Where the file is now.

        Returns:
            The moved record; None when the row isn't at ``old_path`` any more or ``new_path`` already has a row.
        """
        with self._tx() as conn:
            if conn.execute("SELECT 1 FROM files WHERE canonical_path=?", (new_path,)).fetchone():
                return None
            if not conn.execute(
                "UPDATE files SET canonical_path=?, missing_since=NULL, "
                "season_key=CASE WHEN season_key IS NULL THEN NULL ELSE ? END WHERE id=? AND canonical_path=?",
                (new_path, os.path.dirname(new_path), file_id, old_path),
            ).rowcount:
                return None
            for table in IDENTITY_FAILURE_TABLES:
                conn.execute(
                    f"UPDATE OR IGNORE {table} SET canonical_path=? WHERE canonical_path=?", (new_path, old_path)
                )
            row = conn.execute("SELECT * FROM files WHERE id=?", (file_id,)).fetchone()
        return self._file(row)

    def replaced_in_place(self, file_id: int) -> list[PreviousDecision]:
        """What a file's earlier identities at its path last decided, per type (the carry-over).

        Args:
            file_id: The file.

        Returns:
            One per type an earlier identity decided, needed review for or found nothing for.
        """
        with self._reading() as conn:
            rows = conn.execute(
                "SELECT r.type, r.spans, r.decided_by, r.duration_ms, r.seen_at, v.versions "
                "FROM replaced_decisions r LEFT JOIN replaced_versions v "
                "ON v.file_id = r.file_id AND v.type = r.type AND v.seen_at = r.seen_at "
                "WHERE r.file_id=? ORDER BY r.type",
                (file_id,),
            ).fetchall()
        return [
            PreviousDecision(
                MarkerType(r["type"]),
                tuple((start, end) for start, end in json.loads(r["spans"])),
                r["duration_ms"],
                r["seen_at"],
                tuple(json.loads(r["decided_by"])),
                None if r["versions"] is None else MappingProxyType(json.loads(r["versions"])),
            )
            for r in rows
        ]

    def files_published_to(self, items: Iterable[tuple[str, str]], *, other_than: int) -> list[FileRecord]:
        """The files whose last publish to a server went to one of these items, sorted by id (the carry-over looks for
        the file a new one replaced among them).

        Args:
            items: ``(server_id, item_id)`` pairs.
            other_than: A file to leave out (the new one).

        Returns:
            Their records.
        """
        found: dict[int, FileRecord] = {}
        with self._reading(snapshot=True) as conn:
            for server_id, item_id in items:
                for r in conn.execute(
                    "SELECT f.* FROM publish_state p JOIN files f ON f.id = p.file_id "
                    "WHERE p.server_id=? AND p.item_id=? AND f.id != ?",
                    (server_id, item_id, other_than),
                ):
                    found[r["id"]] = self._file(r)
        return [found[file_id] for file_id in sorted(found)]

    def previous_decisions_of(self, file_id: int) -> list[PreviousDecision]:
        """A file's own decisions as :class:`PreviousDecision` (it was replaced by another file).

        Args:
            file_id: The replaced file.

        Returns:
            One per type it decided, needed review for or found nothing for; none when its length is unknown.
        """
        with self._reading(snapshot=True) as conn:
            row = conn.execute("SELECT duration_ms, updated_at FROM files WHERE id=?", (file_id,)).fetchone()
            if row is None or not row["duration_ms"]:
                return []
            judged = self._judged(conn, file_id)
            stored = self._answer_versions(conn, file_id)
        return [
            PreviousDecision(
                MarkerType(mtype),
                spans,
                row["duration_ms"],
                row["updated_at"],
                decided_by,
                MappingProxyType({source: stored[source] for source in decided_by if source in stored}),
            )
            for mtype, spans, decided_by in sorted(judged, key=lambda j: j[0])
        ]

    @read_memoised
    def season_intro_answers(self, season_key: str) -> list[tuple[str, int, list[Candidate]]]:
        """The intro answers of a season's files, read at once.

        Args:
            season_key: The season's key (``files.season_key``).

        Returns:
            Path, duration and intro candidates of each file with a known duration and an answer, sorted by path;
            files missing from disk are left out.
        """
        with self._reading() as conn:
            rows = conn.execute(
                "SELECT f.canonical_path, f.duration_ms, e.* FROM files f "
                "JOIN evidence e ON e.file_id = f.id WHERE f.season_key=? AND f.missing_since IS NULL "
                "AND f.duration_ms > 0 AND e.type=? AND e.start_ms IS NOT NULL ORDER BY f.canonical_path, e.id",
                (season_key, MarkerType.INTRO.value),
            ).fetchall()
        files: dict[str, tuple[str, int, list[Candidate]]] = {}
        for r in rows:
            path = r["canonical_path"]
            files.setdefault(path, (path, r["duration_ms"], []))[2].append(row_candidate(r))
        return list(files.values())

    def season_intros(self, season_key: str) -> list[tuple[str, Marker, bool]]:
        """The intros decided for a season's files, read at once.

        Args:
            season_key: The season's key (``files.season_key``).

        Returns:
            Path, intro and whether other episodes told it (``TypeDecision.told_by_others``) of each file that has one,
            sorted by path; files missing from disk are left out.
        """
        with self._reading() as conn:
            rows = conn.execute(
                "SELECT f.canonical_path, m.start_ms, m.end_ms, m.decided_by, m.locked, d.told_by_others FROM files f "
                "JOIN markers m ON m.file_id = f.id AND m.type=? "
                "LEFT JOIN decisions d ON d.file_id = f.id AND d.type = m.type "
                "WHERE f.season_key=? AND f.missing_since IS NULL ORDER BY f.canonical_path, m.start_ms",
                (MarkerType.INTRO.value, season_key),
            ).fetchall()
        return [
            (
                r["canonical_path"],
                Marker(
                    MarkerType.INTRO,
                    r["start_ms"],
                    r["end_ms"],
                    tuple(json.loads(r["decided_by"])),
                    bool(r["locked"]),
                ),
                bool(r["told_by_others"]),
            )
            for r in rows
        ]

    def record_version_reruns(self, entries: Iterable[tuple[str, str, int]]) -> None:
        """Record that files were taken to be read again: ``(canonical_path, detector, version)`` each. A path
        markers.db doesn't know is skipped."""
        now = self._now()
        with self._tx() as conn:
            conn.executemany(
                "INSERT OR REPLACE INTO version_reruns (file_id, detector, version, taken_at) "
                "SELECT id, ?, ?, ? FROM files WHERE canonical_path=?",
                [(detector, int(version), now, path) for path, detector, version in entries],
            )

    def version_rerun(self, file_id: int, detector: str) -> int | None:
        """The version of ``detector`` the file was last taken to be read again for, or None."""
        with self._reading() as conn:
            row = conn.execute(
                "SELECT version FROM version_reruns WHERE file_id=? AND detector=?", (file_id, detector)
            ).fetchone()
        return int(row["version"]) if row else None

    def record_member(
        self,
        identity: FileIdentity,
        *,
        duration_ms: int,
        season_key: str,
        chapters: list[Candidate],
        chapter_version: int,
        frame_rate: float | None,
    ) -> FileRecord | None:
        """Record a file another file's season step probed, with its chapters and frame rate, in one transaction.

        A file the store never saw is added. A known file is refreshed only while its row still has the identity that
        was probed: the season step never changes another file's identity (size and mtime), which only that file's own
        run (holding its path lock) may do. It may give a moved sibling its old row first (``missing.adopt_moved``),
        which keeps the identity.

        Args:
            identity: The identity the file had when it was probed.
            duration_ms: Its duration.
            season_key: The season folder, kept when the row already has one.
            chapters: Its chapter candidates.
            chapter_version: The chapter rules version that made them.
            frame_rate: Its video frame rate (None: the probe found none).

        Returns:
            The record, or None when the row has another identity now.
        """
        now = self._now()
        with self._tx() as conn:
            row = conn.execute("SELECT * FROM files WHERE canonical_path=?", (identity.canonical_path,)).fetchone()
            new_file = row is None
            if row is None:
                file_id = cast(
                    int,
                    conn.execute(
                        "INSERT INTO files (canonical_path, size, mtime_ns, duration_ms, season_key, is_movie, "
                        "updated_at) "
                        "VALUES (?,?,?,?,?,0,?)",
                        (identity.canonical_path, identity.size, identity.mtime_ns, duration_ms, season_key, now),
                    ).lastrowid,
                )
            elif (row["size"], row["mtime_ns"]) != (identity.size, identity.mtime_ns):
                return None
            else:
                file_id = row["id"]
                if row["duration_ms"] != duration_ms:
                    self._delete_credits_text_answers(conn, file_id)  # read against the old length
                # Just probed on disk with its stored identity: a missing mark comes off.
                conn.execute(
                    "UPDATE files SET duration_ms=?, season_key=COALESCE(season_key, ?), updated_at=?, "
                    "missing_since=NULL WHERE id=?",
                    (duration_ms, season_key, now, file_id),
                )
            self._write_evidence(conn, file_id, Source.CHAPTERS, chapters, "", "", None, chapter_version, (), now)
            if new_file:
                conn.execute(
                    "INSERT OR REPLACE INTO evidence_versions (file_id, source, origin, version) VALUES (?,?,?,?)",
                    (file_id, Source.CHAPTERS.value, DURATION_REMEASURED, DURATION_REMEASURE_VERSION),
                )
            self._write_frame_rate(conn, file_id, (identity.size, identity.mtime_ns), frame_rate)
            new_row = conn.execute("SELECT * FROM files WHERE id=?", (file_id,)).fetchone()
        return self._file(new_row)

    def file_checks(self, limit: int) -> list[FileRecord]:
        """The next files for the missing-file sweep to look for on disk (nothing is marked).

        Files marked missing come first, up to half of ``limit``, so one that is back is seen soon; then files on
        disk. Each group goes in file id order from just after its own cursor (``finish_file_checks``), wrapping round
        to its lowest id once the highest is passed, so every file is checked once per pass over its group.

        Args:
            limit: Most files to return.

        Returns:
            The files' rows, marked ones first.
        """
        if limit <= 0:
            return []
        with self._reading(snapshot=True) as conn:
            marked = self._cursor_batch(conn, "missing_since IS NOT NULL", _MISSING_CHECKED_UP_TO, max(1, limit // 2))
            on_disk = self._cursor_batch(conn, "missing_since IS NULL", _FILES_CHECKED_UP_TO, limit - len(marked))
        return [self._file(r) for r in (*marked, *on_disk)]

    def finish_file_checks(self, *, missing_up_to: int | None, on_disk_up_to: int | None) -> None:
        """Move the missing-file sweep's cursors: the next sweep starts after these file ids (``file_checks`` order).

        Args:
            missing_up_to: The id of the last file checked among those listed as marked missing; None: not moved.
            on_disk_up_to: The same among those listed as on disk.
        """
        with self._tx() as conn:
            for key, value in ((_MISSING_CHECKED_UP_TO, missing_up_to), (_FILES_CHECKED_UP_TO, on_disk_up_to)):
                if value is not None:
                    write_meta(conn, key, value)

    def mark_missing(self, rec: FileRecord) -> bool:
        """Mark a file found gone from disk as missing, keeping everything stored about it.

        Only while its row still has the identity it had when it was read (before the disk was checked) and isn't
        marked yet: a new file stored at that path meanwhile (an upgrade landing) is on disk. Nothing is deleted:
        decisions, locked and edited markers, evidence and publish records stay, so a file that comes back (a disk
        that was only unmounted, an upgrade's gap) is as it was.

        Args:
            rec: The file, as its row was read.

        Returns:
            True when it was marked now.
        """
        with self._tx() as conn:
            return bool(
                conn.execute(
                    "UPDATE files SET missing_since=? WHERE id=? AND canonical_path=? AND size=? AND mtime_ns=? "
                    "AND missing_since IS NULL",
                    (self._now(), rec.id, rec.canonical_path, rec.size, rec.mtime_ns),
                ).rowcount
            )

    def clear_missing(self, file_id: int) -> bool:
        """The file is on disk again: take its ``missing_since`` mark off.

        Args:
            file_id: The file's row id.

        Returns:
            True when it was marked.
        """
        with self._tx() as conn:
            return bool(
                conn.execute(
                    "UPDATE files SET missing_since=NULL WHERE id=? AND missing_since IS NOT NULL", (file_id,)
                ).rowcount
            )

    def forget_file(self, file_id: int) -> None:
        """Drop everything this app found for a file, locked markers included, so the next job reads it from scratch.

        Kept: the file's row, what was last sent to each server (``publish_state``, needed to replace or remove it),
        the per-server item records, and the "use this app's markers" choice. A file that isn't stored does nothing.

        Args:
            file_id: The file.
        """
        with self._tx() as conn:
            row = conn.execute("SELECT canonical_path FROM files WHERE id=?", (file_id,)).fetchone()
            if row is None:
                return
            for table in (*_PER_FILE_ANSWER_TABLES, "markers", "replaced_decisions", "replaced_versions"):
                conn.execute(f"DELETE FROM {table} WHERE file_id=?", (file_id,))
            self._clear_unsent_shares(conn, file_id)
            for table in PAIR_TABLES:
                conn.execute(f"DELETE FROM {table} WHERE file_a=? OR file_b=?", (file_id, file_id))
            for table in IDENTITY_FAILURE_TABLES:
                conn.execute(f"DELETE FROM {table} WHERE canonical_path=?", (row["canonical_path"],))

    def _record_identity_failure(
        self, table: str, identity: FileIdentity, failed_at: datetime, forget_before: datetime
    ) -> None:
        """Remember a failure for a file with this identity (replaces the path's older entry).

        Entries that no longer hold a file back are forgotten in the same write: the tables aren't tied to file rows,
        and a path gone from disk is never tried or recorded again, so its entry would otherwise stay.
        """
        if table not in IDENTITY_FAILURE_TABLES:
            raise ValueError(table)
        with self._tx() as conn:
            conn.execute(f"DELETE FROM {table} WHERE failed_at < ?", (forget_before.isoformat(),))
            conn.execute(
                f"INSERT OR REPLACE INTO {table} (canonical_path, size, mtime_ns, failed_at) VALUES (?,?,?,?)",
                (identity.canonical_path, identity.size, identity.mtime_ns, failed_at.isoformat()),
            )

    @read_memoised
    def _identity_failed_at(self, table: str, identity: FileIdentity) -> datetime | None:
        """When a failure with exactly this identity was last recorded, or None (never, or another identity)."""
        if table not in IDENTITY_FAILURE_TABLES:
            raise ValueError(table)
        with self._reading() as conn:
            r = conn.execute(
                f"SELECT failed_at FROM {table} WHERE canonical_path=? AND size=? AND mtime_ns=?",
                (identity.canonical_path, identity.size, identity.mtime_ns),
            ).fetchone()
        return datetime.fromisoformat(r["failed_at"]) if r else None

    def record_member_probe_failure(
        self, identity: FileIdentity, failed_at: datetime, *, forget_before: datetime
    ) -> None:
        """Remember that a season member with this identity couldn't be probed.

        Args:
            identity: The file as it was when probing failed.
            failed_at: When (the job's clock).
            forget_before: Entries of any path that failed before this are removed.
        """
        self._record_identity_failure("member_probe_failures", identity, failed_at, forget_before)

    def member_probe_failed_at(self, identity: FileIdentity) -> datetime | None:
        """When probing a season member with exactly this identity last failed, or None (never, or another identity)."""
        return self._identity_failed_at("member_probe_failures", identity)

    def record_member_fingerprint_failure(
        self, identity: FileIdentity, failed_at: datetime, *, forget_before: datetime
    ) -> None:
        """Remember that a file with this identity couldn't be fingerprinted.

        Args:
            identity: The file as it was when ffmpeg failed.
            failed_at: When (the job's clock).
            forget_before: Entries of any path that failed before this are removed.
        """
        self._record_identity_failure("member_fingerprint_failures", identity, failed_at, forget_before)

    def member_fingerprint_failed_at(self, identity: FileIdentity) -> datetime | None:
        """When fingerprinting a file with exactly this identity last failed, or None (never, or another identity)."""
        return self._identity_failed_at("member_fingerprint_failures", identity)

    def record_end_picture_failure(
        self, identity: FileIdentity, failed_at: datetime, *, forget_before: datetime
    ) -> None:
        """Remember that season audio's end-picture check couldn't read a file with this identity.

        Args:
            identity: The file as it was when the read failed.
            failed_at: When (the job's clock).
            forget_before: Entries of any path that failed before this are removed.
        """
        self._record_identity_failure("end_picture_failures", identity, failed_at, forget_before)

    def end_picture_failed_at(self, identity: FileIdentity) -> datetime | None:
        """When the end-picture check last failed to read a file with exactly this identity, or None."""
        return self._identity_failed_at("end_picture_failures", identity)

    def record_credits_text_timeout(
        self, identity: FileIdentity, failed_at: datetime, *, forget_before: datetime
    ) -> None:
        """Remember that a file with this identity timed out decoding its credit text.

        Args:
            identity: The file as it was when the decode timed out.
            failed_at: When (the job's clock).
            forget_before: Entries of any path that timed out before this are removed.
        """
        self._record_identity_failure("credits_text_timeouts", identity, failed_at, forget_before)

    def credits_text_timed_out_at(self, identity: FileIdentity) -> datetime | None:
        """When decoding this identity's credit text last timed out, or None (never, or another identity)."""
        return self._identity_failed_at("credits_text_timeouts", identity)
