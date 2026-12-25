"""Stable entry ordering for runnable jobs, without reserving worker slots, and the start of each job's thread."""

from __future__ import annotations

import threading
from collections.abc import Callable, Iterable
from datetime import UTC, datetime
from typing import TYPE_CHECKING

from loguru import logger

from ..job_kinds import JOB_KIND_PREVIEWS

if TYPE_CHECKING:
    from ..web.jobs import Job, JobManager

# Jobs that have a runner thread, so a resume or auto-resume during a long library scan doesn't start a second one.
_inflight_jobs: set[str] = set()
_inflight_lock = threading.Lock()


def _future(raw: object) -> bool:
    try:
        due = datetime.fromisoformat(raw) if isinstance(raw, str) else None
    except ValueError:
        return False
    if due is None:
        return False
    if due.tzinfo is None:
        due = due.replace(tzinfo=UTC)
    return due > datetime.now(UTC)


def _policy(manager: JobManager, job_id: str, preflight_complete: bool) -> tuple[int, bool] | None:
    from ..web.jobs import JobStatus
    from ..web.settings_manager import get_settings_manager

    job = manager.get_job(job_id)
    if job is None or job.status not in (JobStatus.PENDING, JobStatus.RUNNING):
        return None
    priority = job.priority
    cfg = job.config or {}
    if (
        cfg.get("is_retry_chain")
        or job.paused
        or manager.is_pause_requested(job_id)
        or manager.is_cancellation_requested(job_id)
        or get_settings_manager().processing_paused
    ):
        return priority, False
    if preflight_complete:
        return priority, True
    if not cfg.get("force_fire_now"):
        deadline = cfg.get("retry_not_before")
        if job.kind == JOB_KIND_PREVIEWS and cfg.get("is_retry"):
            deadline = cfg.get("scheduled_at")
            if not deadline and not cfg.get("parked_checkpoint"):
                return priority, False
        if _future(deadline) or _future(cfg.get("webhook_fire_at")):
            return priority, False
    return priority, True


def prepare_admissions(manager: JobManager, jobs: Iterable[Job]) -> None:
    """Register the whole recovered batch before any of its threads can race."""
    from ..web.job_gate import get_job_gate
    from ..web.jobs import JobStatus

    gate = get_job_gate()
    for job in jobs:
        if job.status not in (JobStatus.PENDING, JobStatus.RUNNING) or (job.config or {}).get("is_retry_chain"):
            continue

        def policy(completed: bool, job_id: str = job.id) -> tuple[int, bool] | None:
            return _policy(manager, job_id, completed)

        gate.register_request(
            job.id,
            created_at=job.created_at or "",
            priority=job.priority,
            kind=job.kind,
            policy=policy,
        )


def claim_admission(manager: JobManager, job_id: str, *, job: Job | None = None) -> object | None:
    """Called only by an async runner that already owns the in-flight claim."""
    from ..web.job_gate import get_job_gate

    if job is None:
        job = manager.get_job(job_id)
    if job is not None:
        prepare_admissions(manager, [job])
    return get_job_gate().claim_request(job_id)


def finish_admission(job_id: str, owner: object | None) -> None:
    """Take a job out of the start order once its runner is done with it.

    Args:
        job_id: The job whose request is removed.
        owner: What ``claim_admission`` returned to this runner. None, from a caller that started no runner, removes
            the request only if no runner has claimed it.
    """
    from ..web.job_gate import get_job_gate

    get_job_gate().finish_request(job_id, owner)


def start_job_thread(
    manager: JobManager,
    job_id: str,
    run: Callable[[], Callable[[], None] | None],
    *,
    name: str,
    last_seen: Job,
) -> None:
    """Start a job's runner on a daemon thread, once, holding its place in the start order until ``run`` returns.

    Nothing starts for a job that already has a thread, or that has finished or been deleted.

    Args:
        manager: The job manager.
        job_id: The job.
        run: The runner. What it returns, if anything, is called once the job is no longer claimed.
        name: The thread's name.
        last_seen: The job as the caller last read it.

    Raises:
        BaseException: The place in the start order or the thread couldn't be taken; nothing stays claimed.
    """
    from ..web.jobs import JobStatus

    job: Job | None = last_seen
    with _inflight_lock:
        if job_id in _inflight_jobs:
            logger.info("Skipping duplicate start of job {}: already in flight", job_id)
            return
        # Read under the lock: a run that just ended has left the set, and its job must not run again.
        try:
            job = manager.get_job(job_id)
        except Exception as exc:
            # A failed read is unknown, unlike a missing job: the runner reports the error, unless the job was
            # already finished when last read.
            logger.debug("Could not re-read job {} before starting its thread: {}", job_id, exc)
        if job is None or job.status in (JobStatus.COMPLETED, JobStatus.FAILED, JobStatus.CANCELLED):
            return
        _inflight_jobs.add(job_id)

    owner: object | None = None

    def release() -> None:
        finish_admission(job_id, owner)
        with _inflight_lock:
            _inflight_jobs.discard(job_id)

    def thread_main() -> None:
        try:
            after = run()
        finally:
            release()
        if after is not None:
            after()

    try:
        owner = claim_admission(manager, job_id, job=job)
        threading.Thread(target=thread_main, daemon=True, name=name).start()
    except BaseException:
        release()
        raise
