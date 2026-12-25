"""Build the output adapter a server's settings ask for.

The publisher and everything that shows, counts or deletes an Emby or Jellyfin preview go through here, so they agree
on the format, the width, the interval and the folder. Plex previews are looked up with
:meth:`PlexBundleAdapter.bundle_bif_path` and the hash Plex itself holds.
"""

from __future__ import annotations

from pathlib import Path

from loguru import logger

from ..config import resolve_frame_interval, resolve_preview_width
from ..servers.base import MediaServer, ServerConfig, ServerType
from .base import BifBundle, OutputAdapter
from .emby_sidecar import EmbyBifAdapter
from .jellyfin_trickplay import JellyfinTrickplayAdapter
from .plex_bundle import PlexBundleAdapter


def adapter_name(server_config: ServerConfig) -> str:
    """The server's preview format: ``output.adapter``, else the default for its server type."""
    name = str((server_config.output or {}).get("adapter") or "").strip().lower()
    return name or {
        ServerType.PLEX: "plex_bundle",
        ServerType.EMBY: "emby_sidecar",
        ServerType.JELLYFIN: "jellyfin_trickplay",
    }.get(server_config.type, "")


def adapter_for_server(
    server_config: ServerConfig, emby_sizes: frozenset[tuple[int, int]] = frozenset()
) -> OutputAdapter | None:
    """Construct the right :class:`OutputAdapter` for a server's settings.

    Args:
        server_config: The server's settings.
        emby_sizes: ``(width, interval)`` of every Emby sidecar server, for an Emby adapter that publishes.

    Returns:
        The adapter, or ``None`` (with a warning) when the format is unknown or a Plex server has no config folder, so
        the caller can skip that server rather than crash the whole batch.
    """
    output = server_config.output or {}
    name = adapter_name(server_config)
    width = resolve_preview_width(output)
    frame_interval = resolve_frame_interval(output)

    if name == "plex_bundle":
        plex_config_folder = str(output.get("plex_config_folder") or "")
        if not plex_config_folder:
            logger.warning(
                "Can't write Plex previews for server {!r}: its Plex config folder isn't set. "
                "Set it on the server's Connection tab (the folder that holds 'Media/localhost'). "
                "Other servers are not affected.",
                server_config.name,
            )
            return None
        return PlexBundleAdapter(plex_config_folder=plex_config_folder, frame_interval=frame_interval)
    if name == "emby_sidecar":
        return EmbyBifAdapter(width=width, frame_interval=frame_interval, keep_sizes=emby_sizes)
    if name == "jellyfin_trickplay":
        # ``save_with_media`` defaults true (the media-adjacent layout). When false, ``jellyfin_config_folder`` is
        # this container's RW mount of the Jellyfin config dir; the adapter then publishes into the off-media data
        # folder and needs the item GUID first.
        return JellyfinTrickplayAdapter(
            width=width,
            save_with_media=bool(output.get("save_with_media", True)),
            jellyfin_config_folder=(str(output.get("jellyfin_config_folder") or "") or None),
        )

    logger.warning(
        "Server {!r} has an unsupported preview format ({!r}), so it is skipped. "
        "Edit the server on the Servers page to fix it.",
        server_config.name,
        name,
    )
    return None


def preview_file(
    server_config: ServerConfig,
    canonical_path: str,
    *,
    server: MediaServer | None = None,
    item_id: str | None = None,
) -> Path:
    """The file the server's adapter writes for a video: the sidecar BIF, or the first tile sheet.

    Args:
        server_config: The server's settings.
        canonical_path: The video's local path.
        server: Its live client when the caller has one; off-media Jellyfin asks it where Jellyfin keeps trickplay.
        item_id: The video's item id on that server; off-media Jellyfin needs it.

    Raises:
        ValueError: There is no path to name (no usable format, no config folder, no or a bad item id, or a trickplay
            folder outside Jellyfin's config folder).
    """
    adapter = adapter_for_server(server_config)
    if adapter is None:
        raise ValueError(f"{server_config.name} has no usable preview format")
    return adapter.compute_output_paths(BifBundle.for_lookup(canonical_path), server, item_id)[0]
