"""Plex's libraries and the items in them: listing, searching, path lookup, partial scans and webhooks."""

from __future__ import annotations

import os
from collections.abc import Callable, Collection, Iterator
from functools import partial
from typing import TYPE_CHECKING, Any, NamedTuple
from urllib.parse import quote

from loguru import logger

from ..config.paths import expand_path_mapping_candidates
from ..rating_key import bare_rating_key
from ..scan_filters import metadata_id, metadata_integer, parse_added_at
from ..search import SearchQuery
from ..search.rank import filter_and_rank
from ..utils import redact_secrets
from .base import (
    NO_ANSWER_ERRORS,
    PHOTO_LIBRARY_KIND,
    ItemLookupError,
    Library,
    MediaItem,
    MediaSuggestion,
    ServerNoAnswerError,
    WebhookEvent,
    different_title,
)
from .path_match import ends_in, folder_and_name, path_key

if TYPE_CHECKING:
    import xml.etree.ElementTree as ET

from .plex_connection import PlexConnection

# Libraries are listed one page at a time so a full scan never holds the whole library in memory: one call
# for a 121k-episode library peaked at ~2 GB per job, and the worker never handed that memory back to the
# system.
_LIST_ITEMS_PAGE_SIZE = 1000

# A section's ``METADATA_TYPE`` -> the ``type=`` id of the videos it lists. Libraries of any other type hold none.
PLEX_VIDEO_TYPE_IDS: dict[str, int] = {"movie": 1, "episode": 4, PHOTO_LIBRARY_KIND: 12}


def photo_videos_key(section_key: str | int, *, sort: str, added_since: int = 0) -> str:
    """The Plex request that lists every video in a photo library.

    Without the ``addedAt>>`` filter Plex leaves out every video inside an album, and plexapi's ``section.search``
    refuses filters and sorts for clips. The id keeps pages from overlapping: many clips share one added time.

    Args:
        section_key: The library section's key.
        sort: Plex sort, e.g. ``addedAt:desc``.
        added_since: Unix time the videos must be newer than; 0 lists them all.
    """
    return f"/library/sections/{section_key}/all?type=12&addedAt>>={added_since}&sort={sort},id:asc"


def _search_hubs(plex: Any, query: SearchQuery, limit: int) -> list[Any]:
    """Ask Plex's own search for a query.

    The cleaned-up query has spaces for underscores, but Plex treats ``IMG_5858`` (how phones name videos) as one word
    and finds it only with the underscore. So a query with one is tried as typed first.
    """
    from ..plex_client import retry_plex_call

    as_typed = retry_plex_call(plex.search, query=query.raw.strip(), limit=limit) if "_" in query.raw else []
    return as_typed or retry_plex_call(plex.search, query=query.title, limit=limit)


def _search_in_pages(section: Any, retry: Callable[..., Any], search_kwargs: dict[str, Any]) -> Iterator[Any]:
    """Yield a library section's items, asking Plex for one page at a time.

    Each page is dropped before the next is fetched, so a full listing never holds the whole library.

    Args:
        section: The plexapi library section to list.
        retry: ``retry_plex_call``, applied to each page request.
        search_kwargs: Extra ``section.search()`` arguments (sort, libtype). A photo library uses only ``sort``.

    Yields:
        plexapi items in the order Plex returns them.
    """
    start = 0
    fetch: Callable[..., Any] = section.search
    if section.METADATA_TYPE == PHOTO_LIBRARY_KIND:
        key = photo_videos_key(section.key, sort=search_kwargs.get("sort", "addedAt:asc"))
        fetch, search_kwargs = partial(section._server.fetchItems, key), {}
    while True:
        page = retry(
            fetch,
            container_start=start,
            container_size=_LIST_ITEMS_PAGE_SIZE,
            maxresults=_LIST_ITEMS_PAGE_SIZE,
            **search_kwargs,
        )
        yield from page
        if len(page) < _LIST_ITEMS_PAGE_SIZE:
            return
        start += len(page)


def _hit_locations(hit: Any) -> list[str]:
    """A search hit's file or folder paths; empty when they can't be read (plexapi may reload the item for them)."""
    from ..plex_client import extract_item_locations

    try:
        return extract_item_locations(hit)
    except Exception as exc:
        logger.debug("Can't read a Plex search hit's locations: {}", exc)
        return []


def _listed_original_title(m: Any) -> object:
    """The ``originalTitle`` a listing already carries; None when it has none.

    Plain attribute access on a plexapi item that lacks the attribute reloads the item (one more Plex request per
    film), so only what the listing loaded is read.
    """
    return vars(m).get("originalTitle")


def section_by_key(sections: list[Any], library_id: str) -> Any | None:
    """The library section with this key in an already fetched section list, else None."""
    return next((s for s in sections if str(getattr(s, "key", "") or "") == str(library_id)), None)


def _plex_item_id(m: Any) -> str:
    """Return Plex's bare ``ratingKey`` for ``m`` (e.g. ``"54321"``).

    Why: PlexAPI's ``m.key`` is the URL ``/library/metadata/<id>`` — passing it
    downstream as ``item_id`` doubles the prefix when ``PlexBundleAdapter`` builds
    ``/library/metadata/{item_id}/tree``, which silently 404s and reports
    ``skipped_not_indexed`` for every item in a Plex-pinned scan.
    """
    raw = getattr(m, "ratingKey", None)
    if raw not in (None, ""):
        return str(raw)
    key = str(getattr(m, "key", "") or "")
    return key.rsplit("/", 1)[-1] if key else key


def _extract_plex_bundle_metadata(m: Any) -> tuple[tuple[str, str], ...]:
    """Capture every MediaPart's ``(hash, file)`` pair from a plexapi item.

    plexapi's ``section.search()`` returns Movie/Episode objects with
    ``item.media[*].parts[*]`` already loaded — including the ``hash``
    attribute that PlexBundleAdapter would otherwise re-fetch one item
    at a time via ``/library/metadata/{id}/tree``. Capturing the hash
    here turns N sequential network round-trips per scan into 0.

    Returns an empty tuple when the item carries no parts (rare, but
    can happen for items still being analysed). The publisher then
    falls back to the per-item ``/tree`` lookup so behaviour matches
    the pre-streamlining path for un-indexed items.
    """
    pairs: list[tuple[str, str]] = []
    for media in getattr(m, "media", None) or []:
        for part in getattr(media, "parts", None) or []:
            h = str(getattr(part, "hash", "") or "")
            f = str(getattr(part, "file", "") or "")
            if h and f:
                pairs.append((h, f))
    return tuple(pairs)


class ListingRow(NamedTuple):
    """What a scan lists for one Plex item."""

    item_id: str
    title: str
    original_title: str | None
    locations: list[str]


def listing_row(item: Any, kind: str) -> ListingRow:
    """The listing row of a plexapi item found in a library of ``kind`` (its ``METADATA_TYPE``).

    ``locations`` has one entry per file: an item can hold several versions (1080p + 4K) or parts, and each gets its
    own preview.
    """
    from ..plex_client import build_episode_title, extract_item_locations

    title = build_episode_title(item) if kind == "episode" else str(getattr(item, "title", "") or "")
    original_title = different_title(_listed_original_title(item), title) if kind == "movie" else None
    return ListingRow(_plex_item_id(item), title, original_title, extract_item_locations(item))


def _part_files(item: Any) -> list[str]:
    """The files of a plexapi item's own versions (``media[*].parts[*].file``)."""
    return [
        str(file)
        for media in (getattr(item, "media", None) or [])
        for part in (getattr(media, "parts", None) or [])
        if (file := getattr(part, "file", None))
    ]


def _leaf_items(item: Any, server_name: str) -> list[Any]:
    """The playable items under ``item``: a show or season's episodes, else the item itself."""
    from ..plex_client import retry_plex_call

    item_type = (getattr(item, "type", "") or "").lower()
    if item_type in {"movie", "episode", "track", "clip"}:
        return [item]
    try:
        if hasattr(item, "episodes"):
            # ``.episodes()`` asks Plex, so it is retried like any other request.
            return list(retry_plex_call(item.episodes) or [])
    except Exception as exc:
        logger.warning(
            "[{}] Couldn't list the episodes of {!r} (type={}, ratingKey={}): {}. Using the item's own files, "
            "which may be none.",
            server_name,
            getattr(item, "title", "?"),
            item_type or "?",
            getattr(item, "ratingKey", "?"),
            redact_secrets(f"{type(exc).__name__}: {exc}"),
        )
    return [item]


class PlexLibrary(PlexConnection):
    """Finding things in a Plex server's libraries."""

    def _enabled_library_ids(self) -> set[str]:
        return {str(lib.id) for lib in self._server_config.libraries if lib.enabled}

    def list_libraries(self) -> list[Library]:
        """Enumerate libraries from Plex, applying the user's enabled-list filter.

        Each saved library's ``enabled`` flag decides, so unticking every library means none is enabled. With no
        saved libraries, every library but a photo one is enabled.

        Raises:
            Exception: Plex couldn't be reached, or refused.
        """
        from ..plex_client import retry_plex_call

        sections = retry_plex_call(self.connect().library.sections)

        saved = {str(lib.id): lib for lib in self._server_config.libraries}

        libraries: list[Library] = []
        for section in sections:
            section_key = str(getattr(section, "key", "") or "")
            section_title = str(getattr(section, "title", "") or "")
            locations = tuple(str(loc) for loc in (getattr(section, "locations", None) or []))
            kind = getattr(section, "METADATA_TYPE", None)
            if saved:
                # Library not in the snapshot at all → treat as disabled
                # (the user hasn't ticked it). Library in the snapshot →
                # respect its explicit enabled state.
                enabled = section_key in saved and saved[section_key].enabled_as(kind)
            else:
                # A photo library can hold thousands of phone videos, so the user switches it on.
                enabled = kind != PHOTO_LIBRARY_KIND
            libraries.append(
                Library(
                    id=section_key,
                    name=section_title,
                    remote_paths=locations,
                    enabled=enabled,
                    kind=kind,
                    agent=str(getattr(section, "agent", "") or ""),
                )
            )
        return libraries

    def listing_videos(self, key: str, *, cancel_check: Callable[[], bool] | None = None) -> Iterator[ET.Element]:
        """The raw ``<Video>`` elements of a listing, asked for a page at a time.

        Args:
            key: The request path. It needs a sort that ends in a unique field, or pages can overlap.
            cancel_check: Ends the wait for another try once it returns True.

        Raises:
            Exception: A page couldn't be read, on any try.
        """
        from ..plex_client import retry_plex_call

        start = 0
        while True:
            page = retry_plex_call(
                self.connect().query,
                key,
                headers={"X-Plex-Container-Start": str(start), "X-Plex-Container-Size": str(_LIST_ITEMS_PAGE_SIZE)},
                cancel_check=cancel_check,
            )
            videos = page.findall("Video")
            yield from videos
            if len(videos) < _LIST_ITEMS_PAGE_SIZE:
                return
            start += len(videos)

    def list_items(
        self, library_id: str, *, sort_by: str | None = None, cancel_check: Callable[[], bool] | None = None
    ) -> Iterator[MediaItem]:
        """Yield :class:`MediaItem` objects for a single library by id.

        Scans one section, so the publisher-list dispatcher can request items per server.

        Args:
            library_id: The section's key.
            sort_by: ``newest`` or ``oldest`` by date added; anything else keeps Plex's order.
            cancel_check: True once the job is cancelled, which ends a wait for a retry.

        Raises:
            LookupError: The server has no library with that id.
            Exception: A page couldn't be read. The items yielded by then are only part of the library.
        """
        from ..plex_client import (
            retry_plex_call,
        )

        retry = partial(retry_plex_call, cancel_check=cancel_check)
        sections = retry(self.connect().library.sections)
        target = section_by_key(sections, library_id)
        if target is None:
            raise LookupError(
                f"Plex library with id {library_id} no longer exists on the server: it may have been deleted or "
                "renamed. Open the Servers page, click 'Refresh libraries' on this Plex entry, and re-tick the "
                "libraries you want to process."
            )

        search_kwargs = {}
        if sort_by == "newest":
            search_kwargs["sort"] = "addedAt:desc"
        elif sort_by == "oldest":
            search_kwargs["sort"] = "addedAt:asc"
        if target.METADATA_TYPE == "episode":
            search_kwargs["libtype"] = "episode"
        if target.METADATA_TYPE not in PLEX_VIDEO_TYPE_IDS:
            logger.info(
                "Skipping Plex library {} (unsupported METADATA_TYPE={})",
                target.title,
                target.METADATA_TYPE,
            )
            return
        kind = target.METADATA_TYPE
        logger.info(
            "Plex library {!r}: listing {}s from the server, {} at a time (this can take a while for large libraries)…",
            target.title,
            kind,
            _LIST_ITEMS_PAGE_SIZE,
        )
        listed = 0
        for m in _search_in_pages(target, retry, search_kwargs):
            listed += 1
            row = listing_row(m, kind)
            if not row.locations:
                continue
            # The shared ``bundle_metadata`` holds every version's (hash, file) pair; PlexBundleAdapter picks each
            # version's bundle hash by matching the per-item path.
            bundle_md = _extract_plex_bundle_metadata(m)
            for location in row.locations:
                yield MediaItem(
                    id=row.item_id,
                    library_id=str(target.key),
                    title=row.title,
                    remote_path=location,
                    bundle_metadata=bundle_md,
                    added_at=parse_added_at(getattr(m, "addedAt", None), naive_is_utc=False),
                    media_type=kind,
                    series_id=metadata_id(getattr(m, "grandparentRatingKey", None)),
                    season_number=metadata_integer(getattr(m, "parentIndex", None)),
                    year=metadata_integer(getattr(m, "year", None), minimum=1),
                    original_title=row.original_title,
                )
        logger.info("Plex library {!r}: received {} {}(s) from the server.", target.title, listed, kind)

    def _ranked_hits(self, query: str, limit: int) -> tuple[SearchQuery, list[tuple[str, Any]]]:
        """Plex's own search for ``query``, ranked: the parsed query and ``(kind, plexapi object)`` pairs.

        ``/hubs/search`` covers every library: the per-server library selection is for processing, not browsing.
        ``kind`` is ``.type`` first: a show hit's ``METADATA_TYPE`` can be "episode" (what the hub holds).

        Raises:
            Exception: Plex couldn't be reached, or refused.
        """
        from ..plex_client import build_episode_title

        sq = SearchQuery.parse(query)
        if sq.is_empty:
            return sq, []

        candidates: list[tuple[str, str, tuple[str, Any]]] = []
        for hit in _search_hubs(self.connect(), sq, limit) or []:
            try:
                kind = str(getattr(hit, "type", "") or getattr(hit, "METADATA_TYPE", "")).lower()
                title = build_episode_title(hit) if kind == "episode" else (getattr(hit, "title", "") or "")
                candidates.append((title, kind, (kind, hit)))
            except Exception as exc:
                logger.debug("Skipping Plex search hit due to projection error: {}", exc)

        return sq, filter_and_rank(sq, candidates, limit=limit * 2)

    def search_suggestions(self, query: str, limit: int = 20) -> list[MediaSuggestion]:
        """Container-level hits for the Manual Generation picker.

        Shows stay whole: a show hit becomes one suggestion carrying its folder
        ``locations`` (Plex spreads a show across disks, so every one is kept). Movies and episode hits become leaf
        suggestions. When the query carries ``S##E##`` a show is drilled straight to that one episode. A hit that
        can't be read is skipped.

        Raises:
            Exception: Plex couldn't be reached, or refused.
        """
        from ..plex_client import build_episode_title, retry_plex_call

        sq, ranked = self._ranked_hits(query, limit)

        def _suggestion(kind: str, hit: Any) -> MediaSuggestion:
            library_id = str(getattr(hit, "librarySectionID", "") or "")
            if kind == "show" and sq.has_episode:
                hit, kind = retry_plex_call(hit.episode, season=sq.season, episode=sq.episode), "episode"
            elif kind == "show":
                # The dispatcher expands the show's folders into episodes. leafCount (the episode count) rides
                # along on the hub result, so it's free display metadata.
                leaf = getattr(hit, "leafCount", None)
                return MediaSuggestion(
                    kind="show",
                    title=getattr(hit, "title", "") or "",
                    year=getattr(hit, "year", None),
                    remote_paths=tuple(_hit_locations(hit)),
                    library_id=library_id,
                    child_count=leaf if isinstance(leaf, int) else None,
                )
            elif kind not in ("episode", "clip"):
                kind = "movie"
            return MediaSuggestion(
                kind=kind,
                title=build_episode_title(hit) if kind == "episode" else (getattr(hit, "title", "") or ""),
                year=getattr(hit, "year", None),
                remote_paths=tuple(_hit_locations(hit)),
                library_id=library_id,
            )

        suggestions: list[MediaSuggestion] = []
        seen: set[tuple[str, tuple[str, ...]]] = set()
        for kind, hit in ranked:
            if len(suggestions) >= limit:
                break
            try:
                suggestion = _suggestion(kind, hit)
            except Exception as exc:
                logger.debug("Skipping Plex suggestion hit due to projection error: {}", exc)
                continue
            key = (suggestion.kind, suggestion.remote_paths)
            if suggestion.remote_paths and key not in seen:
                seen.add(key)
                suggestions.append(suggestion)
        return suggestions

    def resolve_item_to_remote_path(self, item_id: str) -> str | None:
        """The first file of ``item_id`` (see :meth:`resolve_item_to_remote_paths`), else None."""
        versions = self.resolve_item_to_remote_paths(item_id)
        return versions[0][1] if versions else None

    def _fetch_item(self, item_id: str) -> Any:
        from ..plex_client import retry_plex_call

        bare = bare_rating_key(item_id)
        if bare is None:
            raise ValueError(f"Plex item id {item_id!r} is not numeric")
        return retry_plex_call(self.connect().fetchItem, int(bare))

    def resolve_item_to_remote_paths(self, item_id: str) -> list[tuple[str, str]]:
        """Return ``[(ratingKey, file)]`` for EVERY version (MediaPart) of ``item_id``.

        A Plex item can hold several versions (1080p + 4K); a webhook that resolved only one would preview only that
        one. All versions share the bare ratingKey as their id; :class:`PlexBundleAdapter` selects each version's
        bundle hash by matching the per-version canonical path. A show or season has no file of its own, so it gives
        an empty list here; :meth:`webhook_item_files` walks to its episodes. Any failure also gives an empty list,
        which the dispatcher routes into the slow-backoff retry queue.
        """
        bare = bare_rating_key(item_id)
        if bare is None:
            logger.debug("Plex item id {!r} is not numeric", item_id)
            return []
        try:
            item = self._fetch_item(bare)
        except Exception as exc:
            logger.debug("Plex fetchItem({}) failed: {}", item_id, exc)
            return []
        return [(bare, file) for file in _part_files(item)]

    def webhook_item_files(self, item_id: str) -> tuple[list[tuple[str, str]], dict[str, Any]]:
        """Every file under the item a ``library.new`` webhook names, and the fields its title is made from.

        A show or season has no file of its own, so its episodes' files are returned, each under the episode's own
        ratingKey. Kept apart from :meth:`resolve_item_to_remote_paths`, which lists one item's versions (the
        Inspector asks it that).

        Args:
            item_id: The item's ratingKey or metadata path.

        Returns:
            ``([(ratingKey, file)], fields)``; ``fields`` holds the item's ``type``, ``title``, ``year``,
            ``grandparentTitle``, ``parentIndex`` and ``index``.

        Raises:
            ValueError: ``item_id`` isn't a ratingKey.
            plexapi.exceptions.NotFound: Plex has no such item.
            Exception: Plex couldn't be asked (unreachable, refused).
        """
        item = self._fetch_item(item_id)
        files = [
            (str(getattr(leaf, "ratingKey", "") or ""), file)
            for leaf in _leaf_items(item, self.name)
            for file in _part_files(leaf)
        ]
        fields = {name: getattr(item, name, "") for name in ("type", "title", "grandparentTitle")}
        fields |= {name: getattr(item, name, None) for name in ("year", "parentIndex", "index")}
        return files, fields

    def _resolve_one_path(self, server_view_path: str, *, library_ids: Collection[str] | None = None) -> str | None:
        """The first Plex ratingKey :meth:`_items_at_path` finds for ``server_view_path``, or None."""
        return next((key for key, _file in self._items_at_path(server_view_path, library_ids=library_ids)), None)

    def _items_at_path(
        self, server_view_path: str, *, library_ids: Collection[str] | None = None
    ) -> Iterator[tuple[str, str]]:
        """Yield ``(ratingKey, file)`` for each item holding the file at ``server_view_path``.

        Uses Plex's per-section ``type=<media_type>&file=<basename>``
        filter — an indexed equality lookup against MediaPart.file
        scoped to a single Plex media type, sub-second on libraries
        of any size. The ``type=`` parameter is REQUIRED: without it
        Plex answers HTTP 500 and no path resolves. It is 1 for movies
        and 4 for episodes, derived from the section's ``METADATA_TYPE``.

        A file whose whole path equals ``server_view_path``, or a path-mapped
        form of it, wins. Without one, a file in a folder of the same name (the
        show's folder too, for a season folder) counts only when every such hit
        is one and the same file, because guessing would pick another item.
        Yields nothing when no match exists. A file in two libraries, or a
        multi-episode file, yields each item.

        ``library_ids`` (section keys) replaces the preview-library filter
        below: Intro & Credits passes the libraries that hold the file,
        which can have previews turned off.

        Raises:
            ItemLookupError: Nothing was found, and Plex couldn't be asked about at least one library.
            ServerNoAnswerError: The same, when Plex gave no HTTP answer; no further library was asked.
        """
        from ..plex_client import retry_plex_call

        if not server_view_path:
            return

        basename = os.path.basename(server_view_path)
        if not basename:
            return
        same_file = {path_key(path) for path in expand_path_mapping_candidates(server_view_path, self.path_mappings)}
        tail = folder_and_name(server_view_path)

        try:
            plex = self.connect()
            sections = retry_plex_call(plex.library.sections)
        except (ConnectionError, *NO_ANSWER_ERRORS) as exc:  # ``plex_server`` raises the built-in ConnectionError
            raise ServerNoAnswerError(f"{type(exc).__name__}: {exc}") from exc
        except Exception as exc:
            raise ItemLookupError(f"{type(exc).__name__}: {exc}") from exc

        # Respect the user's enabled-library selection. Without it, a
        # same-basename collision in a user-disabled library (e.g. a 4K mirror of a
        # movie also in the enabled HD library) returns the disabled
        # library's id → downstream ``server_owns_path`` re-check
        # drops the publisher → silent no-publish for the file the
        # user actually wanted.
        selected_library_ids = self._enabled_library_ids()
        scoped_library_ids = None if library_ids is None else {str(s).strip() for s in library_ids}

        def _is_selected(section) -> bool:
            if scoped_library_ids is not None:
                return str(getattr(section, "key", "")).strip() in scoped_library_ids
            if selected_library_ids:
                return str(getattr(section, "key", "")).strip() in selected_library_ids
            return True

        found_exactly = False
        same_tail: list[tuple[str, str]] = []
        unread: ItemLookupError | None = None
        # Photo libraries last, as in ``ownership._library_matches``: a file also in a movie library is that movie
        # first.
        for section in sorted(sections, key=lambda s: getattr(s, "METADATA_TYPE", "") == PHOTO_LIBRARY_KIND):
            if not _is_selected(section):
                continue
            section_key = getattr(section, "key", None)
            if section_key is None:
                continue
            type_id = PLEX_VIDEO_TYPE_IDS.get(str(getattr(section, "METADATA_TYPE", "")))
            if type_id is None:
                continue
            ekey = f"/library/sections/{section_key}/all?type={type_id}&file={quote(basename)}"
            try:
                items = retry_plex_call(plex.fetchItems, ekey)
            except NO_ANSWER_ERRORS as exc:
                unread = ServerNoAnswerError(f"{type(exc).__name__}: {exc}")
                break
            except Exception as exc:
                logger.debug(
                    "Plex reverse-lookup: file= query failed for {!r} in section {}: {}",
                    basename,
                    section_key,
                    exc,
                )
                unread = ItemLookupError(f"{type(exc).__name__}: {exc}")
                continue
            for item in items:
                rating_key = getattr(item, "ratingKey", None)
                if rating_key is None:
                    continue
                files = [
                    str(getattr(part, "file", None) or "").replace("\\", "/")
                    for media in getattr(item, "media", None) or []
                    for part in getattr(media, "parts", None) or []
                ]
                exact = next((file for file in files if path_key(file) in same_file), None)
                if exact:
                    found_exactly = True
                    yield str(rating_key), exact
                    continue
                same_tail += [(str(rating_key), file) for file in files if ends_in(file, tail)]
        if found_exactly:
            return
        # A section that couldn't be read may hold the exact file, or a second one with the same tail.
        if unread is not None:
            raise unread
        if len({path_key(file) for _key, file in same_tail}) == 1:
            yield from dict(same_tail).items()

    def _trigger_path_refresh(self, server_view_path: str) -> bool:
        """Trigger a partial Plex library scan for one server-view path.

        Plex's targeted-scan endpoint accepts a folder path within a
        library section. The base class :meth:`MediaServer.trigger_refresh`
        has already looped every mapped form of the path through this hook.
        """
        from ..plex_client import trigger_plex_partial_scan

        scanned = trigger_plex_partial_scan(
            plex_url=self._url,
            plex_token=self._token,
            unresolved_paths=[server_view_path],
            verify_ssl=self._server_config.verify_ssl,
            server_display_name=self.name,
        )
        return bool(scanned)

    def parse_webhook(self, payload: dict[str, Any], headers: dict[str, str]) -> WebhookEvent | None:
        """Normalise a Plex webhook payload to a :class:`WebhookEvent`.

        Plex sends multipart form-data with a JSON ``payload`` field; the
        webhook route passes that field parsed.

        Returns ``None`` when the event is not relevant to BIF generation
        (e.g. ``media.play``, ``media.pause``).
        """
        if not isinstance(payload, dict):
            return None

        event_type = str(payload.get("event") or "")
        # Only library.new is interesting for BIF generation; the others all
        # describe playback state which is irrelevant here.
        if event_type != "library.new":
            return None

        metadata = payload.get("Metadata") or {}
        rating_key = metadata.get("ratingKey")
        item_id = str(rating_key) if rating_key not in (None, "") else None

        return WebhookEvent(event_type=event_type, item_id=item_id, raw=payload)
