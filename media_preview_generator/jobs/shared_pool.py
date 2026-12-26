"""The worker pool that running jobs share, wherever it was started."""

from typing import TYPE_CHECKING

from loguru import logger

from ..web.jobs import get_job_manager

if TYPE_CHECKING:
    from .worker import WorkerPool


def get_shared_worker_pool() -> "WorkerPool | None":
    """Get the shared worker pool from the job manager or dispatcher.

    Checks the job manager first (active job pools), then falls back
    to the dispatcher's persistent pool.

    Returns:
        WorkerPool or None if no pool exists.

    """
    pool = get_job_manager().get_active_worker_pool()
    if pool is not None:
        return pool
    try:
        from .dispatcher import get_dispatcher

        dispatcher = get_dispatcher()
        if dispatcher is not None:
            return dispatcher.worker_pool
    except Exception:
        logger.opt(exception=True).debug("Could not retrieve worker pool from dispatcher")
    return None
