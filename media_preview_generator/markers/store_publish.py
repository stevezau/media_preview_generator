"""What was sent to each server, what is left on its items, and what Check servers is due to run."""

from __future__ import annotations

import json
import sqlite3
from collections.abc import Iterable, Sequence
from datetime import datetime, timedelta

from ..marker_types import SERVER_SOURCES, Marker, MarkerType
from .decide_model import DecisionStatus
from .outcomes import is_kept_own
from .store_base import StoreBase
from .store_rows import SERVER_SOURCE_VALUES, ItemPublishStateRow, KeptOwnFile, PublishStateRow, decision_said

# A file Check servers took for a server isn't taken for it again sooner (it may not have run: gone from disk,
# cancelled).
_RECHECK_TAKEN_AGAIN = timedelta(days=1)


class PublishMixin(StoreBase):
    """Publish state."""

    def set_publish_state(
        self,
        file_id: int,
        server_id: str,
        *,
        item_id: str | None,
        markers: list[Marker] | None,
        status: str,
        message: str = "",
    ) -> None:
        """Record a publish attempt. ``markers=None`` keeps the last successfully published set."""
        now = self._now()
        with self._tx() as conn:
            if markers is None:
                prev = conn.execute(
                    "SELECT markers_json FROM publish_state WHERE file_id=? AND server_id=?", (file_id, server_id)
                ).fetchone()
                markers_json = prev["markers_json"] if prev else "[]"
            else:
                markers_json = self._markers_to_json(markers)
            conn.execute(
                "INSERT OR REPLACE INTO publish_state (file_id, server_id, item_id, markers_json, status, message, "
                "updated_at) VALUES (?,?,?,?,?,?,?)",
                (file_id, server_id, item_id, markers_json, status, message, now),
            )

    @staticmethod
    def _markers_to_json(markers: Iterable[Marker]) -> str:
        return json.dumps([[m.type.value, m.start_ms, m.end_ms, list(m.decided_by), m.locked] for m in markers])

    @staticmethod
    def _shown(markers_json: str) -> list[tuple[MarkerType, int, int]]:
        return [(m.type, m.start_ms, m.end_ms) for m in PublishMixin._markers_from_json(markers_json)]

    @staticmethod
    def _markers_from_json(text: str | None) -> tuple[Marker, ...]:
        return tuple(
            Marker(MarkerType(t), start, end, tuple(by), bool(locked))
            for t, start, end, by, locked in json.loads(text or "[]")
        )

    @staticmethod
    def _publish_row(r: sqlite3.Row) -> PublishStateRow:
        markers = PublishMixin._markers_from_json(r["markers_json"])
        return PublishStateRow(r["server_id"], r["item_id"], markers, r["status"], r["message"], r["updated_at"])

    def get_publish_state(self, file_id: int, server_id: str) -> PublishStateRow | None:
        """Last publish record for one server."""
        with self._reading() as conn:
            r = conn.execute(
                "SELECT * FROM publish_state WHERE file_id=? AND server_id=?", (file_id, server_id)
            ).fetchone()
        return self._publish_row(r) if r else None

    def publish_states(self, file_id: int) -> list[PublishStateRow]:
        """Publish records for every server, sorted by server id."""
        with self._reading() as conn:
            rows = conn.execute("SELECT * FROM publish_state WHERE file_id=? ORDER BY server_id", (file_id,)).fetchall()
        return [self._publish_row(r) for r in rows]

    def set_server_kind(self, file_id: int, kind: str) -> None:
        """Remember the kind an owning server reported for a file (cleared when the file changes).

        Args:
            file_id: The file.
            kind: ``movie``, ``episode`` or ``unknown``.
        """
        with self._tx() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO server_kinds (file_id, kind, confirmed_at) VALUES (?,?,?)",
                (file_id, kind, self._now()),
            )

    def get_server_kind(self, file_id: int) -> str | None:
        """The kind a server reported for this version of the file, or None when none has."""
        with self._reading() as conn:
            row = conn.execute("SELECT kind FROM server_kinds WHERE file_id=?", (file_id,)).fetchone()
        return row["kind"] if row else None

    def get_item_publish_state(self, server_id: str, item_id: str) -> ItemPublishStateRow | None:
        """What this app last left on a server item, or None when it never published there."""
        with self._reading(snapshot=True) as conn:
            r = conn.execute(
                "SELECT * FROM item_publish_state WHERE server_id=? AND item_id=?", (server_id, item_id)
            ).fetchone()
            if r is None:
                return None
            kept = self._kept_types(conn, server_id, item_id)
            files_row = conn.execute(
                "SELECT files_json FROM item_versions WHERE server_id=? AND item_id=?", (server_id, item_id)
            ).fetchone()
        item_files = tuple(json.loads(files_row["files_json"])) if files_row else None
        return ItemPublishStateRow(
            r["server_id"],
            r["item_id"],
            self._markers_from_json(r["markers_json"]),
            r["status"],
            r["version"],
            r["updated_at"],
            kept,
            item_files,
        )

    @staticmethod
    def _kept_types(conn: sqlite3.Connection, server_id: str, item_id: str) -> frozenset[MarkerType]:
        rows = conn.execute(
            "SELECT type FROM item_kept_types WHERE server_id=? AND item_id=?", (server_id, item_id)
        ).fetchall()
        return frozenset(MarkerType(r["type"]) for r in rows)

    def set_item_publish_state(
        self,
        server_id: str,
        item_id: str,
        markers: list[Marker] | None,
        status: str,
        *,
        kept_types: Iterable[MarkerType] | None = None,
        item_files: Iterable[str] | None = None,
    ) -> int:
        """Record what is ours on a server item after a publish attempt.

        ``version`` goes up only when the status or what the server shows changes: markers compare by (type, start,
        end), so versions that agree on the times but were decided by different sources don't bump it for each other.
        The version doesn't stop two versions that show different times from rewriting the item in turn; the Plex
        publisher keeps the previous times when every version agrees with them.

        An item whose last write didn't land leaves ``published_items``, whatever it showed before: what the server
        still shows isn't what was decided since. ``failed_items_due`` has Check servers send it again.

        Args:
            server_id: The server.
            item_id: The server's item id.
            markers: Ours on the item now (sorted by start when stored); None keeps the markers recorded before (a
                failed write), or none for a new row.
            status: ``written``, ``not_written`` (a write that changed nothing), ``failed`` (one that may have left
                part of it, which a later ``not_written`` doesn't undo), or ``gone`` (the server no longer has the
                item; ``mark_item_gone``).
            kept_types: Types whose rows on the item are the server's own and kept there; None keeps the recorded
                ones. A change bumps the version like a change of markers.
            item_files: The item's version files the write computed the set for; None keeps the recorded ones.
                Recording them never bumps the version.

        Returns:
            The row's version.
        """
        now = self._now()
        with self._tx() as conn:
            if item_files is not None:
                conn.execute(
                    "INSERT OR REPLACE INTO item_versions (server_id, item_id, files_json) VALUES (?,?,?)",
                    (server_id, item_id, json.dumps(sorted(item_files))),
                )
            row = conn.execute(
                "SELECT markers_json, status, version FROM item_publish_state WHERE server_id=? AND item_id=?",
                (server_id, item_id),
            ).fetchone()
            if markers is None:
                markers_json = row["markers_json"] if row else "[]"
            else:
                markers_json = self._markers_to_json(sorted(markers, key=lambda m: (m.start_ms, m.type.value)))
            if status == "not_written" and row is not None and row["status"] == "failed":
                status = "failed"
            kept_before = self._kept_types(conn, server_id, item_id)
            kept = kept_before if kept_types is None else frozenset(kept_types)
            if (
                row is not None
                and row["status"] == status
                and self._shown(row["markers_json"]) == self._shown(markers_json)
                and kept == kept_before
            ):
                return int(row["version"])
            version = int(row["version"]) + 1 if row else 1
            conn.execute(
                "INSERT OR REPLACE INTO item_publish_state (server_id, item_id, markers_json, status, version, "
                "updated_at) VALUES (?,?,?,?,?,?)",
                (server_id, item_id, markers_json, status, version, now),
            )
            if kept != kept_before:
                conn.execute("DELETE FROM item_kept_types WHERE server_id=? AND item_id=?", (server_id, item_id))
                conn.executemany(
                    "INSERT INTO item_kept_types (server_id, item_id, type) VALUES (?,?,?)",
                    [(server_id, item_id, mtype.value) for mtype in sorted(kept, key=lambda t: t.value)],
                )
        return version

    def published_to_item(self, server_id: str, item_id: str) -> bool:
        """Whether our markers are (or may still be) on this server item, from any file's publish.

        Plex shows one marker set per item across all its versions, and its markers can't be told apart from ours, so
        a version that was never published itself must still not read them back as a second opinion. An item whose
        types are all kept as Plex's own counts too: a kept type can still hold a marker of ours.
        """
        row = self.get_item_publish_state(server_id, item_id)
        return bool(row and (row.markers or row.kept_types))

    def published_items(self, server_id: str) -> list[ItemPublishStateRow]:
        """Server items where this app's last write succeeded and left markers of ours, kept the server's own, or
        left a type to the server's own marker without deciding it (``ItemPublishStateRow.kept_own``, whose files the
        caller checks on disk).

        Args:
            server_id: The server.

        Returns:
            The items' rows, by item id (text order).
        """
        with self._reading(snapshot=True) as conn:
            rows = conn.execute(
                "SELECT * FROM item_publish_state WHERE server_id=? AND status='written' ORDER BY item_id", (server_id,)
            ).fetchall()
            kept: dict[str, set[MarkerType]] = {}
            for r in conn.execute("SELECT item_id, type FROM item_kept_types WHERE server_id=?", (server_id,)):
                kept.setdefault(r["item_id"], set()).add(MarkerType(r["type"]))
            files = {
                r["item_id"]: tuple(json.loads(r["files_json"]))
                for r in conn.execute("SELECT item_id, files_json FROM item_versions WHERE server_id=?", (server_id,))
            }
            kept_own_rows = [
                r
                for r in conn.execute(
                    "SELECT p.item_id, d.type, d.reason, d.rule, d.notes, d.shortening_servers, f.canonical_path, "
                    "f.size, f.mtime_ns FROM publish_state p "
                    "JOIN decisions d ON d.file_id = p.file_id JOIN files f ON f.id = p.file_id "
                    "WHERE p.server_id=? AND p.item_id IS NOT NULL AND d.status=?",
                    (server_id, DecisionStatus.DISABLED.value),
                )
                if is_kept_own(DecisionStatus.DISABLED, decision_said(r).rule)
            ]
        own: dict[str, list[KeptOwnFile]] = {}
        for r in kept_own_rows:
            file = KeptOwnFile(MarkerType(r["type"]), r["canonical_path"], r["size"], r["mtime_ns"])
            own.setdefault(r["item_id"], []).append(file)
        out = []
        for r in rows:
            markers = self._markers_from_json(r["markers_json"])
            kept_types = frozenset(kept.get(r["item_id"], ()))
            kept_own = tuple(own.get(r["item_id"], ()))
            if markers or kept_types or kept_own:
                out.append(
                    ItemPublishStateRow(
                        r["server_id"],
                        r["item_id"],
                        markers,
                        r["status"],
                        r["version"],
                        r["updated_at"],
                        kept_types,
                        files.get(r["item_id"]),
                        kept_own=kept_own,
                    )
                )
        return out

    def failed_items_due(
        self, server_ids: Iterable[str], *, now: datetime, after: Sequence[timedelta]
    ) -> list[tuple[str, str]]:
        """Server items whose last publish failed and whose next Check servers retry is due.

        The n-th retry is due once ``after[n]`` has passed since the failure or the retry before it; none after
        ``len(after)`` retries. A publish that succeeds, or fails again after one that did, starts the count over (the
        item row's version changes; a failure repeated on a retry doesn't change it).

        Args:
            server_ids: The servers.
            now: The current time.
            after: The backoff steps.

        Returns:
            ``(server_id, item_id)`` pairs, items never retried first, then the longest waiting.
        """
        ids = sorted(set(server_ids))
        if not ids or not after:
            return []
        marks = ",".join("?" * len(ids))
        with self._reading() as conn:
            rows = conn.execute(
                "SELECT i.server_id, i.item_id, i.updated_at, r.retries, r.retried_at FROM item_publish_state i "
                "LEFT JOIN failed_item_retries r ON r.server_id = i.server_id AND r.item_id = i.item_id "
                "AND r.item_version = i.version "
                f"WHERE i.status IN ('failed', 'not_written') AND i.server_id IN ({marks})",
                ids,
            ).fetchall()
        due = []
        for r in rows:
            retries = int(r["retries"] or 0)
            since = max(r["updated_at"], r["retried_at"] or "")
            if retries < len(after) and datetime.fromisoformat(since) < now - after[retries]:
                due.append((retries > 0, since, r["server_id"], r["item_id"]))
        return [(server_id, item_id) for _, _, server_id, item_id in sorted(due)]

    def record_failed_item_retries(self, pairs: Iterable[tuple[str, str]], *, listed_at: str | None = None) -> None:
        """Count one Check servers retry now for each of these ``(server_id, item_id)`` failed items.

        Args:
            pairs: The items.
            listed_at: When the Check servers run whose file ran listed them (ISO time): an item already counted since
                then isn't counted again (another of its files ran first, or a run revived after a restart ran the file
                again). None counts every item.
        """
        now = self._now()
        with self._tx() as conn:
            for server_id, item_id in pairs:
                conn.execute(
                    "INSERT INTO failed_item_retries (server_id, item_id, item_version, retries, retried_at) "
                    "SELECT server_id, item_id, version, 1, ? FROM item_publish_state WHERE server_id=? AND item_id=? "
                    "ON CONFLICT(server_id, item_id) DO UPDATE SET retries = CASE WHEN "
                    "failed_item_retries.item_version = excluded.item_version THEN failed_item_retries.retries + 1 "
                    "ELSE 1 END, item_version = excluded.item_version, retried_at = excluded.retried_at "
                    "WHERE ? IS NULL OR failed_item_retries.retried_at < ?",
                    (now, server_id, item_id, listed_at, listed_at),
                )

    def files_for_item(self, server_id: str, item_id: str) -> list[str]:
        """Local files whose last publish to this server went to this item.

        Args:
            server_id: The server.
            item_id: The server's item id.

        Returns:
            Their canonical paths, sorted.
        """
        with self._reading() as conn:
            rows = conn.execute(
                "SELECT f.canonical_path FROM publish_state p JOIN files f ON f.id = p.file_id "
                "WHERE p.server_id=? AND p.item_id=? ORDER BY f.canonical_path",
                (server_id, item_id),
            ).fetchall()
        return [r["canonical_path"] for r in rows]

    def files_with_undelivered_locks(self, server_ids: Iterable[str]) -> list[tuple[str, str]]:
        """Files with a marker the user locked whose last publish to one of these servers didn't land.

        ``failed`` (the write or the publish deadline failed), ``skipped`` (the server couldn't take markers then:
        down, plugin missing) and ``waiting`` (not indexed yet, no answer, its Plex database node away) all mean the
        user's edit never reached the server. A Plex item whose other versions haven't agreed yet is ``waiting`` too: it
        costs one more check a run, and is written once they agree.

        Args:
            server_ids: The servers to look at.

        Returns:
            ``(canonical_path, server_id)`` pairs, the longest untried first (every attempt rewrites the publish row,
            a skipped one too), then by path and server.
        """
        ids = sorted(set(server_ids))
        if not ids:
            return []
        marks = ",".join("?" * len(ids))
        with self._reading() as conn:
            rows = conn.execute(
                "SELECT DISTINCT f.canonical_path, p.server_id FROM markers m "
                "JOIN files f ON f.id = m.file_id JOIN publish_state p ON p.file_id = m.file_id "
                f"WHERE m.locked=1 AND p.status IN ('failed','skipped','waiting') AND p.server_id IN ({marks}) "
                "AND f.missing_since IS NULL ORDER BY p.updated_at, f.canonical_path, p.server_id",
                ids,
            ).fetchall()
        return [(r["canonical_path"], r["server_id"]) for r in rows]

    def server_rechecks_due(
        self, server_ids: Iterable[str], *, now: datetime, after: Sequence[timedelta], limit: int
    ) -> list[tuple[str, str]]:
        """Decided files due to have a server asked again for its own markers. Nothing is written: a Check servers run
        marks what it took once the file ran (``mark_server_rechecks_taken``), so a run that ends first leaves it due.

        A file qualifies for a server when its credits or preview are decided (the types a server's own markers can
        shorten), nothing of ours is on the server item it last published to, and that server's
        stored answer for it is empty (or unusable) and old enough: at least ``after[n]`` old after ``n`` re-reads
        without markers (counted from the last re-read that failed, when that is later), never once it was read again
        ``len(after)`` times. A file taken for a server in the last day
        isn't taken again for it. Pairs never taken come first, then the least recently taken, then the oldest answers.

        Args:
            server_ids: Servers whose answers count.
            now: The current time.
            after: How old the answer must be before each re-read (the backoff steps).
            limit: Most (file, server) pairs.

        Returns:
            ``(canonical_path, server_id)`` pairs in that order.
        """
        ids = sorted(set(server_ids))
        if not ids or limit <= 0 or not after:
            return []
        steps = " ".join("WHEN ? THEN ?" for _ in after)
        marks = ",".join("?" * len(ids))
        with self._reading() as conn:
            rows = conn.execute(
                "WITH answers AS ("
                "  SELECT file_id, origin AS server_id, MAX(fetched_at) AS fetched_at FROM evidence"
                f"  WHERE source IN (?, ?) AND origin IN ({marks})"
                "  GROUP BY origin, file_id HAVING COUNT(type) = 0"
                ") "
                "SELECT a.file_id, a.server_id, f.canonical_path FROM answers a "
                "JOIN files f ON f.id = a.file_id "
                "LEFT JOIN server_marker_rereads r ON r.file_id = a.file_id AND r.server_id = a.server_id "
                "WHERE f.missing_since IS NULL AND MAX(a.fetched_at, COALESCE(r.failed_reread_at, '')) "
                f"< (CASE COALESCE(r.rereads, 0) {steps} END) "
                "AND (r.taken_at IS NULL OR r.taken_at < ?) "
                "AND EXISTS (SELECT 1 FROM decisions d WHERE d.file_id = a.file_id AND d.status = ? "
                "            AND d.type IN (?, ?)) "
                "AND NOT EXISTS (SELECT 1 FROM publish_state p WHERE p.file_id = a.file_id "
                "                AND p.server_id = a.server_id AND p.markers_json != '[]') "
                "AND NOT EXISTS (SELECT 1 FROM publish_state p JOIN item_publish_state i "
                "                ON i.server_id = p.server_id AND i.item_id = p.item_id "
                "                WHERE p.file_id = a.file_id AND p.server_id = a.server_id "
                "                AND (i.markers_json != '[]' OR EXISTS (SELECT 1 FROM item_kept_types k "
                "                     WHERE k.server_id = i.server_id AND k.item_id = i.item_id))) "
                "ORDER BY r.taken_at IS NOT NULL, r.taken_at, a.fetched_at, f.canonical_path LIMIT ?",
                (
                    *SERVER_SOURCE_VALUES,
                    *ids,
                    *(value for n, step in enumerate(after) for value in (n, (now - step).isoformat())),
                    (now - _RECHECK_TAKEN_AGAIN).isoformat(),
                    DecisionStatus.DECIDED.value,
                    MarkerType.CREDITS.value,
                    MarkerType.PREVIEW.value,
                    int(limit),
                ),
            ).fetchall()
        return [(r["canonical_path"], r["server_id"]) for r in rows]

    def mark_server_rechecks_taken(self, pairs: Iterable[tuple[str, str]]) -> None:
        """Remember that Check servers took these ``(canonical_path, server_id)`` pairs now (``server_rechecks_due``).

        After their file ran, or at once for a file no run can check (gone from disk, not in that server's library), so
        it takes its turn behind the rest. A pair whose server's answer has markers by now (the run's re-read found
        some) keeps nothing, like any answer with markers.
        """
        marks = ",".join("?" * len(SERVER_SOURCES))
        now = self._now()
        with self._tx() as conn:
            conn.executemany(
                "INSERT INTO server_marker_rereads (file_id, server_id, taken_at) "
                "SELECT f.id, ?, ? FROM files f WHERE f.canonical_path = ? AND ("
                "  SELECT COUNT(*) > 0 AND COUNT(e.type) = 0 FROM evidence e"
                f"  WHERE e.file_id = f.id AND e.origin = ? AND e.source IN ({marks})"
                ") ON CONFLICT(file_id, server_id) DO UPDATE SET taken_at = excluded.taken_at",
                [(server_id, now, path, server_id, *SERVER_SOURCE_VALUES) for path, server_id in pairs],
            )

    def server_recheck_due(self, file_id: int, server_id: str, *, now: datetime, after: Sequence[timedelta]) -> bool:
        """Whether a server's stored answer for a file is empty and due to be read again (``server_rechecks_due``).

        Args:
            file_id: The file.
            server_id: The server.
            now: The current time.
            after: The backoff steps.

        Returns:
            True when every stored row is empty and the answer (or the last failed re-read) is older than the step its
            re-reads so far reached.
        """
        marks = ",".join("?" * len(SERVER_SOURCES))
        with self._reading(snapshot=True) as conn:
            stored, typed, fetched = conn.execute(
                "SELECT COUNT(*), COUNT(type), MAX(fetched_at) FROM evidence "
                f"WHERE file_id=? AND origin=? AND source IN ({marks})",
                (file_id, server_id, *SERVER_SOURCE_VALUES),
            ).fetchone()
            row = conn.execute(
                "SELECT rereads, failed_reread_at FROM server_marker_rereads WHERE file_id=? AND server_id=?",
                (file_id, server_id),
            ).fetchone()
        rereads = int(row["rereads"]) if row else 0
        if not stored or typed or rereads >= len(after):
            return False
        answered = max(fetched, (row["failed_reread_at"] if row else None) or "")
        return datetime.fromisoformat(answered) < now - after[rereads]

    def mark_item_gone(self, server_id: str, item_id: str) -> None:
        """Take a server item that no longer exists there out of ``published_items`` until this app writes it again.

        Its row keeps what was ours on it; the status becomes ``gone`` (a new version, so the next publish of any file
        to that item writes instead of trusting its basis). Only a ``written`` row changes.
        """
        with self._tx() as conn:
            conn.execute(
                "UPDATE item_publish_state SET status='gone', version=version+1, updated_at=? "
                "WHERE server_id=? AND item_id=? AND status='written'",
                (self._now(), server_id, item_id),
            )

    def count_failed_server_reread(self, file_id: int, server_id: str) -> None:
        """Count a Check servers re-read of a stored answer that failed (an unreadable read, another cut on the item).

        The stored answer stays; the re-read moves the backoff on like one that stayed empty (``server_rechecks_due``).

        Args:
            file_id: The file.
            server_id: The server whose read failed.
        """
        now = self._now()
        with self._tx() as conn:
            conn.execute(
                "INSERT INTO server_marker_rereads (file_id, server_id, rereads, failed_reread_at) VALUES (?,?,1,?) "
                "ON CONFLICT(file_id, server_id) DO UPDATE SET rereads = rereads + 1, "
                "failed_reread_at = excluded.failed_reread_at",
                (file_id, server_id, now),
            )

    def drift_listed_at(self, server_id: str, item_ids: Iterable[str]) -> dict[str, str]:
        """When Check servers last listed each of these drifted items' files (items never listed are left out)."""
        wanted = set(item_ids)
        with self._reading() as conn:
            rows = conn.execute(
                "SELECT item_id, listed_at FROM drift_listings WHERE server_id=?", (server_id,)
            ).fetchall()
        return {r["item_id"]: r["listed_at"] for r in rows if r["item_id"] in wanted}

    def record_drift_listed(self, pairs: Iterable[tuple[str, str]]) -> None:
        """Remember that Check servers listed the files of these ``(server_id, item_id)`` drifted items now."""
        now = self._now()
        with self._tx() as conn:
            conn.executemany(
                "INSERT OR REPLACE INTO drift_listings (server_id, item_id, listed_at) VALUES (?,?,?)",
                [(server_id, item_id, now) for server_id, item_id in pairs],
            )

    def set_publish_basis(self, file_id: int, server_id: str, *, decided_hash: str, item_version: int) -> None:
        """Remember what a file's publish to a server was based on (cleared when the file changes)."""
        with self._tx() as conn:
            conn.execute(
                "INSERT OR REPLACE INTO publish_basis (file_id, server_id, decided_hash, item_version) "
                "VALUES (?,?,?,?)",
                (file_id, server_id, decided_hash, item_version),
            )

    def clear_publish_basis(self, file_id: int, server_id: str) -> None:
        """Forget the basis after a publish attempt that didn't write, so the next run can't skip."""
        with self._tx() as conn:
            conn.execute("DELETE FROM publish_basis WHERE file_id=? AND server_id=?", (file_id, server_id))

    def get_publish_basis(self, file_id: int, server_id: str) -> tuple[str, int] | None:
        """``(decided_hash, item_version)`` of the file's last publish to the server, or None."""
        with self._reading() as conn:
            r = conn.execute(
                "SELECT decided_hash, item_version FROM publish_basis WHERE file_id=? AND server_id=?",
                (file_id, server_id),
            ).fetchone()
        return (r["decided_hash"], int(r["item_version"])) if r else None
