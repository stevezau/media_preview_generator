"""Shared :class:`VendorProcessor` logic for every vendor.

The pieces that only need :class:`MediaServer`'s public interface
(``list_libraries`` / ``list_items`` / ``resolve_item_to_remote_path``)
live here. Subclasses override exactly two methods:

* :meth:`_make_client` — vendor-specific :class:`MediaServer` factory.
* :meth:`scan_recently_added` — vendor-specific recently-added query
  (plexapi for Plex; ``/Items?SortBy=DateCreated`` for Emby/Jellyfin).

Mirrors the per-vendor pattern in ``servers/`` and ``output/`` while
keeping every byte of duplicated code out of the per-vendor modules.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Iterable, Iterator
from typing import Any

from loguru import logger

from ..scan_filters import ScanFilters
from ..servers.base import Library, MediaServer, ServerConfig
from ..servers.ownership import apply_path_mappings
from ..servers.registry import ServerRegistry
from ..utils import redact_secrets
from .types import ProcessableItem


class LibrariesNotListedError(RuntimeError):
    """Some libraries couldn't be listed, or only in part. The scan yielded everything else before raising this.

    Args:
        failures: Each library's name and the reason it couldn't be listed, secrets already masked.
    """

    def __init__(self, failures: list[tuple[str, str]]) -> None:
        super().__init__("; ".join(f"{library} ({reason})" for library, reason in failures))


def previews_library_ids(server_config: ServerConfig, library_ids: list[str] | None) -> list[str] | None:
    """The libraries a preview scan walks: ``library_ids`` (or every library) with Previews on.

    A library the server has but the saved list doesn't is left out: no server owns its files, so each of them would
    end as a skip.

    Args:
        server_config: The server being scanned.
        library_ids: The libraries the job asked for, or None for all.

    Returns:
        Library ids to walk (possibly empty), or None for every library: a server with no saved library list
        walks them all.
    """
    if not server_config.libraries:
        return library_ids or None
    previews_on = [str(lib.id) for lib in server_config.libraries if lib.enabled]
    if library_ids:
        return [lib_id for lib_id in library_ids if lib_id in previews_on]
    return previews_on


class _MediaServerProcessor:
    """Reusable base for processors that wrap a :class:`MediaServer`.

    Most of :class:`VendorProcessor` is vendor-agnostic the moment a
    :class:`MediaServer` is in hand — every adapter already exposes
    ``list_libraries``, ``list_items``, and ``resolve_item_to_remote_path``
    in the same shape. Subclasses only have to identify the vendor and
    teach the recently-added scan how the vendor sorts by added-date.
    """

    vendor_name: str = "Media server"

    def _make_client(self, server_config: ServerConfig) -> MediaServer:
        """Construct the live :class:`MediaServer` for this config."""
        return ServerRegistry.build_server(server_config)

    # --------------------------------------------------------------- helpers
    def _canonical_paths_for(self, remote_path: str, server_config: ServerConfig) -> list[str]:
        """Apply the server's path_mappings to a single remote path.

        Mirrors the dispatcher's path-resolution semantics — same helper,
        same fall-back-to-raw-path behaviour — so the publisher and the
        enumerator can never disagree on the canonical form.
        """
        return apply_path_mappings(remote_path, server_config.path_mappings or [])

    # -------------------------------------------------------- VendorProcessor
    def list_libraries(self, server_config: ServerConfig) -> list[Library]:
        client = self._make_client(server_config)
        try:
            return client.list_libraries()
        except Exception as exc:  # noqa: BLE001 — protocol contract is "empty list on failure"
            logger.warning(
                "Could not list libraries on {} server {!r}: {}. "
                "It is skipped until this works. "
                "Check its URL, token and library access.",
                self.vendor_name,
                server_config.name or server_config.id,
                exc,
            )
            return []

    def list_canonical_paths(
        self,
        server_config: ServerConfig,
        *,
        library_ids: list[str] | None = None,
        sort_by: str | None = None,
        filters: ScanFilters | None = None,
        cancel_check: Callable[[], bool] | None = None,
        progress_callback: Callable[[int, int, str], None] | None = None,
    ) -> Iterator[ProcessableItem]:
        """Walk every video in the server's wanted libraries (see ``VendorProcessor.list_canonical_paths``).

        Raises:
            LibrariesNotListedError: After the last library, when any of them couldn't be listed in full.
            Exception: The server couldn't list its libraries.
        """
        client = self._make_client(server_config)
        available = client.list_libraries()
        wanted = previews_library_ids(server_config, library_ids)
        targets = [lib for lib in available if lib.enabled and (wanted is None or lib.id in wanted)]
        if not targets:
            logger.info(
                "No libraries to scan on {} server {!r} (library_ids={}).",
                self.vendor_name,
                server_config.name or server_config.id,
                library_ids,
            )
            return

        def library_items(position: int, library: Library) -> Iterator[ProcessableItem]:
            # Announce the per-library query at INFO so both the app
            # log and the per-job log panel show user-meaningful
            # progress. Large TV libraries (10k+ items) can take a while
            # to enumerate; without this the UI appears frozen.
            logger.info(
                "Querying library {}/{}: {!r} (this can take a while for large libraries)",
                position,
                len(targets),
                library.name,
            )
            if progress_callback is not None:
                progress_callback(position, len(targets), f"Querying {library.name} ({position}/{len(targets)})…")

            media_items = client.list_items(library.id, sort_by=sort_by)
            excluded: Counter[str] = Counter()
            if filters is not None and filters.active:
                media_items = filters.select(
                    media_items, excluded=excluded, cancel_check=cancel_check, library_kind=library.kind
                )
            items_yielded = 0
            for media_item in media_items:
                if cancel_check is not None and cancel_check():
                    return
                for processable in self._yield_processable_for(media_item, library, server_config):
                    items_yielded += 1
                    yield processable
            if filters is not None and filters.active:
                logger.info(
                    "Filters kept {} and excluded {} item(s) in {!r}: {}",
                    items_yielded,
                    sum(excluded.values()),
                    library.name,
                    ", ".join(f"{reason}: {count}" for reason, count in sorted(excluded.items())) or "no exclusions",
                )
            # Post-library summary so the log tells a complete story:
            # "Querying TV Shows…" → "Found 12,458 items in TV Shows".
            logger.info(
                "Found {} item(s) in {!r} (library {}/{})",
                items_yielded,
                library.name,
                position,
                len(targets),
            )

        yield from self._walk_libraries(
            server_config,
            ((library.name, library_items(position, library)) for position, library in enumerate(targets, start=1)),
            cancel_check=cancel_check,
        )

    def _walk_libraries(
        self,
        server_config: ServerConfig,
        listings: Iterable[tuple[str, Iterator[ProcessableItem]]],
        *,
        cancel_check: Callable[[], bool] | None = None,
    ) -> Iterator[ProcessableItem]:
        """Yield each library's items, going on after one that can't be listed.

        Args:
            server_config: The server being scanned.
            listings: Each library's name and its items, listed as they are read.
            cancel_check: Stops the walk before the next library when it returns True.

        Raises:
            LibrariesNotListedError: After the last library, when any of them couldn't be listed in full. The job
                turns it into a warning, so a scan that missed files never ends as a plain success.
        """
        failures: list[tuple[str, str]] = []
        for library, items in listings:
            if cancel_check is not None and cancel_check():
                logger.info("Cancelled. Stopping the {} scan.", self.vendor_name)
                return
            try:
                yield from items
            except Exception as exc:
                reason = redact_secrets(f"{type(exc).__name__}: {exc}")
                logger.warning(
                    "Couldn't list all of library {!r} on {} server {!r}: {}. "
                    "Going on with the next library. Run the job again to pick up the missed files.",
                    library,
                    self.vendor_name,
                    server_config.name or server_config.id,
                    reason,
                )
                failures.append((library, reason))
        if failures:
            raise LibrariesNotListedError(failures)

    def scan_recently_added(  # pragma: no cover - overridden
        self,
        server_config: ServerConfig,
        *,
        lookback_hours: float,
        library_ids: list[str] | None = None,
    ) -> Iterator[ProcessableItem]:
        """Vendor-specific recently-added query — subclasses must override.

        Plex uses ``plex.library.recentlyAdded()``; Emby/Jellyfin both use
        ``/Items?SortBy=DateCreated``. Implementations must filter to the
        ``lookback_hours`` window themselves and yield ProcessableItems
        with canonical_path already path-mapped.
        """
        raise NotImplementedError

    def resolve_canonical_path(
        self,
        server_config: ServerConfig,
        *,
        item_id: str,
    ) -> str | None:
        """Vendor item-id → local canonical path. Used by webhook flows."""
        client = self._make_client(server_config)
        try:
            remote_path = client.resolve_item_to_remote_path(item_id)
        except Exception as exc:  # noqa: BLE001
            logger.warning(
                "Could not resolve {} item id {!r} on server {!r}: {}",
                self.vendor_name,
                item_id,
                server_config.name or server_config.id,
                exc,
            )
            return None
        if not remote_path:
            return None
        candidates = self._canonical_paths_for(remote_path, server_config)
        return candidates[0] if candidates else None

    # ----------------------------------------------------------------- internal
    def _yield_processable_for(
        self,
        media_item: Any,
        library: Library,
        server_config: ServerConfig,
    ) -> Iterator[ProcessableItem]:
        """Convert one :class:`MediaItem` into ProcessableItems.

        A single item maps to one media file but possibly several local
        canonical paths when the user has multi-mount path mappings
        (mergerfs et al.). We yield one ProcessableItem per candidate so
        the dispatcher can pick whichever the worker can actually read.
        """
        remote_path = getattr(media_item, "remote_path", "") or ""
        if not remote_path:
            return
        item_id = getattr(media_item, "id", "") or ""
        title = getattr(media_item, "title", "") or remote_path
        for canonical in self._canonical_paths_for(remote_path, server_config):
            yield ProcessableItem(
                canonical_path=canonical,
                server_id=server_config.id,
                item_id_by_server={server_config.id: item_id} if item_id else {},
                title=title,
                library_id=library.id,
                original_title=getattr(media_item, "original_title", None),
            )
