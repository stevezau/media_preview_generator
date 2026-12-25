"""Starting a job that was just created, so one that can't start doesn't sit Pending.

Only for new jobs: resume and restart call ``start_job_async`` themselves and rely on it raising, to keep a queued job
Pending and try it again.
"""

from collections.abc import Iterator
from contextlib import contextmanager

from loguru import logger

from .job_models import JobStatus
from .jobs import get_job_manager


def fail_unstarted_job(job_id: str, exc: Exception) -> None:
    """Mark a new job that is still Pending as failed, with why it couldn't be started."""
    manager = get_job_manager()
    job = manager.get_job(job_id)
    if job is not None and job.status == JobStatus.PENDING:
        manager.complete_job(job_id, error=f"Couldn't start this job: {type(exc).__name__}: {exc}. Reprocess the job.")


@contextmanager
def failed_unless_started(job_id: str) -> Iterator[None]:
    """Mark a job that was just created as failed when the code starting it raises; the error is logged, not raised."""
    try:
        yield
    except Exception as exc:
        logger.exception("Couldn't start job {}. It is marked as failed; reprocess it once the cause is fixed.", job_id)
        fail_unstarted_job(job_id, exc)
