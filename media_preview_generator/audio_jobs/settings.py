"""The per-server settings block every audio feature has (``media_servers[].<feature>``): a switch and the libraries it
goes to. Plex only, movie and TV libraries only, a missing block means off.
"""

from __future__ import annotations

from collections.abc import Callable
from dataclasses import dataclass
from typing import Any

from loguru import logger

from ..config.paths import is_path_excluded
from ..servers.base import Library, ServerConfig, ServerType
from ..servers.ownership import OwnershipMatch, find_library_matches

# Plex uses "episode" for TV sections; older saved configs can call them "show".
# Music also needs album gain and fades, which this video feature does not generate.
DEFAULT_KINDS = frozenset({"movie", "episode", "show"})

# (server id, feature key) pairs already warned about an invalid stored block: it's read per file, so it's said once
# per process.
_warned: set[tuple[str, str]] = set()


@dataclass(frozen=True)
class AudioFeature:
    """What tells one audio feature's settings and messages from the other's."""

    key: str  # the per-server block: ``media_servers[].<key>`` and ``ServerConfig.<key>``
    name: str  # at the start of a sentence
    noun: str  # inside one


def default_block() -> dict[str, Any]:
    """An audio feature's per-server block before the user turns it on: off, default libraries."""
    return {"enabled": False, "library_ids": None}


@dataclass(frozen=True)
class ServerAudioSettings:
    """Typed view of ``media_servers[].loudness`` or ``media_servers[].voice``."""

    enabled: bool
    library_ids: tuple[str, ...] | None


def validate_block(
    raw: object, server_type: str, feature: AudioFeature, *, library_kinds: dict[str, str | None] | None = None
) -> tuple[dict | None, str]:
    """Validate and normalise one per-server ``{enabled, library_ids}`` block.

    Args:
        raw: The posted block (None → defaults).
        server_type: ``plex``, ``emby`` or ``jellyfin``.
        feature: Whose block it is; names it in messages.
        library_kinds: Known library types, so explicit non-video selections can be refused.

    Returns:
        ``(block, "")`` on success, ``(None, message)`` on error.
    """
    if raw is None:
        return default_block(), ""
    if not isinstance(raw, dict):
        return None, f"{feature.key} must be an object"
    library_ids_raw = raw.get("library_ids")
    library_ids: list[str] | None = None
    if library_ids_raw is not None:
        if not isinstance(library_ids_raw, list):
            return None, f"{feature.key}.library_ids must be a list or null"
        library_ids = list(dict.fromkeys(str(x) for x in library_ids_raw))
    enabled = raw.get("enabled", False)
    if type(enabled) is not bool:
        return None, f"{feature.key}.enabled must be a boolean"
    if enabled and server_type != "plex":
        return None, f"{feature.name} is for Plex servers only"
    if (
        enabled
        and library_ids
        and any(
            (library_kinds or {}).get(lid) and (library_kinds or {})[lid] not in DEFAULT_KINDS for lid in library_ids
        )
    ):
        return (
            None,
            f"{feature.name} supports movie and TV libraries only; music and other library types are unsupported",
        )
    return {"enabled": enabled, "library_ids": library_ids}, ""


def load_server_audio(cfg: ServerConfig, feature: AudioFeature) -> ServerAudioSettings:
    """A server's settings for one audio feature, falling back to off when the stored block is invalid (logged)."""
    block, err = validate_block(
        getattr(cfg, feature.key) or None,
        cfg.type.value,
        feature,
        library_kinds={lib.id: lib.kind for lib in cfg.libraries},
    )
    if err or block is None:
        if (cfg.id, feature.key) not in _warned:
            _warned.add((cfg.id, feature.key))
            logger.warning(
                "Ignoring invalid {} settings for server {!r} ({}). {} is off there.",
                feature.noun,
                cfg.name,
                err,
                feature.name,
            )
        block = default_block()
    ids = block["library_ids"]
    return ServerAudioSettings(enabled=block["enabled"], library_ids=tuple(ids) if ids is not None else None)


def library_chosen(settings: ServerAudioSettings, *, library_id: str | None, kind: str | None) -> bool:
    """Whether the feature goes to a library: the explicit choice when there is one, else movie and TV libraries."""
    if kind and kind not in DEFAULT_KINDS:
        return False
    if settings.library_ids is not None:
        return library_id is not None and library_id in settings.library_ids
    return kind in DEFAULT_KINDS


def chosen_libraries(cfg: ServerConfig, settings: ServerAudioSettings) -> list[Library]:
    """The libraries a feature goes to on a server; empty when it's off there."""
    if not settings.enabled:
        return []
    return [lib for lib in cfg.libraries if library_chosen(settings, library_id=lib.id, kind=lib.kind)]


def library_matches(
    canonical_path: str, configs: list[ServerConfig], load: Callable[[ServerConfig], ServerAudioSettings]
) -> dict[str, list[OwnershipMatch]]:
    """Return opted-in video libraries owning a local path, applying each server's exclusions.

    This settings-only lookup does not contact Plex or require the media file to exist yet. Only Plex servers take
    part, and preview library selection is independent of the opt-in ``load`` reads.
    """
    configs = [cfg for cfg in configs if cfg.enabled and cfg.type is ServerType.PLEX]
    by_id = {cfg.id: cfg for cfg in configs}
    settings = {cfg.id: load(cfg) for cfg in configs}
    matches: dict[str, list[OwnershipMatch]] = {}
    for match in find_library_matches(canonical_path, configs):
        cfg = by_id[match.server_id]
        selected = settings[cfg.id]
        kind = next((lib.kind for lib in cfg.libraries if lib.id == match.library_id), None)
        if (
            selected.enabled
            and not is_path_excluded(canonical_path, cfg.exclude_paths)
            and library_chosen(selected, library_id=match.library_id, kind=kind)
        ):
            matches.setdefault(cfg.id, []).append(match)
    return matches
