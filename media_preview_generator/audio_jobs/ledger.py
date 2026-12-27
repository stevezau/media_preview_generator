"""What a loudness or voice activity job finished, and the checks a saved file passes before a restart carries it."""

from __future__ import annotations

import json
import sqlite3
import time
from collections.abc import Callable
from concurrent.futures import ThreadPoolExecutor
from pathlib import Path
from typing import Any

from ..job_kinds import ItemOutcome
from ..jobs.checkpoints import checkpoint_items, item_descriptor
from ..jobs.ledger import JobLedger
from ..jobs.orchestrator import fold_publisher_rows_into_aggregate
from ..processing.types import ProcessableItem
from .chain import previous_result
from .fingerprint import SourceFingerprint
from .kind import read_source

# A revived job re-checks its saved files this many at a time, in groups of ``RESTORE_CHUNK``.
RESTORE_CHECK_THREADS = 8
RESTORE_CHUNK = 64


def _valid_servers(rows: object, success: frozenset[str]) -> bool:
    if not isinstance(rows, list):
        return False
    ids = set()
    for row in rows:
        if (
            not isinstance(row, dict)
            or not isinstance(row.get("server_id"), str)
            or not row["server_id"]
            or not isinstance(row.get("server_name", ""), str)
            or row.get("server_type") != "plex"
            or not isinstance(row.get("status"), str)
            or row["status"] not in success
            or not isinstance(row.get("message", ""), str)
            or row["server_id"] in ids
        ):
            return False
        ids.add(row["server_id"])
    return True


class CompletionLedger(JobLedger):
    """Commit a settled file before its dispatcher can credit completion.

    A saved row is only a candidate for resume. Current source identity and
    native Plex readiness must both be verified before it can be carried.
    """

    def __init__(
        self,
        config_dir: str | Path,
        job_id: str,
        *,
        success: frozenset[str],
        up_to_date: str,
    ) -> None:
        """Open the job's ledger.

        Args:
            config_dir: App config directory.
            job_id: The job.
            success: The outcome keys that count as done for this job kind (written and up to date).
            up_to_date: The kind's "nothing to do" key: a saved row is carried only while a fresh check still says so.
        """
        super().__init__(config_dir, job_id, synchronous="FULL")
        self._success = success
        self._up_to_date = up_to_date
        self._accepted: set[str] = set()
        self.error: str | None = None
        try:
            with self._lock, self._conn:
                self._conn.execute(
                    "CREATE TABLE IF NOT EXISTS selection (id INTEGER PRIMARY KEY, payload TEXT NOT NULL)"
                )
        except BaseException:
            self.close()
            raise

    def selection(self) -> tuple[list[ProcessableItem], list[str], dict[str, str]] | None:
        """Read the original work selection, including files completed before parking."""
        with self._lock:
            row = self._conn.execute("SELECT payload FROM selection WHERE id=1").fetchone()
        if row is None:
            return None
        payload = json.loads(row[0])
        items = checkpoint_items(payload)
        warnings, senders = payload.get("warnings", []), payload.get("sender_paths", {})
        if not isinstance(warnings, list) or not all(isinstance(value, str) for value in warnings):
            raise ValueError("Invalid saved warnings")
        if not isinstance(senders, dict) or not all(
            isinstance(k, str) and isinstance(v, str) for k, v in senders.items()
        ):
            raise ValueError("Invalid saved sender paths")
        return items, warnings, senders

    def save_selection(self, items: list[ProcessableItem], warnings: list[str], sender_paths: dict[str, str]) -> None:
        """Commit the original selection once, before any file is dispatched."""
        payload = {
            "items": [item_descriptor(item) for item in items],
            "warnings": warnings,
            "sender_paths": sender_paths,
        }
        checkpoint_items(payload)
        with self._lock, self._conn:
            self._conn.execute(
                "INSERT OR IGNORE INTO selection(id, payload) VALUES (1, ?)",
                (json.dumps(payload, ensure_ascii=False, allow_nan=False),),
            )

    def current_results(self) -> list[dict]:
        """Return this pass's verified/settled rows for authoritative retry accounting."""
        with self._lock:
            saved = self.saved()
            accepted = set(self._accepted)
        results = []
        for path, encoded in saved.items():
            if path in accepted:
                row = json.loads(encoded)
                results.append({**previous_result(path, row["outcome"], row["servers"]), "reason": row["message"]})
        return results

    def record(self, item: ProcessableItem, result: ItemOutcome, before: SourceFingerprint | None) -> None:
        """Save the latest outcome atomically; interrupted commits never earn credit."""
        after = read_source(item.canonical_path)
        payload = {
            "version": 1,
            "source": list(after) if after is not None and before is not None and before.matches(after) else None,
            "server_id": item.server_id,
            "item_id_by_server": item.item_id_by_server,
            "outcome": result.outcome_key,
            "message": result.message,
            "servers": result.publisher_rows,
        }
        try:
            with self._lock:
                if self.save(item.canonical_path, payload):
                    self._accepted.add(item.canonical_path)
        except (OSError, sqlite3.Error, TypeError, ValueError) as exc:
            self.error = f"Could not save job progress ({type(exc).__name__})"
            raise RuntimeError(self.error) from exc

    def _saved_candidate(self, item: ProcessableItem, encoded: str | None) -> dict | None:
        """The saved success row for ``item`` when it still describes the same file and selection, else None.

        A malformed private row means a fresh check, never an inferred success or an erased media result.
        """
        if not encoded:
            return None
        try:
            candidate = json.loads(encoded)
            fingerprint = read_source(item.canonical_path)
            if (
                isinstance(candidate, dict)
                and candidate.get("version") == 1
                and candidate.get("outcome") in self._success
                and fingerprint is not None
                and fingerprint.matches_recorded(candidate.get("source"))
                and candidate.get("server_id") == item.server_id
                and candidate.get("item_id_by_server") == item.item_id_by_server
                and _valid_servers(candidate.get("servers"), self._success)
            ):
                return candidate
        except (ValueError, TypeError):
            return None
        return None

    def restore(
        self,
        items: list[ProcessableItem],
        *,
        check: Callable[[ProcessableItem], ItemOutcome | None],
        cancel_check: Callable[[], bool],
        progress: Callable[[int, int], None] | None = None,
    ) -> tuple[list[ProcessableItem], dict]:
        """Reuse verified successes and return only work still requiring dispatch."""
        with self._lock:
            saved = self.saved()
            self._accepted.clear()
        state: dict[str, Any] = {
            "successful": 0,
            "failed": 0,
            "failed_paths": [],
            "outcome_counts": {},
            "publishers_aggregate": {},
            "cpu_fallback_files": 0,
        }
        remaining = []
        last_progress = 0.0
        pool = ThreadPoolExecutor(RESTORE_CHECK_THREADS)
        try:
            for start in range(0, len(items), RESTORE_CHUNK):
                chunk = items[start : start + RESTORE_CHUNK]
                if cancel_check():
                    raise InterruptedError("Resume cancelled")
                candidates = [self._saved_candidate(item, saved.get(item.canonical_path)) for item in chunk]
                # The check reads the share and Plex, so a chunk's checks run side by side; their results are
                # then judged here in file order.
                checks = [
                    pool.submit(check, item) if candidate else None
                    for item, candidate in zip(chunk, candidates, strict=True)
                ]
                for item, candidate, pending in zip(chunk, candidates, checks, strict=True):
                    if cancel_check():
                        raise InterruptedError("Resume cancelled")
                    row = None
                    if pending is not None and candidate is not None:
                        current = pending.result()
                        fingerprint = read_source(item.canonical_path)
                        if (
                            current is not None
                            and current.outcome_key == self._up_to_date
                            and {server.get("server_id") for server in current.publisher_rows}
                            == {server.get("server_id") for server in candidate["servers"]}
                            and fingerprint is not None
                            and fingerprint.matches_recorded(candidate.get("source"))
                        ):
                            row = candidate
                    if row is None:
                        remaining.append(item)
                        continue
                    state["successful"] += 1
                    self._accepted.add(item.canonical_path)
                    key = row["outcome"]
                    counts = state["outcome_counts"]
                    counts[key] = counts.get(key, 0) + 1
                    fold_publisher_rows_into_aggregate(state["publishers_aggregate"], row["servers"])
                    now = time.monotonic()
                    if progress and now - last_progress >= 1:
                        progress(state["successful"], len(items))
                        last_progress = now
        finally:
            # On cancel the checks not yet started are dropped; only the ones in flight finish.
            pool.shutdown(wait=True, cancel_futures=True)
        return remaining, state
