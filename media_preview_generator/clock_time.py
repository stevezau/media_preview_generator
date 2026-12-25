"""A time of day written as HH:MM. Imports nothing from the package, so every module that reads one can use it.

A new value is read with ``parse_hhmm``. A value already saved goes through ``normalise_hhmm`` first: files may hold
``6:00``.
"""

import re

_HHMM = re.compile(r"([01][0-9]|2[0-3]):([0-5][0-9])")


def parse_hhmm(value: object) -> tuple[int, int]:
    """Split a zero-padded 24-hour ``HH:MM`` string into ``(hour, minute)``.

    Args:
        value: The time, such as ``"03:00"``.

    Returns:
        ``(hour, minute)``.

    Raises:
        ValueError: ``value`` is not such a string. The message names no field, so a caller can put its own first.
    """
    match = _HHMM.fullmatch(value) if isinstance(value, str) else None
    if match is None:
        raise ValueError(f"must be HH:MM from 00:00 to 23:59, got {value!r}")
    return int(match.group(1)), int(match.group(2))


def normalise_hhmm(value: object) -> str | None:
    """A saved time padded to ``HH:MM`` (``6:00`` becomes ``06:00``), or None when it is no time of day."""
    try:
        hour, minute = str(value).split(":")
        h, m = int(hour), int(minute)
        return f"{h:02d}:{m:02d}" if 0 <= h < 24 and 0 <= m < 60 else None
    except (ValueError, TypeError):
        return None
