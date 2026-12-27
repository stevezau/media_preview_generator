"""What a job finished, file by file, kept on disk until the job ends so a restart carries on from there.

The Files panel can't say it: its list stops at a number of rows for each outcome.
"""

from __future__ import annotations

import json
import re
import sqlite3
import threading
import time
from pathlib import Path
from typing import Any, Literal

from loguru import logger

# Named by the loudness jobs, the first to keep one. A new name would lose what running jobs saved before an update.
_FOLDER = "job_loudness_resume"


def ledger_path(config_dir: str | Path, job_id: str) -> Path:
    """The ledger file of a job."""
    if not isinstance(job_id, str) or not re.fullmatch(r"[A-Za-z0-9_-]{1,128}", job_id):
        raise ValueError("Invalid resume job ID")
    return Path(config_dir) / _FOLDER / f"{job_id}.sqlite3"


def delete_ledger(config_dir: str | Path, job_id: str) -> None:
    """Remove a job's ledger once the job can no longer resume."""
    path = ledger_path(config_dir, job_id)
    for suffix in ("", "-wal", "-shm"):
        Path(f"{path}{suffix}").unlink(missing_ok=True)


def delete_unneeded_ledgers(config_dir: str | Path, needed_job_ids: set[str], *, idle_seconds: float = 600) -> int:
    """Remove ledgers of jobs that can no longer resume, such as finished ones from before ledgers were cleaned up.

    A ledger written to within ``idle_seconds`` is left alone: its job may still be settling its last attempt.

    Args:
        config_dir: App config directory.
        needed_job_ids: Jobs that may still run or be revived; their ledgers are kept.
        idle_seconds: How long a ledger must have been untouched to be removed.

    Returns:
        How many ledgers were removed.
    """
    folder = Path(config_dir) / _FOLDER
    if not folder.is_dir():
        return 0
    cutoff = time.time() - idle_seconds
    removed = 0
    for entry in folder.glob("*.sqlite3"):
        job_id = entry.name.removesuffix(".sqlite3")
        if job_id in needed_job_ids:
            continue
        try:
            newest = max(
                Path(f"{entry}{suffix}").stat().st_mtime for suffix in ("", "-wal") if Path(f"{entry}{suffix}").exists()
            )
            if newest > cutoff:
                continue
            delete_ledger(config_dir, job_id)
            removed += 1
        except (OSError, ValueError) as exc:
            logger.debug("Could not remove saved job progress {}: {}", entry.name, exc)
    return removed


class JobLedger:
    """One job's saved results: a JSON payload for each file, the latest one kept."""

    def __init__(self, config_dir: str | Path, job_id: str, *, synchronous: Literal["FULL", "NORMAL"]) -> None:
        """Open the job's ledger, creating it if needed.

        Args:
            config_dir: App config directory.
            job_id: The job.
            synchronous: SQLite's setting: ``FULL`` keeps every saved file through a power cut, ``NORMAL`` may lose
                the last ones and costs no disk flush for each file.
        """
        path = ledger_path(config_dir, job_id)
        path.parent.mkdir(mode=0o700, parents=True, exist_ok=True)
        self._lock = threading.RLock()
        self._closed = False
        self._conn = sqlite3.connect(path, timeout=30, check_same_thread=False)
        try:
            self._conn.execute("PRAGMA journal_mode=WAL")
            self._conn.execute(f"PRAGMA synchronous={synchronous}")
            self._conn.execute("CREATE TABLE IF NOT EXISTS completions (path TEXT PRIMARY KEY, payload TEXT NOT NULL)")
            self._conn.commit()
        except BaseException:
            self._conn.close()
            raise

    def save(self, path: str, payload: dict[str, Any]) -> bool:
        """Save a file's latest result.

        Returns:
            False when the ledger is already closed: the job ended, and a file still running then doesn't count.
        """
        encoded = json.dumps(payload, ensure_ascii=False, allow_nan=False, separators=(",", ":"))
        with self._lock:
            if self._closed:
                return False
            with self._conn:
                self._conn.execute(
                    "INSERT INTO completions(path, payload) VALUES (?, ?) "
                    "ON CONFLICT(path) DO UPDATE SET payload=excluded.payload",
                    (path, encoded),
                )
        return True

    def saved(self) -> dict[str, str]:
        """Each file's latest payload, still encoded."""
        with self._lock:
            return dict(self._conn.execute("SELECT path, payload FROM completions"))

    def close(self) -> None:
        """Release the ledger after all handlers have stopped using it."""
        with self._lock:
            self._closed = True
            self._conn.close()
