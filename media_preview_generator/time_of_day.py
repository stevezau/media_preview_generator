"""The ``HH:MM`` time of day that schedules, windows and built-in jobs are written in.

It imports nothing from this package, so every module that reads a time can use it.
"""

from __future__ import annotations

import re

_HHMM_RE = re.compile(r"([01][0-9]|2[0-3]):([0-5][0-9])")


def parse_hhmm(value: object, *, field: str = "time") -> tuple[int, int]:
    """Split a time being saved, a zero-padded 24-hour ``HH:MM``, into ``(hour, minute)``.

    Args:
        value: The time as given, such as ``"03:00"``.
        field: What the error calls it.

    Returns:
        ``(hour, minute)``.

    Raises:
        ValueError: ``value`` is not ``HH:MM``.
    """
    match = _HHMM_RE.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        raise ValueError(f"{field} must be HH:MM, for example 03:00")
    return int(match.group(1)), int(match.group(2))


def pad_hhmm(value: object) -> str | None:
    """A hand-typed time, such as ``"6:0"``, as ``HH:MM``; None when it isn't a time.

    For times saved by an earlier version, and for the API fields that have always taken them unpadded (schedule stop
    times, Pause schedule windows), which are then saved padded.
    """
    try:
        hour, minute = str(value).split(":")
        h, m = int(hour), int(minute)
    except (ValueError, TypeError):
        return None
    return f"{h:02d}:{m:02d}" if 0 <= h < 24 and 0 <= m < 60 else None
