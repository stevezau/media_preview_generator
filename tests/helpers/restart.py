"""The two steps of a restart the tests replay: the boot requeue, and the resume that drains what is still pending."""

from __future__ import annotations

from unittest.mock import patch

from media_preview_generator.web.app import _requeue_interrupted_on_startup
from media_preview_generator.web.routes.job_runner import resume_running_and_drain_pending


def boot_requeue(*, auto_requeue: bool = True, paused: bool = False) -> list[str]:
    """Run the startup requeue over the current job manager; return the ids it started."""
    settings = {"auto_requeue_on_restart": auto_requeue, "requeue_max_age_minutes": 720}
    with (
        patch("media_preview_generator.web.settings_manager.get_settings_manager") as mock_sm,
        patch("media_preview_generator.web.routes._start_job_async") as boot_start,
    ):
        mock_sm.return_value.get.side_effect = lambda key, default=None: settings.get(key, default)
        mock_sm.return_value.processing_paused = paused
        _requeue_interrupted_on_startup("/unused")
    return [c.args[0] for c in boot_start.call_args_list]


def resume_all() -> list[str]:
    """Run the shared resume body; return the ids it started."""
    with patch("media_preview_generator.web.routes.job_runner._start_job_async") as resume_start:
        resume_running_and_drain_pending()
    return [c.args[0] for c in resume_start.call_args_list]
