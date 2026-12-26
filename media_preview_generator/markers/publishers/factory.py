"""Pick the marker publisher for a server."""

from __future__ import annotations

from collections.abc import Callable
from typing import TYPE_CHECKING, Any

from ...servers.base import ServerType
from ..settings import load_server
from .base import MarkerPublisher

if TYPE_CHECKING:
    from ...marker_types import Marker, MarkerType
    from ...plex_db.plan import ItemRecord
    from ...servers.base import ServerConfig
    from ..settings import ServerMarkersSettings


def publisher_for(
    server: Any,
    config: ServerConfig,
    *,
    sibling_markers: Callable[[str], dict[MarkerType, tuple[Marker, ...]] | None] | None = None,
    item_record: Callable[[str], ItemRecord | None] | None = None,
    settings: ServerMarkersSettings | None = None,
    settings_provider: Callable[[], ServerMarkersSettings] | None = None,
    ui_details: bool = True,
    db_timeout_s: float | None = None,
) -> MarkerPublisher:
    """Build the publisher for ``config.type`` with that server's markers settings.

    Args:
        server: Live client for ``config``.
        config: The server's ``ServerConfig``; its ``markers`` block becomes the publisher's settings.
        sibling_markers: Decided markers for another local file (Plex multi-version items).
        item_record: markers.db's record of another item on this server (Plex: the other episodes of a multi-episode
            file are written and read back with their own).
        settings: Use these settings instead of the stored block (the Edit tab checks a server as if it were on).
        settings_provider: The saved settings right now; Plex checks them before every database write, so a job
            started earlier can't write after Intro & Credits was turned off, nor through a Plex database node the
            server no longer uses (``plex_db.remote.node_refusal``), and Emby reads "When Emby has its own
            markers" from them before each write. Jellyfin needs no such guard: its writes go through the server's
            own API and the pipeline checks the saved settings first.
        ui_details: Include details only the Edit dialog shows in ``capability()`` (Plex's own detection settings, one
            more Plex request).
        db_timeout_s: The longest Plex's publisher waits for the database locks in one check or write; None leaves it
            at ``plex_db.locks.BUSY_TIMEOUT_S``. Other server types don't take a database lock and ignore it.

    Returns:
        The publisher.

    Raises:
        ValueError: A server type without a publisher.
    """
    if settings is None:
        settings = load_server(config.markers, config.type.value)
    if config.type is ServerType.PLEX:
        from ...plex_db.remote import node_in_use, plex_database
        from .plex_db import PlexMarkerPublisher

        # Where the database work runs: in this process, or on the Plex database node beside a Plex on another
        # machine. Read from the settings this publisher is built with, so the Edit tab's "check it as if it were
        # on" sees the node too; a job's saved settings then stop it once the server is re-pointed.
        database = plex_database(
            settings,
            path_provider=lambda: PlexMarkerPublisher.db_path_for(config),
            label=config.name or "",
            live_node_id=(lambda: node_in_use(settings_provider())) if settings_provider is not None else None,
        )
        return PlexMarkerPublisher(
            server,
            config,
            settings,
            sibling_markers=sibling_markers,
            item_record=item_record,
            settings_provider=settings_provider,
            ui_details=ui_details,
            db_timeout_s=db_timeout_s,
            db=database,
        )
    if config.type is ServerType.JELLYFIN:
        from .jellyfin import JellyfinMarkerPublisher

        return JellyfinMarkerPublisher(server, config, settings)
    if config.type is ServerType.EMBY:
        from .emby import EmbyMarkerPublisher

        return EmbyMarkerPublisher(server, config, settings, settings_provider=settings_provider)
    raise _no_publisher(config.type)


def _no_publisher(server_type: object) -> ValueError:
    return ValueError(f"No marker publisher for server type {server_type!r}")


def supported_types_for(server_type: ServerType) -> frozenset[MarkerType]:
    """The marker types a server of this type can show at all (its publisher's ``supported_types``).

    A server has markers of its own only of these types too, so it can only keep its own of them.

    Args:
        server_type: The server's type.

    Returns:
        Those types.

    Raises:
        ValueError: A server type without a publisher.
    """
    if server_type is ServerType.PLEX:
        from .plex_db import PlexMarkerPublisher

        return PlexMarkerPublisher.supported_types
    if server_type is ServerType.JELLYFIN:
        from .jellyfin import JellyfinMarkerPublisher

        return JellyfinMarkerPublisher.supported_types
    if server_type is ServerType.EMBY:
        from .emby import EmbyMarkerPublisher

        return EmbyMarkerPublisher.supported_types
    raise _no_publisher(server_type)
