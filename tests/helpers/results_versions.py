"""Stored results-version state."""

from __future__ import annotations

SINCE = "2026-12-07T10:00:00+00:00"


def _entry(offer="pending", redone=None, since=SINCE):
    return {"seen": [1], "since": since, "offer": offer, "redone": redone}
