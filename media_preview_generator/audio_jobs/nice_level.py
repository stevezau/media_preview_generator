"""The niceness audio analysis runs at, loudness and voice activity alike."""

from __future__ import annotations

from ..web.settings_manager import get_settings_manager

DEFAULT_NICE_LEVEL = 10
MAX_NICE_LEVEL = 19


def loudness_nice_level() -> int:
    """The saved ``loudness_nice_level``, read per analysis so a change applies to the next file.

    Returns:
        The level clamped to 0..19; 10 when it is missing or isn't a number (settings.json can be hand-edited).
    """
    try:
        level = int(get_settings_manager().get("loudness_nice_level", DEFAULT_NICE_LEVEL))
    except (TypeError, ValueError, OverflowError):
        return DEFAULT_NICE_LEVEL
    return max(0, min(MAX_NICE_LEVEL, level))
