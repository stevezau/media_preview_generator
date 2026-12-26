"""Stand in for the HTTP request a Plex preference write sends."""

from unittest.mock import MagicMock
from urllib.parse import urlencode

from media_preview_generator.servers.plex import PlexServer


def record_pref_writes(monkeypatch) -> MagicMock:
    """Answer every PUT a ``PlexServer`` sends with a mock; GETs are left alone.

    The mock is called with the path and query as one string, e.g. ``"/:/prefs?GenerateVADBehavior=never"``.
    """
    put = MagicMock(name="plex_put")
    real = PlexServer._plex_http

    def http(self, method, path, *, params=None):
        if method != "put":
            return real(self, method, path, params=params)
        return put(f"{path}?{urlencode(params)}" if params else path)

    monkeypatch.setattr(PlexServer, "_plex_http", http)
    return put
