"""Which database an audio feature opens for a server (this machine's files or the Plex database node), and its
readiness."""

from __future__ import annotations

import time
from collections.abc import Callable
from typing import TYPE_CHECKING, Any, TypeVar, cast

from ..markers.publishers.base import Capability, CapabilityReport, PublishError
from ..plex_db.locks import BUSY_TIMEOUT_S

if TYPE_CHECKING:
    from ..markers.publishers.plex_remote import RemotePlexDb
    from ..servers.base import ServerConfig

_Local = TypeVar("_Local")
_Remote = TypeVar("_Remote")


def create_audio_db(
    cfg: ServerConfig,
    server: Any,
    *,
    feature_name: str,
    local: Callable[[ServerConfig, Any], _Local],
    remote: Callable[..., _Remote],
    live_node_id: Callable[[], str | None] | None = None,
) -> _Local | _Remote:
    """A server's database for one audio feature, independently of Intro & Credits consent: through its Plex database
    node when one is set up, else the guarded local files.

    Args:
        cfg: The server's config.
        server: The live Plex client.
        feature_name: The feature's name at the start of a sentence, for the refusal of another server type.
        local: The guarded class for a Plex on this machine.
        remote: The class that goes through the node.
        live_node_id: A job's: the node the saved server uses now (``plex_remote.node_refusal``).

    Raises:
        PublishError: MISCONFIGURED when the server or its node settings can't be used.
    """
    from ..markers.publishers.plex_db import PlexMarkerPublisher
    from ..markers.publishers.plex_remote import plex_database
    from ..markers.settings import load_server
    from ..servers.base import ServerType

    if cfg.type is not ServerType.PLEX:
        raise PublishError(f"{feature_name} requires a Plex server", state=Capability.MISCONFIGURED)
    settings = load_server(cfg.markers, "plex")
    if settings.agent_enabled:
        db = plex_database(
            settings,
            path_provider=lambda: PlexMarkerPublisher.db_path_for(cfg),
            label=cfg.name or "",
            live_node_id=live_node_id,
        )
        return remote(server, cast("RemotePlexDb", db), server_name=cfg.name or "")
    return local(cfg, server)


def audio_capability(create: Callable[[ServerConfig, Any], Any], server: Any, cfg: ServerConfig) -> CapabilityReport:
    """Check the backend ``create`` picks for the server, without changing Plex or requiring marker consent."""
    try:
        db = create(cfg, server)
    except PublishError as exc:
        return CapabilityReport(exc.state or Capability.UNREACHABLE, str(exc))
    return db.capability(deadline=time.monotonic() + BUSY_TIMEOUT_S)
