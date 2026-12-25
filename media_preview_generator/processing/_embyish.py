"""Shared recently-added scanner for Emby + Jellyfin.

Both vendors expose the same ``/Items?SortBy=DateCreated`` endpoint
on the same JSON shape — the only difference between them sits at
the auth header level (handled by ``_request`` in
:mod:`media_preview_generator.servers._embyish`). This module hosts
the shared scan so neither :mod:`.emby` nor :mod:`.jellyfin` has to
repeat it.

Library enumeration + item walking + path resolution come from
:class:`._shared._MediaServerProcessor` — those work the same for any
vendor with a ``MediaServer`` adapter.
"""

from __future__ import annotations

from collections.abc import Iterator
from datetime import UTC, datetime, timedelta
from typing import Any

from loguru import logger

from ..scan_filters import parse_added_at
from ..servers._embyish import _NO_BOXSET_COLLAPSE, EmbyApiClient, _format_emby_title
from ..servers.base import ServerConfig, different_title
from ._shared import _MediaServerProcessor, previews_library_ids
from .types import ProcessableItem

# Items asked for per request. Smaller than the full scan's page because these requests get the client's default timeout.
_RECENT_PAGE_SIZE = 500


class _EmbyishProcessor(_MediaServerProcessor):
    """Adds the shared Emby/Jellyfin recently-added scan to the base."""

    def _make_client(self, server_config: ServerConfig) -> EmbyApiClient:  # pragma: no cover - overridden
        raise NotImplementedError

    def scan_recently_added(
        self,
        server_config: ServerConfig,
        *,
        lookback_hours: float,
        library_ids: list[str] | None = None,
    ) -> Iterator[ProcessableItem]:
        """Walk items added in the last ``lookback_hours``.

        Asks each library for its newest items first and stops at the first one older than that.

        Raises:
            LibrariesNotListedError: After the last library, when any of them couldn't be listed in full.
        """
        client: EmbyApiClient = self._make_client(server_config)
        params: dict[str, Any] = {
            "IncludeItemTypes": "Movie,Episode",
            "Recursive": "true",
            "Fields": "Path,DateCreated,MediaSourceCount,OriginalTitle",
            "SortBy": "DateCreated",
            "SortOrder": "Descending",
            "Limit": _RECENT_PAGE_SIZE,
            **_NO_BOXSET_COLLAPSE,
        }
        wanted = previews_library_ids(server_config, library_ids)
        # One query per library: Emby 500s and Jellyfin 400s on a comma-joined
        # ParentId (#432). None means no saved library list, so walk them all.
        parent_ids: list[str | None] = list(wanted) if wanted is not None else [None]

        cutoff = datetime.now(UTC) - timedelta(hours=lookback_hours)

        names = {str(library.id): library.name for library in server_config.libraries or []}

        def recent(parent_id: str | None) -> Iterator[ProcessableItem]:
            query = {**params, "ParentId": parent_id} if parent_id else params
            return self._recent_items(client, query, cutoff, server_config, library_id=parent_id)

        yield from self._walk_libraries(
            server_config,
            (
                (names.get(str(parent_id)) or parent_id or "all libraries", recent(parent_id))
                for parent_id in parent_ids
            ),
        )

    def _recent_items(
        self,
        client: EmbyApiClient,
        params: dict[str, Any],
        cutoff: datetime,
        server_config: ServerConfig,
        *,
        library_id: str | None,
    ) -> Iterator[ProcessableItem]:
        """Yield one ProcessableItem per version of each item ``params`` returns that was added after ``cutoff``."""
        for raw in _rows_added_since(client, params, cutoff):
            # #268 (Emby/Jellyfin): emit one ProcessableItem per *version*
            # so a recently-added multi-version item previews every version,
            # keyed by each version's own MediaSource id (off-media trickplay
            # is per-GUID). Single-version items pay no extra round-trip.
            title = _format_emby_title(raw)
            is_movie = str(raw.get("Type") or "").lower() == "movie"
            original_title = different_title(raw.get("OriginalTitle"), title) if is_movie else None
            for version_id, version_path in client.media_item_versions(raw):
                for canonical in self._canonical_paths_for(version_path, server_config):
                    yield ProcessableItem(
                        canonical_path=canonical,
                        server_id=server_config.id,
                        item_id_by_server={server_config.id: version_id},
                        title=title or version_path,
                        library_id=library_id,
                        original_title=original_title,
                    )


def _rows_added_since(client: EmbyApiClient, params: dict[str, Any], cutoff: datetime) -> Iterator[dict[str, Any]]:
    """Yield the ``/Items`` rows added after ``cutoff``, a page at a time.

    Args:
        client: The server to ask.
        params: The query, sorted newest first; its ``Limit`` is the page size.
        cutoff: The oldest added date wanted.
    """
    start_index = 0
    while True:
        rows = client.fetch_items({**params, "StartIndex": start_index})
        for raw in rows:
            if not isinstance(raw, dict):
                continue
            added_at = parse_added_at(raw.get("DateCreated"), naive_is_utc=True)
            if added_at is None:
                logger.debug(
                    "Recently added scan left out {!r}: its added date {!r} can't be read.",
                    raw.get("Name") or raw.get("Path"),
                    raw.get("DateCreated"),
                )
                continue
            if added_at < cutoff:
                return
            yield raw
        if len(rows) < params["Limit"]:
            return
        start_index += len(rows)
