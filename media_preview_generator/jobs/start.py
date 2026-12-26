"""Starts a job with the runner of its kind."""

from loguru import logger

from ..job_kinds import JOB_KIND_INTRO_CREDITS, JOB_KIND_LOUDNESS, JOB_KIND_VOICE
from ..web.job_models import RUNNER_STATE_CONFIG_KEYS
from ..web.jobs import get_job_manager
from .preview_job import start_preview_job_async


def start_pending_jobs() -> None:
    """Wake eligible pending jobs without clearing any job's own pause causes."""
    from ..web.settings_manager import get_settings_manager

    if get_settings_manager().processing_paused:
        return
    jm = get_job_manager()
    pending = sorted(jm.get_pending_jobs(), key=lambda j: (j.priority, j.created_at or ""))
    from .admission import finish_admission, prepare_admissions

    prepare_admissions(jm, pending)
    for pj in pending:
        if not (pj.config or {}).get("is_retry_chain") and not jm.is_pause_requested(pj.id):
            try:
                start_job_async(pj.id, pj.config or {})
            except Exception:
                finish_admission(pj.id, None)
                logger.exception("Could not launch queued job {}; keeping the remaining queue available", pj.id)


def start_job_async(job_id: str, config_overrides: dict | None = None) -> None:
    """Start job execution in a background thread, with the runner of the job's kind.

    If a thread is already in-flight for *job_id* (e.g. still scanning
    libraries after a revive), no second thread is started, to avoid
    duplicate work.

    Every start path (manual resume, pending drain, restart requeue, reprocess) goes through here, so an Intro &
    Credits job always runs with the marker pipeline.
    """
    if config_overrides:
        config_overrides = {
            key: value for key, value in config_overrides.items() if key not in RUNNER_STATE_CONFIG_KEYS
        }
    queued = get_job_manager().get_job(job_id)
    if queued is None:
        return
    # A retry head summarizes its children; its original scope must never run again.
    # Check identity, not last_outcome, which changes while a child finishes.
    if (queued.config or {}).get("is_retry_chain"):
        return
    if queued.kind == JOB_KIND_INTRO_CREDITS:
        from ..markers.job_runner import start_intro_credits_job_async

        start_intro_credits_job_async(job_id, config_overrides)
        return
    if queued.kind == JOB_KIND_LOUDNESS:
        from ..loudness.job import start_loudness_job_async

        start_loudness_job_async(job_id, config_overrides)
        return
    if queued.kind == JOB_KIND_VOICE:
        from ..voice.job import start_voice_job_async

        start_voice_job_async(job_id, config_overrides)
        return
    start_preview_job_async(job_id, config_overrides)
