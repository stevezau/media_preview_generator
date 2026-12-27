"""The files an Intro & Credits job finished, so a restart doesn't look at them again."""

from __future__ import annotations

import json
import sqlite3
from collections import Counter
from collections.abc import Collection, Sequence
from typing import Any, NamedTuple

from loguru import logger

from ..jobs.ledger import JobLedger, delete_ledger
from ..processing.types import ProcessableItem
from .outcomes import VERIFY_LATER, FileOutcome, ServerStatus
from .store import MarkerStore

# Outcomes a restart can't change. Waiting, skipped, file-not-found, gone-from-disk and failed files run again: the
# server may have indexed the item meanwhile, a plugin may have been installed, a stale mount often comes back with the
# restart.
_SETTLED_OUTCOMES = frozenset(
    {
        FileOutcome.PUBLISHED.value,
        FileOutcome.UP_TO_DATE.value,
        FileOutcome.NO_MARKERS.value,
        FileOutcome.NO_OWNERS.value,
    }
)


class FinishedFiles:
    """Every file one job finished, on disk until the job ends. A disk or database error is logged, not raised: without
    this record, a restarted job only looks at more files again."""

    def __init__(self, config_dir: str, job_id: str) -> None:
        self._config_dir = config_dir
        self._job_id = job_id
        self._ledger: JobLedger | None = None
        self._saving = True
        try:
            self._ledger = JobLedger(config_dir, job_id, synchronous="NORMAL")
        except (OSError, sqlite3.Error) as exc:
            self._give_up(exc)

    def add(self, path: str, outcome: str, servers: list[dict] | None) -> None:
        """Save how a file ended. A failed or waiting result is saved too: it replaces an earlier finished one.

        Args:
            path: The file.
            outcome: Its outcome key.
            servers: Its result on each server.
        """
        if self._ledger is None or not self._saving:
            return
        slim = [
            {key: server[key] for key in ("status", VERIFY_LATER) if server.get(key)}
            for server in servers or []
            if isinstance(server, dict)
        ]
        try:
            self._ledger.save(path, {"outcome": outcome, "servers": slim})
        except UnicodeError:
            logger.debug("SQLite can't store the name of {!r}, so a restart looks at it again", path)
        except (OSError, sqlite3.Error) as exc:
            self._give_up(exc)

    def rows(self) -> list[dict[str, Any]]:
        """Each finished file's latest result, shaped like a Files-panel row."""
        if self._ledger is None:
            return []
        try:
            return [{"file": path, **json.loads(payload)} for path, payload in self._ledger.saved().items()]
        except (sqlite3.Error, ValueError, TypeError) as exc:
            self._give_up(exc)
            return []

    def close(self, *, ended: bool) -> None:
        """Stop saving.

        Args:
            ended: The job is over, so nothing will resume it: its record goes too.
        """
        try:
            if self._ledger is not None:
                self._ledger.close()
            if ended:
                delete_ledger(self._config_dir, self._job_id)
        except (OSError, sqlite3.Error) as exc:
            logger.debug("Couldn't remove what job {} had finished: {}", self._job_id, exc)

    def _give_up(self, exc: Exception) -> None:
        self._saving = False
        logger.warning(
            "Couldn't save which files job {} finished ({}). If the app restarts, the job looks at them again. Check "
            "that the config folder is writable and has free space.",
            self._job_id,
            exc,
        )


class Resumed(NamedTuple):
    """What a job revived after a restart still has to do.

    Attributes:
        items: The items still to do.
        counts: How many files it finished before, by outcome.
        to_verify: The finished files published after they were replaced (``VERIFY_LATER``): the job still owes them
            their later check.
        outcomes: Each finished file's outcome.
    """

    items: list[ProcessableItem]
    counts: dict[str, int]
    to_verify: set[str]
    outcomes: dict[str, str]


def skip_finished(
    items: list[ProcessableItem], rows: Sequence[dict[str, Any]], store: MarkerStore, *, again: Collection[str] = ()
) -> Resumed:
    """Drop the files a job settled before a restart revived it, so they aren't looked up or published twice.

    A file isn't read from disk to see whether it was replaced since: 100,000 files take minutes, and a job that
    never stopped wouldn't look either.

    Args:
        items: The files the job lists now.
        rows: Its results so far, oldest first: a file's last one counts.
        store: The markers store. A file it doesn't know runs again: a backup may have been restored at this start.
        again: Files that run again even so.

    Returns:
        What is left to do.
    """
    settled: dict[str, str] = {}
    to_verify: set[str] = set()
    for row in rows:
        path = row.get("file") or ""  # none for the row that says the Files panel's list is full
        servers = [server for server in row.get("servers") or [] if isinstance(server, dict)]
        settled.pop(path, None)
        to_verify.discard(path)
        # A file published to one server while another hadn't indexed it yet still needs its retry.
        if row.get("outcome") not in _SETTLED_OUTCOMES or any(
            server.get("status") == ServerStatus.WAITING.value for server in servers
        ):
            continue
        settled[path] = row["outcome"]
        if any(server.get(VERIFY_LATER) for server in servers):
            to_verify.add(path)
    outcomes = {
        item.canonical_path: settled[item.canonical_path]
        for item in items
        if item.canonical_path in settled
        and item.canonical_path not in again
        and store.get_file(item.canonical_path) is not None
    }
    if outcomes:
        logger.info("Resuming after a restart: {} file(s) finished before it are not checked again", len(outcomes))
    return Resumed(
        [item for item in items if item.canonical_path not in outcomes],
        dict(Counter(outcomes.values())),
        to_verify & outcomes.keys(),
        outcomes,
    )
