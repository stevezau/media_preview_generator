"""Plex :class:`VendorProcessor` implementation.

Library enumeration + path resolution come from the shared
:class:`._shared._MediaServerProcessor` (via the existing
``PlexServer.list_libraries()`` / ``list_items()`` adapter methods).

Plex's recently-added scan uses ``plex.library.recentlyAdded()``
through the existing plexapi-flavoured client, which differs from
Emby/Jellyfin's REST endpoint enough that it lives directly in this
module rather than the shared helper.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from functools import partial
from typing import Any

from loguru import logger

from ..plex_client import retry_plex_call
from ..servers.base import PHOTO_LIBRARY_KIND, MediaServer, ServerConfig, ServerType
from ..servers.plex import PlexServer, listing_row, photo_videos_key
from ..utils import to_utc_naive
from ._shared import _MediaServerProcessor, previews_library_ids
from .registry import register_processor
from .types import ProcessableItem


class PlexProcessor(_MediaServerProcessor):
    vendor_name = "Plex"

    def _make_client(self, server_config: ServerConfig) -> MediaServer:
        """Return a :class:`PlexServer` instance bound to ``server_config``."""
        return PlexServer(server_config)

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
        """
        plex = PlexServer(server_config)._connect()  # noqa: SLF001 — sibling-module access by design
        sections = retry_plex_call(plex.library.sections)

        wanted = previews_library_ids(server_config, library_ids)
        if wanted == []:
            return
        wanted_ids: set[str] | None = set(wanted) if wanted is not None else None
        saved = {str(lib.id): lib for lib in server_config.libraries}
        cutoff = datetime.now(UTC) - timedelta(hours=lookback_hours)

        def is_scanned(section: Any) -> bool:
            section_id = str(getattr(section, "key", "") or "")
            if wanted_ids is not None and section_id not in wanted_ids:
                return False
            metadata_type = getattr(section, "METADATA_TYPE", "")
            if metadata_type == PHOTO_LIBRARY_KIND:  # scanned only once somebody has switched it on
                return section_id in saved and saved[section_id].enabled_as(metadata_type)
            return metadata_type in {"movie", "episode"}

        yield from self._walk_libraries(
            server_config,
            (
                (str(getattr(section, "title", "?")), self._recent_items(plex, section, cutoff, server_config))
                for section in sections
                if is_scanned(section)
            ),
        )

    def _recent_items(
        self, plex: Any, section: Any, cutoff: datetime, server_config: ServerConfig
    ) -> Iterator[ProcessableItem]:
        """Yield one ProcessableItem per file of each item of ``section`` added after ``cutoff``.

        Raises:
            Exception: Plex couldn't list the library's newest items.
        """
        section_id = str(getattr(section, "key", "") or "")
        metadata_type = section.METADATA_TYPE
        if metadata_type == PHOTO_LIBRARY_KIND:
            # One request already filters and sorts, so the fallback below only repeats it.
            key = photo_videos_key(section_id, sort="addedAt:desc", added_since=int(cutoff.timestamp()))
            by_date = newest_first = partial(plex.fetchItems, key)
        else:
            libtype = "movie" if metadata_type == "movie" else "episode"
            by_date = partial(section.search, libtype=libtype, filters={"addedAt>>": cutoff})
            newest_first = partial(section.search, libtype=libtype, sort="addedAt:desc")

        try:
            results = retry_plex_call(by_date)
        except Exception as exc:  # noqa: BLE001
            logger.debug(
                "Plex addedAt filter failed on {!r} ({}); falling back to sort-by-addedAt scan",
                getattr(section, "title", "?"),
                exc,
            )
            results = retry_plex_call(newest_first)

        # A naive UTC cutoff compared with a naive local added_at drops every item on hosts behind UTC
        # (see utils.to_utc_naive).
        cutoff_naive = cutoff.replace(tzinfo=None)
        for item in results or []:
            added_at = getattr(item, "addedAt", None)
            if isinstance(added_at, datetime) and to_utc_naive(added_at) < cutoff_naive:
                # Newest-first iteration; below the window means stop.
                break
            row = listing_row(item, metadata_type)
            if not row.locations:
                continue
            # item_id is the bare ratingKey, not item.key: PlexAPI's key is "/library/metadata/<id>", which downstream
            # would double into a URL that 404s and marks the item not indexed.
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


register_processor(ServerType.PLEX, PlexProcessor())
