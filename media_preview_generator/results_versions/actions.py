"""The two choices a user makes about older results: redo them (start a job) or keep them."""

from __future__ import annotations

import threading
from typing import TYPE_CHECKING

from loguru import logger

from . import state
from .registry import FEATURES
from .report import build_report

if TYPE_CHECKING:
    from ..web.jobs import Job

#: Config key a redo job carries so its end can mark the feature redone and a second Redo finds the job.
REDO_MARKER = "results_versions_redo"
_redo_lock = threading.Lock()


def mark_redone_if_clean(job: Job) -> None:
    """Record a redo as finished when its job ended completed with no error and no warning.

    Args:
        job: Any job; one without the redo marker, or one that failed, was cancelled or warned, changes nothing.
    """
    from ..web.jobs import JobStatus

    key = (job.config or {}).get(REDO_MARKER)
    if key in FEATURES and job.status == JobStatus.COMPLETED and not job.error:
        state.mark_redone(key)


def _live_redo_job_id(key: str) -> str | None:
    from ..web.jobs import JobStatus, get_job_manager

    for job in get_job_manager().get_all_jobs():
        if job.status in (JobStatus.PENDING, JobStatus.RUNNING) and (job.config or {}).get(REDO_MARKER) == key:
            return job.id
    return None


def _start_job(key: str, title: str) -> str:
    from ..web.jobs import PRIORITY_LOW

    if key in ("previews", "chapter_thumbnails"):
        from ..web.routes.api_jobs import _create_scan_job

        job = _create_scan_job({"priority": PRIORITY_LOW}, {"redo_older": [key]}, [], None, [], title)
    elif key == "intro_credits":
        from ..markers.triggers import create_intro_credits_job

        job = create_intro_credits_job(
            library_name=title, priority=PRIORITY_LOW, source="results_versions", libraries=[], redo_older=True
        )
    else:
        from ..loudness.job import create_loudness_job

        job = create_loudness_job(library_name=title, priority=PRIORITY_LOW, source="results_versions", redo_older=True)
    return job.id


def redo(key: str) -> list[str]:
    """Start a job that redoes only the feature's older results.

    A second call while that job is pending or running returns the same job.

    Args:
        key: A key of ``FEATURES``.

    Returns:
        The ids of the jobs that do the redo.

    Raises:
        KeyError: When ``key`` is not a feature.
        ValueError: When the feature is turned off on every server.
    """
    feature = FEATURES[key]
    if not build_report(key).enabled:
        raise ValueError(f"{feature.label} is turned off on every server")
    from ..web.jobs import get_job_manager

    with _redo_lock:
        existing = _live_redo_job_id(key)
        if existing:
            return [existing]
        state.set_offer(key, "redo")
        job_id = _start_job(key, f"Redo older {feature.label.lower()}")
        manager = get_job_manager()
        manager.merge_job_config(job_id, {REDO_MARKER: key})
        job = manager.get_job(job_id)
        if job is not None:
            # A job with nothing to do can end before the marker is on it.
            mark_redone_if_clean(job)
    logger.info("Redo older {} started as job {}", feature.label.lower(), job_id)
    return [job_id]


def keep(key: str) -> None:
    """Keep the feature's older results as they are.

    Args:
        key: A key of ``FEATURES``.

    Raises:
        KeyError: When ``key`` is not a feature.
    """
    FEATURES[key]
    state.set_offer(key, "keep")
