"""Puts the web app's process-wide state back to what a freshly started process has."""

from __future__ import annotations


def reset_app_state() -> None:
    """Stop and forget every singleton and module-level table the web app keeps, so nothing reaches the next test.

    A schedule manager left behind is the worst of them: ``get_schedule_manager`` ignores a new config folder once one
    exists, so the next app would run on a scheduler bound to an earlier test's deleted folder.
    """
    from media_preview_generator.library_health import store as health_store
    from media_preview_generator.markers.store import reset_marker_store
    from media_preview_generator.web import jobs, scheduler, webhooks
    from media_preview_generator.web.notifications import reset_session
    from media_preview_generator.web.routes import clear_gpu_cache, clear_library_cache
    from media_preview_generator.web.settings_manager import reset_settings_manager

    with scheduler._schedule_lock:
        if scheduler._schedule_manager is not None:
            scheduler._schedule_manager.stop()
            scheduler._schedule_manager = None
    webhooks.reset_webhook_debounce()
    with webhooks._history_lock:
        webhooks._webhook_history.clear()
    with jobs._job_lock:
        if jobs._job_manager is not None:
            jobs._job_manager.close()
            jobs._job_manager = None
    reset_session()
    clear_gpu_cache()
    clear_library_cache()
    reset_marker_store()
    with health_store._default_lock:
        health_store._default = None
    reset_settings_manager()
