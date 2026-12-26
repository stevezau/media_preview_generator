"""Each job's log: writing and reading its lines, and the sink that feeds them from the app log."""

import os
import queue
import threading
from collections import deque
from typing import Any

from loguru import logger

from ..utils import redact_secrets
from .job_base import JobManagerBase
from .job_models import TERMINAL_STATUSES, log_clock

# Message shown in UI when a job's log file was removed by retention policy.
LOG_RETENTION_CLEARED_MESSAGE = "Log file was cleared due to log retention policy."


class JobLogsMixin(JobManagerBase):
    """Append to and read from the log file of a job."""

    def add_log(self, job_id: str, message: str) -> None:
        """Append a line to a job's log file, secrets masked (``utils.redact_secrets``).

        A line the file can't take is held in memory, so the running app can still show it.
        """
        # The job's logged lines queued before this one come first. Not while this thread holds the manager's lock (a
        # cancel's line): the sink's own appends need that lock, so waiting would deadlock.
        if not self._lock._is_owned():  # type: ignore[attr-defined]
            wait_for_job_log(job_id)
        message = redact_secrets(message)
        line = f"[{log_clock()}] {message}"
        log_path = os.path.join(self._job_logs_dir, f"{job_id}.log")
        # The file append takes its own lock, not the manager's, which progress updates share. It never takes the
        # manager's lock inside it, so a caller already holding that one (a cancel) can't deadlock with it.
        with self._log_write_lock:
            try:
                with open(log_path, "a", encoding="utf-8", errors="backslashreplace") as f:
                    f.write(line + "\n")
                return
            except OSError as e:
                logger.debug("Could not append to job log {}: {}", log_path, e)
        with self._lock:
            self._job_logs.setdefault(job_id, deque(maxlen=self._max_log_lines)).append(line)

    def _read_log_file(self, job_id: str) -> list[str] | None:
        """Read a job's log file without holding the manager lock; ``None`` when it can't be read.

        Reading a large file under the lock would stall every progress update and log append.
        """
        log_path = os.path.join(self._job_logs_dir, f"{job_id}.log")
        if not os.path.isfile(log_path):
            return None
        try:
            with open(log_path, encoding="utf-8", errors="replace") as f:
                return [line.rstrip("\n") for line in f if line]
        except OSError:
            return None

    def _log_lines(self, job_id: str) -> list[str] | None:
        """A job's log lines; None when a finished job has none left (retention removed its log).

        The file has every line. The lines held in memory are for a file that couldn't be written.
        """
        lines = self._read_log_file(job_id)
        if lines is not None:
            return lines
        with self._lock:
            if job_id in self._job_logs:
                return list(self._job_logs[job_id])
            job = self._jobs.get(job_id)
            return None if job and job.status in TERMINAL_STATUSES else []

    def get_logs(self, job_id: str, last_n: int | None = None) -> list[str]:
        """Get logs for a job, or the cleared-by-retention message."""
        lines = self._log_lines(job_id)
        if lines is None:
            return [LOG_RETENTION_CLEARED_MESSAGE]
        return lines[-last_n:] if last_n else lines

    def get_logs_paginated(self, job_id: str, offset: int = 0, limit: int | None = None) -> dict[str, Any]:
        """Get a slice of log lines with total count for pagination.

        The cleared-by-retention message is returned whatever ``offset`` and ``limit`` are: the job window reads it
        from a probe that asks for no lines.
        """
        lines = self._log_lines(job_id)
        if lines is None:
            return {"lines": [LOG_RETENTION_CLEARED_MESSAGE], "total_lines": 1, "offset": 0}
        end = offset + limit if limit is not None else len(lines)
        return {"lines": lines[offset:end], "total_lines": len(lines), "offset": offset}


# Each running job's log sink by job id (JobLogSink registers itself, stop() takes it off).
_job_log_sinks: dict[str, "JobLogSink"] = {}


def wait_for_job_log(job_id: str) -> None:
    """Return once every line the job's ``JobLogSink`` has queued so far is in its log (no sink: at once).

    Args:
        job_id: The job.
    """
    sink = _job_log_sinks.get(job_id)
    if sink is not None:
        sink.wait_for_queued()


class JobLogSink:
    """A job's own log handler sink (``logger.add(JobLogSink(...), ...)``, without ``enqueue``).

    The logging thread only queues the line; one thread of the sink's own hands lines to ``JobManager.add_log`` in
    order. Loguru's ``enqueue`` did the same through a cross-process pipe, pickling every record: about a tenth of a
    done file's check. A line added to the job's log directly (``add_log`` from any other thread) first waits for the
    lines queued before it, and ``logger.remove`` calls :meth:`stop`, which returns once every queued line is in.
    """

    def __init__(self, manager: JobLogsMixin, job_id: str) -> None:
        """Start the sink's thread and register it for the job's direct log lines.

        Args:
            manager: The job manager whose log gets the lines.
            job_id: The job.
        """
        self._manager = manager
        self._job_id = job_id
        self._lines: queue.SimpleQueue[str | threading.Event | None] = queue.SimpleQueue()
        self._stopping = False
        self._stop_lock = threading.Lock()
        self._thread = threading.Thread(target=self._drain, name=f"job-log-{job_id[:8]}", daemon=True)
        self._thread.start()
        _job_log_sinks[job_id] = self

    def write(self, message: Any) -> None:
        """Queue one record's line (loguru's sink call)."""
        record = message.record
        self._lines.put(f"{record['level'].name} - {record['message']}")

    def wait_for_queued(self) -> None:
        """Return once every line queued so far is in the job's log."""
        if threading.current_thread() is self._thread:
            return
        done = threading.Event()
        with self._stop_lock:
            # Queued before stop()'s end marker, or not at all.
            queued = not self._stopping and self._thread.is_alive()
            if queued:
                self._lines.put(done)
        if queued:
            done.wait(timeout=30)
        else:
            # A stopping sink's thread ends once every line ahead of the end marker is in the log.
            self._thread.join(timeout=30)

    def stop(self) -> None:
        """Wait until every queued line is in the job's log, then end the thread (loguru calls it on remove)."""
        with self._stop_lock:
            self._stopping = True
            self._lines.put(None)
        self._thread.join(timeout=30)
        # Kept registered until the lines are in, so another thread's direct line still lands after them.
        if _job_log_sinks.get(self._job_id) is self:
            _job_log_sinks.pop(self._job_id, None)

    def _drain(self) -> None:
        while (line := self._lines.get()) is not None:
            if isinstance(line, threading.Event):
                line.set()
                continue
            try:
                self._manager.add_log(self._job_id, line)
            except Exception as exc:
                logger.debug("Could not add a line to job {}'s log: {}", self._job_id, exc)
