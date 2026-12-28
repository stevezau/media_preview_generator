"""What each source and detector found for a file, its frame rate included."""

from __future__ import annotations

import sqlite3
from collections.abc import Collection, Iterable, Mapping
from datetime import datetime

from ..marker_types import SERVER_SOURCES, Candidate, MarkerType, Source
from .changes import steps_from_text, steps_to_text
from .decision_rules import RowState
from .store_base import StoreBase, read_memoised
from .store_rows import SERVER_SOURCE_VALUES, EvidenceRow, candidate_state, row_candidate, stored_state

# The lookup key of the version row that marks a file whose stored length was measured again.
DURATION_REMEASURED = "duration-remeasured"
# The value the stamp is written with: releases since 5.6.0 write 2.
DURATION_REMEASURE_VERSION = 2


class EvidenceMixin(StoreBase):
    """Stored answers and detector runs."""

    def replace_evidence(
        self,
        file_id: int,
        source: Source,
        candidates: list[Candidate],
        *,
        origin: str = "",
        detail: str = "",
        state: RowState | None = None,
        version: int | None = None,
        also_replaces: Iterable[Source] = (),
    ) -> None:
        """Replace one source's evidence under one lookup key. An empty list records "looked it up, nothing there".

        ``origin`` is the replace/lookup key (e.g. a server id) -- it alone scopes what this call deletes and
        re-inserts. Each candidate's own ``c.origin`` (e.g. a chapter title) is stored separately as ``label``
        and never affects scoping, so replacing chapters under the shared default key ("") always clears every
        previous chapter candidate, however many different titles they carried. Rows are stored under ``source``,
        whatever each candidate's own source says.

        Args:
            file_id: The file.
            source: The source the rows are stored under.
            candidates: The answer's candidates.
            origin: The lookup key.
            detail: Shown with every row (the Inspector); never a secret.
            state: What the answer says about itself, in place of ``detail``: its phrase is the stored detail. A
                candidate's own flag says it for its row instead.
            version: The chapter rules / parser / reader version that made the answer (None: unknown).
            also_replaces: Other sources whose rows and version under the same ``origin`` this answer replaces.
        """
        now = self._now()
        if state is not None:
            detail = state.phrase
        with self._tx(season_reads_unchanged={source, *also_replaces} <= SERVER_SOURCES) as conn:
            if source in SERVER_SOURCES and origin:
                self._count_server_reread(conn, file_id, origin, has_markers=bool(candidates))
            self._write_evidence(conn, file_id, source, candidates, origin, detail, state, version, also_replaces, now)

    def replace_detector_answer(
        self,
        file_id: int,
        answers: Mapping[Source, list[Candidate]],
        *,
        version: int,
        run: tuple[Source, str] | None = None,
        steps: Collection[str] | None = None,
    ) -> None:
        """Store a local detector's answer under each of its sources, and what it was based on, in one transaction.

        A failure (or the process ending) part way leaves the old answer and the old basis, so the answer stays due. A
        credit text answer (found or not) means its decode finished, so the file's decode timeout and its recorded
        failure are forgotten: an answer asked again the same day (a detector version bump) isn't held back by a
        timeout the answer replaced, nor a later one by a "cut short" a forced re-detect read past.

        Args:
            file_id: The file.
            answers: Candidates per source the detector stores under (an empty list: "looked, nothing there").
            version: The detector's version.
            run: ``(source, signature)`` for ``detector_runs``, or None when the detector keeps no basis.
            steps: The steps the answer went through (``changes.Step``), kept with ``run``; None when they aren't known.
        """
        now = self._now()
        with self._tx() as conn:
            for source in sorted(answers, key=lambda s: s.value):
                self._write_evidence(conn, file_id, source, answers[source], "", "", None, version, (), now)
            if run is not None:
                conn.execute(
                    "INSERT OR REPLACE INTO detector_runs (file_id, source, signature, run_at, steps) VALUES (?,?,?,?,?)",
                    (file_id, run[0].value, run[1], now, steps_to_text(steps)),
                )
            if Source.CREDITS_TEXT in answers:
                conn.execute(
                    "DELETE FROM credits_text_timeouts "
                    "WHERE canonical_path = (SELECT canonical_path FROM files WHERE id=?)",
                    (file_id,),
                )
                # So is a failure recorded for it (a decode error, or the file found cut short): read now, it neither
                # holds the file back nor stops rule 3 waiting for this answer.
                conn.execute(
                    "DELETE FROM detector_failures WHERE file_id=? AND source=?", (file_id, Source.CREDITS_TEXT.value)
                )

    @staticmethod
    def _count_server_reread(conn: sqlite3.Connection, file_id: int, server_id: str, *, has_markers: bool) -> None:
        """Before a server's new answer for a file is stored: an answer with markers forgets the re-reads; an empty one
        that replaces an empty one counts one more (``server_rechecks_due`` backs off by that count)."""
        if has_markers:
            conn.execute("DELETE FROM server_marker_rereads WHERE file_id=? AND server_id=?", (file_id, server_id))
            return
        marks = ",".join("?" * len(SERVER_SOURCES))
        stored, typed = conn.execute(
            f"SELECT COUNT(*), COUNT(type) FROM evidence WHERE file_id=? AND origin=? AND source IN ({marks})",
            (file_id, server_id, *SERVER_SOURCE_VALUES),
        ).fetchone()
        if stored and not typed:
            conn.execute(
                "INSERT INTO server_marker_rereads (file_id, server_id, rereads) VALUES (?,?,1) "
                "ON CONFLICT(file_id, server_id) DO UPDATE SET rereads = rereads + 1",
                (file_id, server_id),
            )

    @staticmethod
    def _write_evidence(
        conn: sqlite3.Connection,
        file_id: int,
        source: Source,
        candidates: list[Candidate],
        origin: str,
        detail: str,
        state: RowState | None,
        version: int | None,
        also_replaces: Iterable[Source],
        now: str,
    ) -> None:
        """:meth:`replace_evidence` inside an open transaction."""
        for replaced in dict.fromkeys((source, *also_replaces)):
            for table in ("evidence", "evidence_versions"):
                conn.execute(
                    f"DELETE FROM {table} WHERE file_id=? AND source=? AND origin=?",
                    (file_id, replaced.value, origin),
                )
        if version is not None:
            conn.execute(
                "INSERT INTO evidence_versions (file_id, source, origin, version) VALUES (?,?,?,?)",
                (file_id, source.value, origin, version),
            )
        if not candidates:
            conn.execute(
                "INSERT INTO evidence (file_id, source, origin, detail, state, fetched_at) VALUES (?,?,?,?,?,?)",
                (file_id, source.value, origin, detail, state and state.value, now),
            )
        for c in candidates:
            said = candidate_state(c) or state
            conn.execute(
                "INSERT INTO evidence (file_id, source, origin, label, type, start_ms, end_ms, confidence, "
                "detail, state, fetched_at) VALUES (?,?,?,?,?,?,?,?,?,?,?)",
                (
                    file_id,
                    source.value,
                    origin,
                    c.origin,
                    c.type.value,
                    c.start_ms,
                    c.end_ms,
                    c.confidence,
                    said.phrase if said else detail,
                    said and said.value,
                    now,
                ),
            )

    def duration_remeasure_stamp(self, file_id: int) -> int | None:
        """The stamp of the file's last measured-again length; None when it never was (a changed file starts
        unmarked)."""
        return self.evidence_version(file_id, Source.CHAPTERS, DURATION_REMEASURED)

    def forget_length_answers(self, file_id: int) -> None:
        """Drop the credit text answer and what it was based on, for a file whose stored length just changed: it was
        read against the old length (a cut-short file's end, a credits start), so it is read again, and the next
        decision is made without it."""
        with self._tx() as conn:
            self._delete_credits_text_answers(conn, file_id)

    @staticmethod
    def _delete_credits_text_answers(conn: sqlite3.Connection, file_id: int) -> None:
        for table in ("evidence", "evidence_versions", "detector_runs", "detector_failures"):
            conn.execute(f"DELETE FROM {table} WHERE file_id=? AND source=?", (file_id, Source.CREDITS_TEXT.value))

    def mark_duration_remeasured(self, file_id: int) -> None:
        """Record that the file's stored length was measured again, whatever the answer was. Kept as a version row
        under its own key, so it goes with the file's other versions when the file changes and shows as no evidence."""
        with self._tx(season_reads_unchanged=True) as conn:
            conn.execute(
                "INSERT OR REPLACE INTO evidence_versions (file_id, source, origin, version) VALUES (?,?,?,?)",
                (file_id, Source.CHAPTERS.value, DURATION_REMEASURED, DURATION_REMEASURE_VERSION),
            )

    @read_memoised
    def evidence_version(self, file_id: int, source: Source, origin: str = "") -> int | None:
        """The version one lookup's stored evidence was made with (None = never stored, or stored without one)."""
        with self._reading() as conn:
            row = conn.execute(
                "SELECT version FROM evidence_versions WHERE file_id=? AND source=? AND origin=?",
                (file_id, source.value, origin),
            ).fetchone()
        return int(row["version"]) if row else None

    def restamp_evidence_version(self, file_id: int, source: Source, origin: str, version: int) -> None:
        """Record one lookup's stored answer, left as it is, as made with ``version``.

        Args:
            file_id: The file.
            source: The source the answer is stored under.
            origin: The lookup key.
            version: The version it now counts as.
        """
        with self._tx(season_reads_unchanged=source in SERVER_SOURCES) as conn:
            conn.execute(
                "UPDATE evidence_versions SET version=? WHERE file_id=? AND source=? AND origin=?",
                (version, file_id, source.value, origin),
            )

    @read_memoised
    def evidence_fetched_at(self, file_id: int, source: Source, origin: str = "") -> datetime | None:
        """When a source was last looked up for this file (None = never)."""
        with self._reading() as conn:
            row = conn.execute(
                "SELECT MAX(fetched_at) AS t FROM evidence WHERE file_id=? AND source=? AND origin=?",
                (file_id, source.value, origin),
            ).fetchone()
        return datetime.fromisoformat(row["t"]) if row and row["t"] else None

    def _evidence_query(self, file_id: int) -> list[sqlite3.Row]:
        with self._reading() as conn:
            return conn.execute("SELECT * FROM evidence WHERE file_id=? ORDER BY id", (file_id,)).fetchall()

    @read_memoised
    def evidence_rows(self, file_id: int) -> list[EvidenceRow]:
        """Every evidence row for a file, including empty lookups."""
        return [
            EvidenceRow(
                source=Source(r["source"]),
                origin=r["origin"],
                type=MarkerType(r["type"]) if r["type"] else None,
                start_ms=r["start_ms"],
                end_ms=r["end_ms"],
                confidence=r["confidence"],
                detail=r["detail"],
                fetched_at=r["fetched_at"],
                label=r["label"] or "",
                state=stored_state(r),
            )
            for r in self._evidence_query(file_id)
        ]

    @read_memoised
    def get_evidence(self, file_id: int) -> list[Candidate]:
        """Candidates for the decision rules (empty lookups excluded)."""
        return [
            row_candidate(r)
            for r in self._evidence_query(file_id)
            if r["type"] is not None and r["start_ms"] is not None
        ]

    @read_memoised
    def get_detector_run(self, file_id: int, source: Source) -> str | None:
        """The signature a local detector's stored answer for a file was based on, or None."""
        with self._reading() as conn:
            r = conn.execute(
                "SELECT signature FROM detector_runs WHERE file_id=? AND source=?", (file_id, source.value)
            ).fetchone()
        return r["signature"] if r else None

    @read_memoised
    def get_detector_steps(self, file_id: int, source: Source) -> frozenset[str] | None:
        """The steps a local detector's stored answer for a file went through (``changes.Step``), or None when they
        weren't saved with it."""
        with self._reading() as conn:
            r = conn.execute(
                "SELECT steps FROM detector_runs WHERE file_id=? AND source=?", (file_id, source.value)
            ).fetchone()
        return steps_from_text(r["steps"]) if r else None

    @read_memoised
    def get_detector_failure(self, file_id: int, source: Source) -> str | None:
        """The signature a local detector's last failed attempt for a file was based on, or None."""
        with self._reading() as conn:
            r = conn.execute(
                "SELECT signature FROM detector_failures WHERE file_id=? AND source=?", (file_id, source.value)
            ).fetchone()
        return r["signature"] if r else None

    def set_detector_failure(self, file_id: int, source: Source, signature: str) -> None:
        """Record what a local detector's failed attempt for a file was based on (replaces the previous one)."""
        with self._tx() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO detector_failures (file_id, source, signature, failed_at) VALUES (?,?,?,?)",
                (file_id, source.value, signature, self._now()),
            )

    @read_memoised
    def get_frame_rate(self, file_id: int) -> tuple[bool, float | None]:
        """A file's video frame rate as ffprobe read it from the file as its row is now.

        Returns:
            ``(stored, frame_rate)``: whether the file was probed for it with its current identity, and the rate (None:
            it has none).
        """
        with self._reading() as conn:
            r = conn.execute(
                "SELECT r.frame_rate FROM frame_rates r JOIN files f ON f.id = r.file_id "
                "AND f.size = r.size AND f.mtime_ns = r.mtime_ns WHERE r.file_id=?",
                (file_id,),
            ).fetchone()
        return (False, None) if r is None else (True, r["frame_rate"])

    def set_frame_rate(self, file_id: int, frame_rate: float | None, *, identity: tuple[int, int]) -> bool:
        """Store a file's video frame rate as ffprobe read it. A rate other than the stored one (a first one
        included) drops the file's cached season pairs: they may have been matched at another speed.

        Args:
            file_id: The file.
            frame_rate: The rate, None when it has none.
            identity: ``(size, mtime_ns)`` of the file as it was probed.

        Returns:
            False (nothing stored) when the file's row has another identity now: it was replaced while it was probed.
        """
        with self._tx() as conn:
            row = conn.execute("SELECT size, mtime_ns FROM files WHERE id=?", (file_id,)).fetchone()
            if row is None or (row["size"], row["mtime_ns"]) != tuple(identity):
                return False
            self._write_frame_rate(conn, file_id, identity, frame_rate)
        return True

    @staticmethod
    def _write_frame_rate(
        conn: sqlite3.Connection, file_id: int, identity: tuple[int, int], frame_rate: float | None
    ) -> None:
        old = conn.execute("SELECT size, mtime_ns, frame_rate FROM frame_rates WHERE file_id=?", (file_id,)).fetchone()
        if old is None or (old["size"], old["mtime_ns"], old["frame_rate"]) != (*identity, frame_rate):
            conn.execute("DELETE FROM season_pair_runs WHERE file_a=? OR file_b=?", (file_id, file_id))
        conn.execute(
            "INSERT OR REPLACE INTO frame_rates (file_id, size, mtime_ns, frame_rate) VALUES (?,?,?,?)",
            (file_id, *identity, frame_rate),
        )
