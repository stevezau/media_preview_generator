"""The voice activity readiness section of one server, with its probes faked."""

from __future__ import annotations

from unittest.mock import MagicMock, patch

from media_preview_generator.servers.base import Library, ServerConfig, ServerType
from media_preview_generator.servers.voice_readiness import voice_readiness_section

_CAPABILITY = "media_preview_generator.voice.guard.voice_capability"

_CAPACITY = "media_preview_generator.worker_groups.future_capacity"

_MODEL = "media_preview_generator.servers.voice_readiness.verify_pinned"


def _cfg(voice, libraries=None) -> ServerConfig:
    return ServerConfig(
        id="p1",
        type=ServerType.PLEX,
        name="Plex",
        enabled=True,
        url="http://plex",
        auth={},
        libraries=libraries
        if libraries is not None
        else [
            Library(id="1", name="Films", remote_paths=(), enabled=True, kind="movie"),
            Library(id="3", name="Music", remote_paths=(), enabled=True, kind="track"),
        ],
        voice=voice,
    )


def _section(config, *, ready=True, message="", capacity=2, model=None):
    with (
        patch(_CAPABILITY, return_value=MagicMock(ready=ready, message=message)),
        patch(_CAPACITY, return_value=capacity),
        patch(_MODEL, side_effect=model),
    ):
        return voice_readiness_section(MagicMock(), config)
