"""The two choices a user makes about older results: redo them (start a job) or keep them."""

from __future__ import annotations

import threading
from typing import TYPE_CHECKING

from loguru import logger

from ..job_kinds import JOB_KIND_INTRO_CREDITS, PRIORITY_LOW, is_left_to_job
from ..scan_filters import reads_part_of_a_library
from ..web import jobs
from ..web.job_models import JobStatus
from . import registry, state
from .registry import FEATURES, REDO_MARKER
from .report import build_report

if TYPE_CHECKING:
    from ..web.job_models import Job

_redo_lock = threading.Lock()


def _files_left_waiting(job: Job) -> bool:
    """Whether the job ended with files still waiting or left to a paused job: the redo didn't reach them."""
    outcome = job.progress.outcome or {}
    return any(count and ("waiting" in name or is_left_to_job(name)) for name, count in outcome.items())


def _retry_chain_fell_short(head_id: str) -> bool:
    """Whether the job a retry belongs to failed files of its own, left one to a paused job, was cancelled or ended
    with an error or warning."""

    head = jobs.get_job_manager().get_job(head_id)
    if head is None:
        return False
    if (
        head.status in (JobStatus.FAILED, JobStatus.CANCELLED)
        or head.error
        or (head.config or {}).get(registry.HEAD_WARNING_KEY)
    ):
        return True
    outcome = head.progress.outcome or {}
    # A retry runs only the waiting files, so one left to a paused job stays unreached.
    return any(count and ("failed" in name or is_left_to_job(name)) for name, count in outcome.items())


def mark_redone_if_clean(job: Job) -> None:
    """Record a redo as finished when its job ended completed with no error and no warning.

    A retry chain counts as one redo: a job that has a retry pending, or left files waiting or to a paused job,
    changes nothing, and the chain's last job marks it, unless the job that queued the retries failed files, left one
    to a paused job, was cancelled or warned.

    Args:
        job: Any job; one without the redo marker, or one that failed, was cancelled or warned, changes nothing.
    """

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
    for job in jobs.get_job_manager().get_all_jobs():
        if job.id in ignore:
            continue
        if job.status in (JobStatus.PENDING, JobStatus.RUNNING) and (job.config or {}).get(REDO_MARKER) == key:
            return job.id
    return None


def _start_job(key: str, title: str) -> str:
    if key in ("previews", "chapter_thumbnails"):
        from ..jobs.scan_jobs import create_scan_job
        from ..jobs.start import start_job_async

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


def live_older_redos() -> list[Job]:
    """The pending and running Intro & Credits jobs that redo older results of whole libraries: not those for chosen
    files or with scan filters, which read only part of one."""
    return [
        job
        for job in jobs.get_job_manager().get_all_jobs()
        if job.kind == JOB_KIND_INTRO_CREDITS
        and job.status in (JobStatus.PENDING, JobStatus.RUNNING)
        and (job.config or {}).get("redo_older")
        and not reads_part_of_a_library(job.config)
    ]


def redo_covering(redos: list[Job], server_id: str, library_id: str) -> str | None:
    """The id of the first of ``redos`` that reads this library: one of every library, or one that lists it."""
    wanted = (server_id, library_id)
    for job in redos:
        libraries = job.config.get("libraries") or []
        if not libraries or any(
            (entry.get("server_id"), str(entry.get("library_id"))) == wanted for entry in libraries
        ):
            return job.id
    return None


def redo_library(server_id: str, library_id: str) -> list[str]:
    """Start a job that redoes one library's older Intro & Credits results.

    A redo already pending or running that reads the library is returned instead. The offer and the redone time stay as
    they are: one library says nothing about the others. A redo from the bell can start while a library's redo runs, and
    a retry of either (it has a file list) isn't counted. That is harmless: a file already redone is current, so the
    second job skips it.

    Args:
        server_id: The configured server.
        library_id: One of its libraries.

    Returns:
        The ids of the jobs that do the redo.

    Raises:
        ValueError: When the server or library isn't there, or Intro & Credits is off for it. The text is for the user.
    """
    from ..markers.ownership import marker_libraries
    from ..markers.triggers import create_intro_credits_job
    from ..servers.registry import saved_server_configs
    from ..web.settings_manager import get_settings_manager

    servers = saved_server_configs(get_settings_manager().get("media_servers"))
    cfg = next((c for c in servers if c.id == server_id and c.enabled), None)
    if cfg is None:
        raise ValueError("that server isn't set up or is turned off.")
    library = next((lib for lib in cfg.libraries if lib.id == library_id), None)
    if library is None:
        raise ValueError(f"{cfg.name} doesn't list that library. Check its Libraries tab.")
    if library not in marker_libraries(cfg):
        raise ValueError(f"Intro & Credits is off for {library.name}.")

    with _redo_lock:
        existing = redo_covering(live_older_redos(), server_id, library_id)
        if existing:
            return [existing]
        job = create_intro_credits_job(
            library_name=f"Redo older Intro & Credits: {library.name}",
            priority=PRIORITY_LOW,
            source="results_versions",
            libraries=[{"server_id": server_id, "library_id": library_id}],
            redo_older=True,
        )
    logger.info("Redo older Intro & Credits in {} started as job {}", library.name, job.id)
    return [job.id]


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

    with _redo_lock:
        existing = _live_redo_job_id(key)
        if existing:
            return [existing]
        job_id = _start_job(key, f"Redo older {feature.label.lower()}")
        state.set_offer(key, "redo")
        manager = jobs.get_job_manager()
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
