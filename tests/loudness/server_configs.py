"""A server's loudness settings, for the tests that read them."""

from __future__ import annotations

from media_preview_generator.servers.base import Library, ServerConfig, ServerType


def _cfg(loudness, markers=None, type_=ServerType.PLEX):
    return ServerConfig(
        id="p1",
        type=type_,
        name="Plex",
        enabled=True,
        url="http://plex",
        auth={},
        libraries=[
            Library(id="1", name="Filmer", remote_paths=(), enabled=True, kind="movie"),
            Library(id="2", name="TV", remote_paths=(), enabled=True, kind="episode"),
            Library(id="3", name="Musik", remote_paths=(), enabled=True, kind="track"),
        ],
        loudness=loudness,
        markers=markers or {},
    )
