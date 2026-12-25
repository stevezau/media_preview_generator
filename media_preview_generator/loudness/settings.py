"""Per-server loudness settings (``media_servers[].loudness``); the block and its rules are ``audio_jobs.settings``."""

from __future__ import annotations

from ..audio_jobs.settings import (
    AudioFeature,
    ServerAudioSettings,
    chosen_libraries,
    library_matches,
    load_server_audio,
    validate_block,
)
from ..servers.base import Library, ServerConfig
from ..servers.ownership import OwnershipMatch

LOUDNESS = AudioFeature("loudness", "Loudness analysis", "loudness")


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
    return validate_block(raw, server_type, LOUDNESS, library_kinds=library_kinds)


def load_server_loudness(cfg: ServerConfig) -> ServerAudioSettings:
    """A server's loudness settings (``load_server_audio``)."""
    return load_server_audio(cfg, LOUDNESS)


def loudness_libraries(cfg: ServerConfig) -> list[Library]:
    """The libraries loudness goes to on a server; empty when it's off there."""
    return chosen_libraries(cfg, load_server_loudness(cfg))


def loudness_enabled_anywhere(configs: list[ServerConfig]) -> bool:
    """Whether any enabled server has loudness on."""
    return any(cfg.enabled and load_server_loudness(cfg).enabled for cfg in configs)


def loudness_matches(canonical_path: str, configs: list[ServerConfig]) -> dict[str, list[OwnershipMatch]]:
    """The opted-in loudness libraries owning a local path, per server (``library_matches``)."""
    return library_matches(canonical_path, configs, load_server_loudness)
