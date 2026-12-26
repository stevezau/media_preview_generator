"""Decided, locked and user-set markers, and what each decision was."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable, Mapping, Sequence
from dataclasses import replace

from .decide_model import DecisionStatus, TypeDecision
from .models import Marker, MarkerType, ordered_spans, spans_problem
from .store_base import StoreBase, read_memoised
from .store_rows import DecisionRow, decision_status

# The reason stored (and shown) for a type the user locked in the Inspector. `decide.decide()` writes the same words
# for a locked marker on the next run; `test_store.py` pins the two together so a save and a run never disagree.
LOCKED_BY_USER = "locked by user"
# The reason a just-unlocked type carries until the next detection run decides it again (`unlock_markers`).
UNLOCKED_PENDING = "unlocked; the next job decides this type again"


class DecisionsMixin(StoreBase):
    """Decisions and markers."""

    def save_decisions(
        self, file_id: int, decisions: dict[MarkerType, TypeDecision], *, settings_fingerprint: str
    ) -> None:
        """Store decisions; DECIDED writes the type's spans, anything else removes its unlocked spans.

        Raises:
            ValueError: A decided type's spans fail :func:`spans_problem`; nothing of the file is saved.
        """
        for mtype, d in decisions.items():
            if d.status is DecisionStatus.DECIDED and (problem := spans_problem(mtype, d.markers)):
                raise ValueError(f"Couldn't store the {mtype.value} decision: {problem}")
        now = self._now()
        with self._tx() as conn:
            for mtype, d in decisions.items():
                locked = conn.execute(
                    "SELECT 1 FROM markers WHERE file_id=? AND type=? AND locked=1", (file_id, mtype.value)
                ).fetchone()
                proposed = d.proposed
                conn.execute(
                    "INSERT OR REPLACE INTO decisions (file_id, type, status, reason, proposed_start_ms, "
                    "proposed_end_ms, settings_fingerprint, decided_at, decided_by, told_by_others) "
                    "VALUES (?,?,?,?,?,?,?,?,?,?)",
                    (
                        file_id,
                        mtype.value,
                        d.status.value,
                        d.reason,
                        proposed.start_ms if proposed else None,
                        proposed.end_ms if proposed else None,
                        settings_fingerprint,
                        now,
                        json.dumps(list(proposed.decided_by) if proposed else []),
                        int(d.told_by_others),
                    ),
                )
                if locked:
                    continue
                conn.execute("DELETE FROM markers WHERE file_id=? AND type=? AND locked=0", (file_id, mtype.value))
                if d.status is DecisionStatus.DECIDED:
                    conn.executemany(
                        "INSERT INTO markers (file_id, type, start_ms, end_ms, decided_by, locked, updated_at) "
                        "VALUES (?,?,?,?,?,0,?)",
                        [
                            (file_id, mtype.value, m.start_ms, m.end_ms, json.dumps(list(m.decided_by)), now)
                            for m in d.markers
                        ],
                    )

    def _markers(self, file_id: int, locked_only: bool) -> dict[MarkerType, tuple[Marker, ...]]:
        sql = "SELECT * FROM markers WHERE file_id=?" + (" AND locked=1" if locked_only else "") + " ORDER BY start_ms"
        with self._reading() as conn:
            rows = conn.execute(sql, (file_id,)).fetchall()
        out: dict[MarkerType, list[Marker]] = {}
        for r in rows:
            mtype = MarkerType(r["type"])
            marker = Marker(mtype, r["start_ms"], r["end_ms"], tuple(json.loads(r["decided_by"])), bool(r["locked"]))
            out.setdefault(mtype, []).append(marker)
        return {mtype: tuple(spans) for mtype, spans in out.items()}

    def get_markers(self, file_id: int) -> dict[MarkerType, tuple[Marker, ...]]:
        """Desired markers (decided + locked) for a file, each type's spans in start order."""
        return self._markers(file_id, locked_only=False)

    @read_memoised
    def get_locked(self, file_id: int) -> dict[MarkerType, tuple[Marker, ...]]:
        """User-locked markers for a file, each type's spans in start order."""
        return self._markers(file_id, locked_only=True)

    @staticmethod
    def _write_lock(conn: sqlite3.Connection, file_id: int, markers: Sequence[Marker], now: str) -> None:
        """Replace every row of the spans' type with them, locked."""
        conn.execute("DELETE FROM markers WHERE file_id=? AND type=?", (file_id, markers[0].type.value))
        conn.executemany(
            "INSERT INTO markers (file_id, type, start_ms, end_ms, decided_by, locked, updated_at, locked_at) "
            "VALUES (?,?,?,?,?,1,?,?)",
            [(file_id, m.type.value, m.start_ms, m.end_ms, json.dumps(list(m.decided_by)), now, now) for m in markers],
        )

    def save_user_markers(
        self, file_id: int, markers: Iterable[Marker], *, settings_fingerprint: str
    ) -> dict[MarkerType, tuple[Marker, ...]]:
        """Lock the user's own markers and record each type as decided by them, in one transaction.

        The whole save lands or none of it does, and it lands before any server is contacted so a
        publish that fails can never lose the edit. The decision row is rewritten to
        :data:`LOCKED_BY_USER` so the Inspector and the Season view show the lock straight away, with the
        same words the next detection run writes for a locked type. The proposal the lock replaces is dropped for the
        same reason: a run's own decision for a locked type carries none, so keeping it would make the row flip back
        on the next run.

        Args:
            file_id: The file's row id.
            markers: The markers to lock: every span of each type the user saved, which replaces all of that type's
                stored spans.
            settings_fingerprint: ``GlobalMarkersSettings.detection_fingerprint()`` right now, so the next run doesn't
                rewrite these rows only because their fingerprint was stale.

        Returns:
            The locked spans by type, as stored, each type's in start order.

        Raises:
            ValueError: A type's spans fail :func:`spans_problem` (the message says how); nothing is saved.
        """
        grouped: dict[MarkerType, list[Marker]] = {}
        for m in markers:
            grouped.setdefault(m.type, []).append(replace(m, locked=True))
        saved = {mtype: ordered_spans(spans) for mtype, spans in grouped.items()}
        for mtype, spans in saved.items():
            if problem := spans_problem(mtype, spans):
                raise ValueError(problem)
        now = self._now()
        with self._tx() as conn:
            for mtype, spans in saved.items():
                self._write_lock(conn, file_id, spans, now)
                conn.execute(
                    "INSERT OR REPLACE INTO decisions (file_id, type, status, reason, proposed_start_ms, "
                    "proposed_end_ms, settings_fingerprint, decided_at, decided_by) "
                    "VALUES (?,?,?,?,NULL,NULL,?,?,'[]')",
                    (file_id, mtype.value, DecisionStatus.DECIDED.value, LOCKED_BY_USER, settings_fingerprint, now),
                )
        return saved

    def unlock_markers(self, file_id: int, types: Iterable[MarkerType]) -> frozenset[MarkerType]:
        """Drop the user's lock on these types and leave each undecided until the next run decides it.

        The stored decision can't be restored here — a locked type's row says "locked by user", not what detection had
        found — so the type is left with no answer and a stale fingerprint, which makes the next run re-decide and
        re-publish it. What the servers still show is left alone on purpose: the next run replaces it.

        Args:
            file_id: The file's row id.
            types: The marker types to unlock.

        Returns:
            The types that were actually locked (the rest were already unlocked or absent).
        """
        now = self._now()
        unlocked: set[MarkerType] = set()
        with self._tx() as conn:
            for mtype in types:
                cur = conn.execute(
                    "DELETE FROM markers WHERE file_id=? AND type=? AND locked=1", (file_id, mtype.value)
                )
                if not cur.rowcount:
                    continue
                unlocked.add(mtype)
                # An empty fingerprint never equals a real one, so `_decisions_changed` always re-saves this type.
                conn.execute(
                    "INSERT OR REPLACE INTO decisions (file_id, type, status, reason, proposed_start_ms, "
                    "proposed_end_ms, settings_fingerprint, decided_at, decided_by) "
                    "VALUES (?,?,?,?,NULL,NULL,'',?,'[]')",
                    (file_id, mtype.value, DecisionStatus.NO_EVIDENCE.value, UNLOCKED_PENDING, now),
                )
        return frozenset(unlocked)

    def locked_at(self, file_id: int) -> dict[MarkerType, str]:
        """When the user locked each locked marker of a file, by type (rows locked before this column are left out)."""
        with self._reading() as conn:
            rows = conn.execute(
                "SELECT type, locked_at FROM markers WHERE file_id=? AND locked=1 AND locked_at IS NOT NULL",
                (file_id,),
            ).fetchall()
        return {MarkerType(r["type"]): r["locked_at"] for r in rows}

    def get_decisions(self, file_id: int) -> dict[MarkerType, DecisionRow]:
        """Stored decisions by type."""
        with self._reading() as conn:
            rows = conn.execute("SELECT * FROM decisions WHERE file_id=?", (file_id,)).fetchall()
        return {
            MarkerType(r["type"]): DecisionRow(
                MarkerType(r["type"]),
                decision_status(r["status"]),
                r["reason"],
                r["proposed_start_ms"],
                r["proposed_end_ms"],
                r["settings_fingerprint"],
                r["decided_at"],
                tuple(json.loads(r["decided_by"] or "[]")),
                bool(r["told_by_others"]),
                tuple(json.loads(r["answers"] or "[]")),
            )
            for r in rows
        }

    def save_answers(
        self, file_id: int, answers: Mapping[MarkerType, list[dict]], *, stored: Mapping[MarkerType, DecisionRow]
    ) -> None:
        """Store what each type's decision made of the file's answers. The decision and its time stay as they are.

        Args:
            file_id: The file.
            answers: One type's answers each.
            stored: The file's decision rows as they are now, so an unchanged check costs no write and no second read;
                empty after :meth:`save_decisions`, which clears every type's answers.
        """
        held = {mtype: list(row.answers) for mtype, row in stored.items()}
        changed = [(json.dumps(a), file_id, mtype.value) for mtype, a in answers.items() if held.get(mtype, []) != a]
        if not changed:
            return
        with self._tx(season_reads_unchanged=True) as conn:
            conn.executemany("UPDATE decisions SET answers=? WHERE file_id=? AND type=?", changed)

    def get_intro_chapter_limit(self, file_id: int) -> tuple[bool, int | None]:
        """The season intro-chapter limit a file's last decisions used.

        Returns:
            ``(stored, limit_ms)``: whether one was stored, and the limit (None: no limit applied).
        """
        with self._reading() as conn:
            r = conn.execute("SELECT limit_ms FROM intro_chapter_limits WHERE file_id=?", (file_id,)).fetchone()
        return (False, None) if r is None else (True, r["limit_ms"])

    def set_intro_chapter_limit(self, file_id: int, limit_ms: int | None) -> None:
        """Record the season intro-chapter limit a file's decisions were just made with."""
        with self._tx() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO intro_chapter_limits (file_id, limit_ms, decided_at) VALUES (?,?,?)",
                (file_id, limit_ms, self._now()),
            )
