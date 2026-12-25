"""Plex's item id (``ratingKey``), however a caller holds it."""

from __future__ import annotations


def bare_rating_key(value: object) -> str | None:
    """The numeric ratingKey in ``value``: a bare key (``"557676"``) or an API path (``"/library/metadata/557676"``).

    Returns:
        The digits, or None when ``value`` holds no numeric key.
    """
    key = str(value or "").strip().rsplit("/", 1)[-1]
    return key if key.isdecimal() else None
