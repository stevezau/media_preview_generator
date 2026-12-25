"""Puts the web app's process-wide state back to what a freshly started process has."""

from __future__ import annotations


def reset_app_state() -> None:
    """Stop and forget every singleton and module-level table the web app keeps, so nothing reaches the next test.

    A schedule manager left behind is the worst of them: ``get_schedule_manager`` ignores a new config folder once one
    exists, so the next app would run on a scheduler bound to an earlier test's deleted folder.
    """
    from media_preview_generator.library_health.store import reset_health_store
    from media_preview_generator.markers.store import reset_marker_store
    from media_preview_generator.web import jobs, scheduler, webhook_batching, webhook_history
    from media_preview_generator.web.notifications import reset_session
    from media_preview_generator.web.routes import clear_gpu_cache
    from media_preview_generator.web.settings_manager import reset_settings_manager

    with scheduler.schedule_lock:
        if scheduler.schedule_manager is not None:
            scheduler.schedule_manager.stop()
            scheduler.schedule_manager = None
    webhook_batching.reset_webhook_debounce()
    with webhook_history.history_lock:
        webhook_history.webhook_history.clear()
    with jobs.job_lock:
        if jobs.job_manager is not None:
            jobs.job_manager.close()
            jobs.job_manager = None
    reset_session()
    clear_gpu_cache()
    reset_marker_store()
    reset_health_store()
    reset_settings_manager()
