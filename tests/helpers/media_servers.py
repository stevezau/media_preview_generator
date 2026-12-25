"""A live client of each vendor over a plain config, for tests that fake its HTTP calls."""

from __future__ import annotations

from media_preview_generator.servers import EmbyServer, JellyfinServer, PlexServer
from media_preview_generator.servers.base import ServerConfig, ServerType


def _config(server_type: ServerType, server_id: str, name: str, url: str, auth: dict) -> ServerConfig:
    return ServerConfig(id=server_id, type=server_type, name=name, enabled=True, url=url, auth=auth)


def plex_server(*, name: str = "Test Plex", token: str = "tok") -> PlexServer:
    return PlexServer(_config(ServerType.PLEX, "plex-1", name, "http://plex:32400", {"token": token}))


def emby_server(*, name: str = "Test Emby", auth: dict | None = None) -> EmbyServer:
    auth = auth or {"method": "api_key", "api_key": "k"}
    return EmbyServer(_config(ServerType.EMBY, "emby-1", name, "http://emby:8096", auth))


def jellyfin_server(
    *, name: str = "Test Jellyfin", url: str = "http://jellyfin:8096", auth: dict | None = None
) -> JellyfinServer:
    auth = auth or {"method": "quick_connect", "access_token": "tok", "user_id": "u"}
    return JellyfinServer(_config(ServerType.JELLYFIN, "jelly-1", name, url, auth))
