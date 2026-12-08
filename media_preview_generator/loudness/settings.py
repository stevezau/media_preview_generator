"""Per-server loudness settings (``media_servers[].loudness``): a switch and the libraries it goes to."""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Protocol

from loguru import logger

from ..config.paths import is_path_excluded
from ..servers.base import Library, ServerConfig, ServerType
from ..servers.ownership import OwnershipMatch, find_library_matches

# Plex uses "episode" for TV sections; older saved configs can call them "show".
# Music also needs album gain and fades, which this video feature does not generate.
DEFAULT_KINDS = frozenset({"movie", "episode", "show"})
# Server ids already warned about an invalid stored block: it's read per file, so it's said once per process.
_warned: set[str] = set()


def default_server_loudness() -> dict[str, Any]:
    """The per-server block before the user turns loudness on: off, default libraries."""
    return {"enabled": False, "library_ids": None}


@dataclass(frozen=True)
class ServerLoudnessSettings:
    """Typed view of ``media_servers[].loudness``."""

    enabled: bool
    library_ids: tuple[str, ...] | None


def _validate_block(
    raw: object, server_type: str, *, key: str, feature: str, library_kinds: dict[str, str | None] | None = None
) -> tuple[dict | None, str]:
    """Validate and normalise one per-server ``{enabled, library_ids}`` block (loudness and voice share it).

    Args:
        raw: The posted block (None → defaults).
        server_type: ``plex``, ``emby`` or ``jellyfin``.
        key: The settings key, named in messages (``loudness``).
        feature: The feature's name at the start of a sentence (``Loudness analysis``).
        library_kinds: Known library types, so explicit non-video selections can be refused.

    Returns:
        ``(block, "")`` on success, ``(None, message)`` on error.
    """
    if raw is None:
        return {"enabled": False, "library_ids": None}, ""
    if not isinstance(raw, dict):
        return None, f"{key} must be an object"
    library_ids_raw = raw.get("library_ids")
    library_ids: list[str] | None = None
    if library_ids_raw is not None:
        if not isinstance(library_ids_raw, list):
            return None, f"{key}.library_ids must be a list or null"
        library_ids = list(dict.fromkeys(str(x) for x in library_ids_raw))
    enabled = raw.get("enabled", False)
    if type(enabled) is not bool:
        return None, f"{key}.enabled must be a boolean"
    if enabled and server_type != "plex":
        return None, f"{feature} is for Plex servers only"
    if (
        enabled
        and library_ids
        and any(
            (library_kinds or {}).get(lid) and (library_kinds or {})[lid] not in DEFAULT_KINDS for lid in library_ids
        )
    ):
        return (
            None,
            f"{feature} supports movie and TV libraries only; music and other library types are unsupported",
        )
    return {"enabled": enabled, "library_ids": library_ids}, ""


def validate_server_loudness(
    raw: object, server_type: str, *, library_kinds: dict[str, str | None] | None = None
) -> tuple[dict | None, str]:
    """Validate and normalise a per-server ``loudness`` block.

    Args:
        raw: The posted block (None → defaults).
        server_type: ``plex``, ``emby`` or ``jellyfin``.
        library_kinds: Known library types, so explicit non-video selections can be refused.

    Returns:
        ``(block, "")`` on success, ``(None, message)`` on error.
    """
    return _validate_block(raw, server_type, key="loudness", feature="Loudness analysis", library_kinds=library_kinds)


def load_server_loudness(cfg: ServerConfig) -> ServerLoudnessSettings:
    """A server's loudness settings, falling back to off when the stored block is invalid (logged)."""
    block, err = validate_server_loudness(
        cfg.loudness or None, cfg.type.value, library_kinds={lib.id: lib.kind for lib in cfg.libraries}
    )
    if err or block is None:
        if cfg.id not in _warned:
            _warned.add(cfg.id)
            logger.warning(
                "Ignoring invalid loudness settings for server {!r} ({}). Loudness analysis is off there.",
                cfg.name,
                err,
            )
        block = default_server_loudness()
    ids = block["library_ids"]
    return ServerLoudnessSettings(enabled=block["enabled"], library_ids=tuple(ids) if ids is not None else None)


class _LibrarySelection(Protocol):
    """Any per-server settings block that names libraries (loudness and voice)."""

    @property
    def library_ids(self) -> tuple[str, ...] | None: ...


def library_chosen(settings: _LibrarySelection, *, library_id: str | None, kind: str | None) -> bool:
    """Whether the feature goes to a library: the explicit choice when there is one, else movie and TV libraries."""
    if kind and kind not in DEFAULT_KINDS:
        return False
    if settings.library_ids is not None:
        return library_id is not None and library_id in settings.library_ids
    return kind in DEFAULT_KINDS


def loudness_libraries(cfg: ServerConfig) -> list[Library]:
    """The libraries loudness goes to on a server; empty when it's off there."""
    settings = load_server_loudness(cfg)
    if not settings.enabled:
        return []
    return [lib for lib in cfg.libraries if library_chosen(settings, library_id=lib.id, kind=lib.kind)]


def loudness_enabled_anywhere(configs: list[ServerConfig]) -> bool:
    """Whether any enabled server has loudness on."""
    return any(cfg.enabled and load_server_loudness(cfg).enabled for cfg in configs)


def loudness_matches(canonical_path: str, configs: list[ServerConfig]) -> dict[str, list[OwnershipMatch]]:
    """Return opted-in video libraries owning a local path, applying each server's exclusions.

    This settings-only lookup does not contact Plex or require the media file to exist yet.
    Preview library selection is independent of the loudness opt-in.
    """
    configs = [cfg for cfg in configs if cfg.enabled and cfg.type is ServerType.PLEX]
    by_id = {cfg.id: cfg for cfg in configs}
    settings = {cfg.id: load_server_loudness(cfg) for cfg in configs}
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
