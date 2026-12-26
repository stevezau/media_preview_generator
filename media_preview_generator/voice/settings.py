"""Per-server voice activity settings (``media_servers[].voice``): a switch and the libraries it goes to.

The block and its rules are ``audio_jobs.settings``.
"""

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

VOICE = AudioFeature("voice", "Voice activity", "voice activity")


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
    return validate_block(raw, server_type, VOICE, library_kinds=library_kinds)


def load_server_voice(cfg: ServerConfig) -> ServerAudioSettings:
    """A server's voice activity settings (``load_server_audio``)."""
    return load_server_audio(cfg, VOICE)


def voice_libraries(cfg: ServerConfig) -> list[Library]:
    """The libraries voice activity goes to on a server; empty when it's off there."""
    return chosen_libraries(cfg, load_server_voice(cfg))


def voice_enabled_anywhere(configs: list[ServerConfig]) -> bool:
    """Whether any enabled server has voice activity on."""
    return any(cfg.enabled and load_server_voice(cfg).enabled for cfg in configs)


def voice_matches(canonical_path: str, configs: list[ServerConfig]) -> dict[str, list[OwnershipMatch]]:
    """The opted-in voice activity libraries owning a local path, per server (``library_matches``)."""
    return library_matches(canonical_path, configs, load_server_voice)
