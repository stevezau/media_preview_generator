"""What each feature would redo: how many results (or which) an earlier version made, and whether to show it."""

from __future__ import annotations

from dataclasses import dataclass
from datetime import datetime

from loguru import logger

from ..utils import get_config_dir, parse_utc
from . import registry, state
from .registry import FEATURES


@dataclass(frozen=True)
class FeatureReport:
    """One feature's older results as the card and the settings line show them.

    Attributes:
        key: The feature key.
        label: The feature's name as a user reads it.
        improvement: What the latest bump improves; empty when it names nothing.
        enabled: Whether the feature is turned on for any server.
        count: How many results are older; None when the feature is not counted or its store can't be read.
        since: ISO time the current version was first recorded, or None.
        line: The one sentence for the settings line; empty when there is nothing to say.
        offer: ``"pending"``, ``"redo"``, ``"keep"`` or None.
        show: Whether the card and the settings line show this feature.
    """

    key: str
    label: str
    improvement: str
    enabled: bool
    count: int | None
    since: str | None
    line: str
    offer: str | None
    show: bool


def _server_entries() -> list[dict]:
    from ..web.settings_manager import get_settings_manager

    raw = get_settings_manager().get("media_servers")
    return [entry for entry in raw if isinstance(entry, dict)] if isinstance(raw, list) else []


def _server_configs() -> list:
    from ..servers.registry import saved_server_configs

    return saved_server_configs(_server_entries())


def _is_enabled(key: str) -> bool:
    try:
        if key == "previews":
            return any(entry.get("enabled", True) for entry in _server_entries())
        if key == "chapter_thumbnails":
            from ..servers.base import chapter_thumbnails_on

            return any(
                cfg.enabled and cfg.type.value == "plex" and chapter_thumbnails_on(cfg) for cfg in _server_configs()
            )
        if key == "intro_credits":
            from ..markers.triggers import markers_enabled_anywhere

            return markers_enabled_anywhere()
        if key == "loudness":
            from ..loudness.settings import loudness_enabled_anywhere

            return loudness_enabled_anywhere(_server_configs())
        if key == "voice":
            from ..voice.settings import voice_enabled_anywhere

            return voice_enabled_anywhere(_server_configs())
    except Exception as exc:
        logger.warning("Couldn't tell whether {} is turned on: {}", key, exc)
    return False


def _count_older(key: str) -> int | None:
    try:
        if key == "intro_credits":
            from ..markers.settings import get_global_settings
            from ..markers.store import markers_db_file
            from ..markers.versions import count_files_to_redo

            db_path = markers_db_file(get_config_dir())
            return count_files_to_redo(db_path, get_global_settings(), _server_configs())
        if key in registry.RECORD_STORE_KEYS:
            return registry.record_store(key).count_older(registry.current_version(key)[0])
    except Exception as exc:
        logger.warning("Couldn't count the older {} results: {}", key, exc)
    return None


def _date(moment: datetime) -> str:
    """The day ``moment`` falls on in this machine's time zone."""
    moment = moment.astimezone()
    return f"{moment.day} {moment:%b} {moment.year}"


def _line(key: str, label: str, count: int | None, since: datetime | None) -> str:
    if key == "intro_credits":
        if not count:
            return ""
        if count == 1:
            return "1 file was read by an earlier version of Intro & Credits."
        return f"{count:,} files were read by an earlier version of Intro & Credits."
    if key == "loudness":
        if not count:
            return ""
        if count == 1:
            return "1 audio track was analysed by an earlier version of loudness analysis."
        return f"{count:,} audio tracks were analysed by an earlier version of loudness analysis."
    if key == "voice":
        if not count:
            return ""
        if count == 1:
            return "1 file was analysed by an earlier version of voice activity."
        return f"{count:,} files were analysed by an earlier version of voice activity."
    if since is None:
        return ""
    return f"{label} made before {_date(since)} use an earlier version."


def _since_to_redo(entry: state.FeatureState | None, enabled: bool) -> str | None:
    if entry is None or not enabled or entry.offer is None:
        return None
    # A clean redo reached every result it could: what still counts as older belongs to files it leaves out.
    redone, since = parse_utc(entry.redone), parse_utc(entry.since)
    if redone is not None and since is not None and redone >= since:
        return None
    return entry.since


def redo_since(key: str) -> str | None:
    """When the feature's older results date from, while a redo of them is on offer. It counts nothing.

    Args:
        key: A key of ``FEATURES``.

    Returns:
        The state's ``since``, or None when the feature is off, has no offer or was redone since then.
    """
    return _since_to_redo(state.read_state().get(key), _is_enabled(key))


def build_report(key: str) -> FeatureReport:
    """Report one feature's older results.

    Args:
        key: A key of ``FEATURES``.

    Returns:
        The report. A feature that is off, has no readable state or whose store can't be read has ``show`` False.

    Raises:
        KeyError: When ``key`` is not a feature.
    """
    feature = FEATURES[key]
    entry = state.read_state().get(key)
    enabled = _is_enabled(key)
    counted = key == "intro_credits" or key in registry.RECORD_STORE_KEYS
    count = _count_older(key) if counted and enabled and entry is not None else None
    since = parse_utc(entry.since) if entry else None
    line = _line(key, feature.label, count, since) if entry else ""
    offer = entry.offer if entry else None
    show = _since_to_redo(entry, enabled) is not None and bool(line)
    return FeatureReport(
        key=key,
        label=feature.label,
        improvement=feature.improvement,
        enabled=enabled,
        count=count,
        since=entry.since if entry else None,
        line=line,
        offer=offer,
        show=show,
    )


def build_reports() -> list[FeatureReport]:
    """Report every feature, in registry order."""
    return [build_report(key) for key in FEATURES]
