"""The per-feature results version state kept in settings (``results_versions``).

Each feature has ``seen`` (the version this install last recorded), ``since`` (when that was), ``offer`` (``pending``
until the user picks ``redo`` or ``keep``) and ``redone`` (when a redo last finished). Every read tolerates a value
edited by hand into something else: it is left out and the next sync repairs it.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Collection
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any

from loguru import logger

from . import registry
from .registry import FEATURES, Version

SETTINGS_KEY = "results_versions"
_OFFERS = frozenset({"pending", "redo", "keep"})
_lock = threading.Lock()


@dataclass(frozen=True)
class FeatureState:
    """One feature's recorded state.

    Attributes:
        seen: The version recorded last.
        since: ISO time the version was recorded.
        offer: ``"pending"``, ``"redo"``, ``"keep"`` or None.
        redone: ISO time a redo last finished, or None.
    """

    seen: Version
    since: str
    offer: str | None
    redone: str | None


def _settings_manager() -> Any:
    from ..web.settings_manager import get_settings_manager

    return get_settings_manager()


def _parse(raw: Any) -> FeatureState | None:
    if not isinstance(raw, dict):
        return None
    seen = raw.get("seen")
    if not isinstance(seen, list | tuple) or not seen:
        return None
    if not all(isinstance(part, int) and not isinstance(part, bool) for part in seen):
        return None
    since = raw.get("since")
    if not isinstance(since, str):
        return None
    offer = raw.get("offer")
    redone = raw.get("redone")
    return FeatureState(
        seen=tuple(seen),
        since=since,
        offer=offer if offer in _OFFERS else None,
        redone=redone if isinstance(redone, str) else None,
    )


def parse_time(value: str | None) -> datetime | None:
    """A recorded ISO time as an aware datetime (UTC when it names no zone); None when it is missing or unreadable."""
    if not value:
        return None
    try:
        parsed = datetime.fromisoformat(value)
    except ValueError:
        return None
    return parsed if parsed.tzinfo else parsed.replace(tzinfo=UTC)


def _raw_entries() -> dict[str, Any]:
    raw = _settings_manager().get(SETTINGS_KEY)
    return dict(raw) if isinstance(raw, dict) else {}


def _serialize(state: FeatureState) -> dict[str, Any]:
    return {"seen": list(state.seen), "since": state.since, "offer": state.offer, "redone": state.redone}


def read_state() -> dict[str, FeatureState]:
    """Read every feature's state.

    Returns:
        The state of each feature with a readable entry. A missing or unreadable entry is left out. Never raises.
    """
    try:
        raw = _raw_entries()
    except Exception as exc:
        logger.warning("Couldn't read the results versions: {}", exc)
        return {}
    states = {}
    for key in FEATURES:
        parsed = _parse(raw.get(key))
        if parsed is not None:
            states[key] = parsed
    return states


def _write(entries: dict[str, FeatureState]) -> None:
    _settings_manager().apply_changes(updates={SETTINGS_KEY: {key: _serialize(s) for key, s in entries.items()}})


def seed_missing_entries(settings_manager: Any, is_pending: Callable[[str], bool]) -> None:
    """Give every feature without a readable entry one at its current version.

    A readable entry stays exactly as it is, whatever length its recorded version has.

    Args:
        settings_manager: The settings to write to.
        is_pending: Asked for each feature that gets an entry: True offers the user a redo.
    """
    moment = datetime.now(UTC).isoformat()
    with _lock:
        stored = settings_manager.get(SETTINGS_KEY)
        existing = dict(stored) if isinstance(stored, dict) else {}
        entries = {}
        seeded = False
        for key in FEATURES:
            if _parse(existing.get(key)) is not None:
                entries[key] = existing[key]
                continue
            offer = "pending" if is_pending(key) else None
            entries[key] = _serialize(FeatureState(registry.current_version(key), moment, offer, None))
            seeded = True
        if seeded:
            settings_manager.apply_changes(updates={SETTINGS_KEY: entries})


def sync_versions(now: datetime | None = None) -> list[str]:
    """Record each feature's current version and mark a raised one as pending.

    A feature with no readable entry gets one at its current version with no offer. A feature with any part of its
    current version above the recorded one becomes pending, with ``since`` now and ``redone`` cleared. A rolled-back
    app (current below recorded) changes nothing.

    Args:
        now: The time to record; the current time when None.

    Returns:
        The keys that became pending.
    """
    moment = (now or datetime.now(UTC)).isoformat()
    with _lock:
        entries = read_state()
        became_pending = []
        changed = False
        for key in FEATURES:
            current = registry.current_version(key)
            state = entries.get(key)
            if state is None or len(state.seen) != len(current):
                entries[key] = FeatureState(current, moment, None, None)
                changed = True
            elif any(now_part > seen_part for now_part, seen_part in zip(current, state.seen, strict=True)):
                entries[key] = FeatureState(current, moment, "pending", None)
                became_pending.append(key)
                changed = True
        if changed:
            _write(entries)
    return became_pending


def _replace(feature: str, **changes: Any) -> None:
    with _lock:
        entries = read_state()
        state = entries.get(feature)
        if state is None:
            return
        entries[feature] = replace(state, **changes)
        _write(entries)


def set_offer(feature: str, offer: str) -> None:
    """Record the user's choice for a feature.

    Args:
        feature: A key of :data:`FEATURES`.
        offer: ``"redo"`` or ``"keep"``.

    Raises:
        ValueError: When ``offer`` is anything else.
    """
    if offer not in ("redo", "keep"):
        raise ValueError(f"offer must be 'redo' or 'keep', not {offer!r}")
    _replace(feature, offer=offer)


def mark_redone(feature: str, now: datetime | None = None) -> None:
    """Record that a redo of a feature finished.

    Args:
        feature: A key of :data:`FEATURES`.
        now: The time to record; the current time when None.
    """
    _replace(feature, redone=(now or datetime.now(UTC)).isoformat())


def keep_pending(only: Collection[str] | None = None) -> list[str]:
    """Turn pending offers into ``keep``.

    Args:
        only: The features to settle; every feature when None.

    Returns:
        The keys that were pending and are now kept.
    """
    with _lock:
        entries = read_state()
        pending = [key for key, state in entries.items() if state.offer == "pending" and (only is None or key in only)]
        for key in pending:
            entries[key] = replace(entries[key], offer="keep")
        if pending:
            _write(entries)
    return pending
