"""Wall-clock times written as ``HH:MM``."""

from __future__ import annotations

import re

# [0-9], not \d: \d also matches other scripts' digits, which a time field on a page can't show.
_PADDED = re.compile(r"[0-9]{2}:[0-9]{2}")


def parse_hhmm(value: object, *, field: str = "time", padded: bool = False) -> tuple[int, int]:
    """Read a 24-hour time of day.

    Args:
        value: The time, such as ``"03:00"``.
        field: What the error calls it.
        padded: Accept only the two-digit form a page's time field can show.

    Returns:
        ``(hour, minute)``.

    Raises:
        ValueError: ``value`` is not a time from 00:00 to 23:59 in the accepted form.
    """
    if padded and not (isinstance(value, str) and _PADDED.fullmatch(value)):
        raise ValueError(f"{field} must be HH:MM, got {value!r}")
    try:
        hour, minute = (int(part) for part in str(value).split(":"))
    except ValueError:
        raise ValueError(f"{field} must be HH:MM, got {value!r}") from None
    if not (0 <= hour < 24 and 0 <= minute < 60):
        raise ValueError(f"{field} out of range, got {value!r}")
    return hour, minute
