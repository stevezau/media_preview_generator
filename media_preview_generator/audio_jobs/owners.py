"""Which Plex servers an audio feature goes to for a file."""

from __future__ import annotations

from collections.abc import Callable
from typing import Any

from ..markers.ownership import owning_servers
from ..servers.base import ServerConfig, ServerType
from .settings import ServerAudioSettings, library_chosen


def feature_owners(
    canonical_path: str,
    registry: Any,
    server_id: str | None,
    load_settings: Callable[[ServerConfig], ServerAudioSettings],
) -> list[ServerConfig]:
    """The enabled Plex servers with a feature on for a library holding the file (exclude rules applied), only
    ``server_id`` when given. A server whose client couldn't be built is no owner (``owning_servers``).

    Args:
        canonical_path: The file, as this app sees it.
        registry: The server registry.
        server_id: The job's pin, or None for every server.
        load_settings: The feature's ``load_server_*``.
    """
    found = []
    for cfg, _server, matches in owning_servers(canonical_path, registry):
        if not cfg.enabled or cfg.type is not ServerType.PLEX or server_id not in (None, cfg.id):
            continue
        settings = load_settings(cfg)
        if not settings.enabled:
            continue
        kinds = {lib.id: lib.kind for lib in cfg.libraries}
        if any(library_chosen(settings, library_id=m.library_id, kind=kinds.get(m.library_id)) for m in matches):
            found.append(cfg)
    return found
