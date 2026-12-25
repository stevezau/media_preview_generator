"""Plex :class:`VendorProcessor` implementation.

Library enumeration + path resolution come from the shared
:class:`._shared._MediaServerProcessor` (via the existing
``PlexServer.list_libraries()`` / ``list_items()`` adapter methods).

Plex's recently-added scan searches each section by ``addedAt``, newest first,
through the existing plexapi-flavoured client, which differs from
Emby/Jellyfin's REST endpoint enough that it lives directly in this
module rather than the shared helper.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from functools import partial

from loguru import logger

from ..plex_client import _build_episode_title, _extract_item_locations, retry_plex_call
from ..servers.base import PHOTO_LIBRARY_KIND, MediaServer, ServerConfig, ServerType, different_title
from ..servers.plex import PLEX_VIDEO_TYPE_IDS, PlexServer, _listed_original_title, _plex_item_id, photo_videos_key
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
        client = PlexServer(server_config)
        try:
            plex = client._connect()  # noqa: SLF001 — sibling-module access by design
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "Could not connect to Plex server {!r} for recently-added scan: {}. This job finds no items.",
                server_config.name or server_config.id,
                exc,
            )
            return

        try:
            sections = retry_plex_call(plex.library.sections)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "Could not list Plex sections on server {!r}: {}.",
                server_config.name or server_config.id,
                exc,
            )
            return

        wanted = previews_library_ids(server_config, library_ids)
        if wanted == []:
            return
        wanted_ids: set[str] | None = set(wanted) if wanted is not None else None
        saved = {str(lib.id): lib for lib in server_config.libraries}
        cutoff = datetime.now(UTC) - timedelta(hours=lookback_hours)
        cutoff_naive = cutoff.replace(tzinfo=None)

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
            except Exception as exc:  # noqa: BLE001
                logger.debug(
                    "Plex addedAt filter failed on {!r} ({}); falling back to sort-by-addedAt scan",
                    getattr(section, "title", "?"),
                    exc,
                )
                try:
                    results = retry_plex_call(newest_first)
                except Exception as exc2:  # noqa: BLE001
                    logger.warning(
                        "Recently-added scan: could not search Plex library {!r} ({}: {}). "
                        "Skipping this library for this run.",
                        getattr(section, "title", "?"),
                        type(exc2).__name__,
                        exc2,
                    )
                    continue

            # GitHub #226 — see utils.to_utc_naive docstring; comparing
            # a naive UTC cutoff to a naive *local* added_at silently
            # dropped every item on UTC-behind hosts.
            from ..utils import to_utc_naive

            for item in results or []:
                added_at = getattr(item, "addedAt", None)
                if isinstance(added_at, datetime):
                    added_naive = to_utc_naive(added_at)
                    if added_naive < cutoff_naive:
                        # Newest-first iteration; below the window means stop.
                        break
                locations = _extract_item_locations(item)
                if not locations:
                    continue
                title = (
                    _build_episode_title(item) if metadata_type == "episode" else str(getattr(item, "title", "") or "")
                )
                # Use the bare ratingKey, not item.key. PlexAPI's m.key is the
                # URL "/library/metadata/<id>"; passing that downstream would
                # double the prefix when PlexBundleAdapter builds
                # /library/metadata/{item_id}/tree, which silently 404s and
                # marks every recently-added item as SKIPPED_NOT_INDEXED.
                # See servers/plex.py::_plex_item_id for the same gotcha on
                # the full-library scan path.
                item_id = _plex_item_id(item)
                original_title = different_title(_listed_original_title(item), title) if libtype == "movie" else None
                # One item per file, as a full scan lists them: an item can hold several versions or parts.
                for location in locations:
                    for canonical in self._canonical_paths_for(location, server_config):
                        yield ProcessableItem(
                            canonical_path=canonical,
                            server_id=server_config.id,
                            item_id_by_server={server_config.id: item_id} if item_id else {},
                            title=title,
                            library_id=section_id or None,
                            original_title=original_title,
                        )


register_processor(ServerType.PLEX, PlexProcessor())
