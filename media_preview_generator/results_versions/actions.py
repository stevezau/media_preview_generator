"""The two choices a user makes about older results: redo them (start a job) or keep them."""

from __future__ import annotations

import threading
from typing import TYPE_CHECKING

from loguru import logger

from . import registry, state
from .registry import FEATURES, REDO_MARKER
from .report import build_report

if TYPE_CHECKING:
    from ..web.job_models import Job

_redo_lock = threading.Lock()


def _files_left_waiting(job: Job) -> bool:
    """Whether the job ended with files it gave back (another job held them): the redo didn't reach them."""
    outcome = job.progress.outcome or {}
    return any(count and "waiting" in name for name, count in outcome.items())


def _retry_chain_fell_short(head_id: str) -> bool:
    """Whether the job a retry belongs to failed files of its own, was cancelled or ended with an error or warning."""
    from ..web.job_models import JobStatus
    from ..web.jobs import get_job_manager

    head = get_job_manager().get_job(head_id)
    if head is None:
        return False
    if (
        head.status in (JobStatus.FAILED, JobStatus.CANCELLED)
        or head.error
        or (head.config or {}).get(registry.HEAD_WARNING_KEY)
    ):
        return True
    return any(count and "failed" in name for name, count in (head.progress.outcome or {}).items())


def mark_redone_if_clean(job: Job) -> None:
    """Record a redo as finished when its job ended completed with no error and no warning.

    A retry chain counts as one redo: a job that has a retry pending, or left files waiting, changes nothing, and
    the chain's last job marks it, unless the job that queued the retries failed files, was cancelled or warned.

    Args:
        job: Any job; one without the redo marker, or one that failed, was cancelled or warned, changes nothing.
    """
    from ..web.job_models import JobStatus

    key = (job.config or {}).get(REDO_MARKER)
    if key not in FEATURES or job.status != JobStatus.COMPLETED or job.error or _files_left_waiting(job):
        return
    chain_head = (job.config or {}).get("parent_job_id")
    # A retry runs only the files that were waiting, so its clean end says nothing about the ones that failed before.
    if chain_head and _retry_chain_fell_short(chain_head):
        return
    if _live_redo_job_id(key, ignore=(job.id, chain_head)):
        return
    state.mark_redone(key)
    if key in registry.RECORD_STORE_KEYS:
        # A clean redo reached every result it could; a record still older belongs to a file or server that is gone.
        registry.record_store(key).forget_older(registry.current_version(key)[0])


def _live_redo_job_id(key: str, ignore: tuple[str | None, ...] = ()) -> str | None:
    from ..web.job_models import JobStatus
    from ..web.jobs import get_job_manager

    for job in get_job_manager().get_all_jobs():
        if job.id in ignore:
            continue
        if job.status in (JobStatus.PENDING, JobStatus.RUNNING) and (job.config or {}).get(REDO_MARKER) == key:
            return job.id
    return None


def _start_job(key: str, title: str) -> str:
    from ..job_kinds import PRIORITY_LOW

    if key in ("previews", "chapter_thumbnails"):
        from ..jobs.scan_jobs import create_scan_job
        from ..web.routes.job_runner import start_job_async

        job = create_scan_job(
            PRIORITY_LOW, {"redo_older": [key]}, [], (None, None, None), [], title, start=start_job_async
        )
    elif key == "intro_credits":
        from ..markers.triggers import create_intro_credits_job

        job = create_intro_credits_job(
            library_name=title, priority=PRIORITY_LOW, source="results_versions", libraries=[], redo_older=True
        )
    elif key == "voice":
        from ..voice.job import create_voice_job

        job = create_voice_job(library_name=title, priority=PRIORITY_LOW, source="results_versions", redo_older=True)
    elif key == "loudness":
        from ..loudness.job import create_loudness_job

        job = create_loudness_job(library_name=title, priority=PRIORITY_LOW, source="results_versions", redo_older=True)
    else:
        raise KeyError(key)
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
        job_id = _start_job(key, f"Redo older {feature.label.lower()}")
        state.set_offer(key, "redo")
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
