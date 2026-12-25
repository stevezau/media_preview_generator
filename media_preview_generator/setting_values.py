"""Read a stored setting as the type it should have: settings.json is hand-editable, so any value can be there."""

from __future__ import annotations

from typing import Any

# Top-level values seeded from the environment for the Setup Wizard to offer; nothing reads them once it's finished.
WIZARD_SEED_KEYS = ("plex_config_folder", "plex_verify_ssl", "path_mappings", "exclude_paths")

# Server ``output`` keys nothing reads: the preview width is fixed and the thumbnail interval is global.
UNREAD_OUTPUT_KEYS = ("width", "webhook_enabled", "frame_interval")


def whole_number_setting(value: Any) -> int | None:
    """``value`` as a whole number, or None when it isn't a number."""
    if isinstance(value, bool):
        return None
    try:
        return int(value)
    except (ValueError, TypeError, OverflowError):
        return None


def int_setting(value: Any, default: int, low: int | None = None, high: int | None = None) -> int:
    """``value`` as a whole number inside ``low``-``high``, or ``default`` when it isn't a number."""
    number = whole_number_setting(value)
    if number is None:
        number = default
    if low is not None:
        number = max(number, low)
    if high is not None:
        number = min(number, high)
    return number


def text_setting(value: Any) -> str:
    """``value`` without surrounding spaces, or "" when it isn't text."""
    return value.strip() if isinstance(value, str) else ""


def list_setting(value: Any) -> list:
    """A copy of ``value`` when it is a list, else an empty one."""
    return list(value) if isinstance(value, list) else []
