"""A settings stand-in for the tests of the job-history clean-up."""

from unittest.mock import MagicMock, patch


def keep_history_days(value):
    """Patch the settings so ``job_history_days`` reads ``value``; every other key reads as not saved."""
    return patch(
        "media_preview_generator.web.settings_manager.get_settings_manager",
        return_value=MagicMock(get=lambda key, default=None: value if key == "job_history_days" else default),
    )
