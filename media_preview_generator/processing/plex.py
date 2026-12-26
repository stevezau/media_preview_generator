"""Plex :class:`VendorProcessor` implementation.

Library enumeration + path resolution come from the shared
:class:`._shared.MediaServerProcessor` (via the existing
``PlexServer.list_libraries()`` / ``list_items()`` adapter methods).

Plex's recently-added scan searches each section by ``addedAt`` through
plexapi, which differs from Emby/Jellyfin's REST endpoint enough that it
lives directly in this module rather than the shared helper.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any, cast

from loguru import logger

from ..servers.base import PHOTO_LIBRARY_KIND, ServerConfig, ServerType
from ..servers.plex import PlexServer
from ..servers.plex_client import retry_plex_call
from ..servers.plex_library import PLEX_VIDEO_TYPE_IDS, listing_row, photo_videos_key
from ..servers.registry import ServerRegistry
from ..utils import to_utc_naive
from ._shared import MediaServerProcessor, previews_library_ids
from .registry import register_processor
from .types import ProcessableItem


class PlexProcessor(MediaServerProcessor):
    vendor_name = "Plex"

    def scan_recently_added(
        self,
        server_config: ServerConfig,
        *,
        lookback_hours: float,
        library_ids: list[str] | None = None,
    ) -> Iterator[ProcessableItem]:
        """Walk Plex sections for items added in the last ``lookback_hours``.

        Movie and TV libraries use the existing plexapi-flavoured ``section.search(filters=...)``
        path with the same ``addedAt>>`` filter the historical Plex-only
        scanner used; falls back to a sort-by-addedAt scan + client-side
        filter when the filter syntax isn't supported (some plexapi/PMS
        combinations reject it for certain section types). A photo library's videos
        come from :func:`photo_videos_key`, which filters and sorts by itself.

        Raises:
            LibrariesNotListedError: After the last library, when any of them couldn't be listed in full.
            Exception: Plex couldn't be reached, or couldn't list its libraries.
        """
        plex = cast(PlexServer, ServerRegistry.build_server(server_config)).connect()
        sections = retry_plex_call(plex.library.sections)

        wanted = previews_library_ids(server_config, library_ids)
        if wanted == []:
            return
        wanted_ids: set[str] | None = set(wanted) if wanted is not None else None
        saved = {str(lib.id): lib for lib in server_config.libraries}
        cutoff = datetime.now(UTC) - timedelta(hours=lookback_hours)
        # A naive UTC cutoff compared with a naive local added_at drops every item on hosts behind UTC
        # (see utils.to_utc_naive).
        cutoff_naive = cutoff.replace(tzinfo=None)

        searched: list[Any] = []
        for section in sections:
            section_id = str(getattr(section, "key", "") or "")
            if wanted_ids is not None and section_id not in wanted_ids:
                continue
            metadata_type = getattr(section, "METADATA_TYPE", "")
            if metadata_type not in PLEX_VIDEO_TYPE_IDS:
                continue
            if metadata_type == PHOTO_LIBRARY_KIND and not (
                section_id in saved and saved[section_id].enabled_as(metadata_type)
            ):
                continue  # nobody has switched it on
            searched.append(section)

        def recent(section: Any) -> Iterator[ProcessableItem]:
            section_id = str(getattr(section, "key", "") or "")
            metadata_type = getattr(section, "METADATA_TYPE", "")
            libtype = "movie" if metadata_type == "movie" else "episode"
            if metadata_type == PHOTO_LIBRARY_KIND:
                # One request already filters and sorts, so the fallback below only repeats it.
                key = photo_videos_key(section_id, sort="addedAt:desc", added_since=int(cutoff.timestamp()))
                by_date = newest_first = partial(plex.fetchItems, key)
            else:
                by_date = partial(section.search, libtype=libtype, filters={"addedAt>>": cutoff})
                newest_first = partial(section.search, libtype=libtype, sort="addedAt:desc")

            try:
                results = retry_plex_call(by_date)
            except Exception as exc:
                logger.debug(
                    "Plex addedAt filter failed on {!r} ({}); falling back to sort-by-addedAt scan",
                    getattr(section, "title", "?"),
                    exc,
                )
                results = retry_plex_call(newest_first)

            # GitHub #226 — see utils.to_utc_naive docstring; comparing
            # a naive UTC cutoff to a naive *local* added_at silently
            # dropped every item on UTC-behind hosts.
            for item in results or []:
                added_at = getattr(item, "addedAt", None)
                if isinstance(added_at, datetime):
                    added_naive = to_utc_naive(added_at)
                    if added_naive < cutoff_naive:
                        # Newest-first iteration; below the window means stop.
                        break
                row = listing_row(item, metadata_type)
                # row.item_id is the bare ratingKey, not item.key: PlexAPI's key is "/library/metadata/<id>", which
                # downstream would double into a URL that 404s and marks the item not indexed.
                # One item per file, as a full scan lists them: an item can hold several versions or parts.
                for location in row.locations:
                    for canonical in self._canonical_paths_for(location, server_config):
                        yield ProcessableItem(
                            canonical_path=canonical,
                            server_id=server_config.id,
                            item_id_by_server={server_config.id: row.item_id} if row.item_id else {},
                            title=row.title,
                            library_id=section_id or None,
                            original_title=row.original_title,
                        )

        yield from self._walk_libraries(
            server_config,
            ((str(getattr(section, "title", "") or section.key), recent(section)) for section in searched),
        )


register_processor(ServerType.PLEX, PlexProcessor())
