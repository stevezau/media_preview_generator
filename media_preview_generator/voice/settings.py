"""Per-server voice activity settings (``media_servers[].voice``): a switch and the libraries it goes to.

Same shape and rules as the loudness block: Plex only, movie and TV libraries only, a missing block means off.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any

from loguru import logger

from ..config.paths import is_path_excluded
from ..loudness.settings import DEFAULT_KINDS, _validate_block, library_chosen
from ..servers.base import Library, ServerConfig, ServerType
from ..servers.ownership import OwnershipMatch, find_library_matches

# Server ids already warned about an invalid stored block: it's read per file, so it's said once per process.
_warned: set[str] = set()

__all__ = [
    "DEFAULT_KINDS",
    "ServerVoiceSettings",
    "default_server_voice",
    "load_server_voice",
    "validate_server_voice",
    "voice_enabled_anywhere",
    "voice_libraries",
    "voice_matches",
]


def default_server_voice() -> dict[str, Any]:
    """The per-server block before the user turns voice activity on: off, default libraries."""
    return {"enabled": False, "library_ids": None}


@dataclass(frozen=True)
class ServerVoiceSettings:
    """Typed view of ``media_servers[].voice``."""

    enabled: bool
    library_ids: tuple[str, ...] | None


def validate_server_voice(
    raw: object, server_type: str, *, library_kinds: dict[str, str | None] | None = None
) -> tuple[dict | None, str]:
    """Validate and normalise a per-server ``voice`` block.

    Args:
        raw: The posted block (None → defaults).
        server_type: ``plex``, ``emby`` or ``jellyfin``.
        library_kinds: Known library types, so explicit non-video selections can be refused.

    Returns:
        ``(block, "")`` on success, ``(None, message)`` on error.
    """
    return _validate_block(raw, server_type, key="voice", feature="Voice activity", library_kinds=library_kinds)


def load_server_voice(cfg: ServerConfig) -> ServerVoiceSettings:
    """A server's voice settings, falling back to off when the stored block is invalid (logged)."""
    block, err = validate_server_voice(
        cfg.voice or None, cfg.type.value, library_kinds={lib.id: lib.kind for lib in cfg.libraries}
    )
    if err or block is None:
        if cfg.id not in _warned:
            _warned.add(cfg.id)
            logger.warning(
                "Ignoring invalid voice activity settings for server {!r} ({}). Voice activity is off there.",
                cfg.name,
                err,
            )
        block = default_server_voice()
    ids = block["library_ids"]
    return ServerVoiceSettings(enabled=block["enabled"], library_ids=tuple(ids) if ids is not None else None)


def voice_libraries(cfg: ServerConfig) -> list[Library]:
    """The libraries voice activity goes to on a server; empty when it's off there."""
    settings = load_server_voice(cfg)
    if not settings.enabled:
        return []
    return [lib for lib in cfg.libraries if library_chosen(settings, library_id=lib.id, kind=lib.kind)]


def voice_enabled_anywhere(configs: list[ServerConfig]) -> bool:
    """Whether any enabled server has voice activity on."""
    return any(cfg.enabled and load_server_voice(cfg).enabled for cfg in configs)


def voice_matches(canonical_path: str, configs: list[ServerConfig]) -> dict[str, list[OwnershipMatch]]:
    """Return opted-in video libraries owning a local path, applying each server's exclusions.

    This settings-only lookup does not contact Plex or require the media file to exist yet.
    Only Plex servers take part; Emby and Jellyfin never match.
    """
    configs = [cfg for cfg in configs if cfg.enabled and cfg.type is ServerType.PLEX]
    by_id = {cfg.id: cfg for cfg in configs}
    settings = {cfg.id: load_server_voice(cfg) for cfg in configs}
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
