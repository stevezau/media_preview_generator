"""Emby and Jellyfin counters: previews and intro/credits per library.

Both servers list items over HTTP. Jellyfin says in the item itself whether it has previews (``Trickplay``) and
answers a separate segment request per item for markers. Emby carries markers in the item's chapters and keeps its
previews as ``.bif`` files next to the video, so those are looked for on disk, one folder listing at a time.
"""

from __future__ import annotations

import os
from collections import defaultdict
from collections.abc import Callable, Mapping
from concurrent.futures import ThreadPoolExecutor
from dataclasses import dataclass
from typing import Any, cast

from loguru import logger

from ..output.base import BifBundle
from ..output.factory import adapter_for_server
from ..path_mapping import local_folders, path_to_canonical_local
from ..servers._embyish import NO_BOXSET_COLLAPSE, EmbyApiClient, format_emby_title
from ..servers.base import MediaServer, ServerConfig, ServerType
from .disk import UNANSWERED_LIMIT, DiskLook, unseen_previews
from .markers_db import nfc_path
from .models import Cell, CellState, CheckCancelled, Feature, LibraryResult, ServerResult, TodoFile
from .scope import LibraryScope, excluded, library_scopes, outside_folders, set_not_covered

ACCESS_API = "Reads the server's library over its web API"

_SEGMENT_THREADS = 4
_CANCEL_EVERY = 50
_EMBY_FIELDS = "Path,Chapters"
_JELLYFIN_FIELDS = "Path,Trickplay,MediaSources"
_SEGMENT_FEATURES = {"Intro": Feature.INTRO, "Outro": Feature.CREDITS}
_CHAPTER_FEATURES = {"IntroStart": Feature.INTRO, "CreditsStart": Feature.CREDITS}


@dataclass
class _Item:
    """One video as listed by the server."""

    item_id: str
    path: str
    title: str
    raw: dict[str, Any]
    markers: set[Feature] | None = None  # None: the server did not answer
    previews_ok: bool = False
    previews_unseen: str = ""  # why its .bif couldn't be looked for; empty when previews_ok is an answer


def count_embyish(
    cfg: ServerConfig,
    server: MediaServer,
    *,
    nothing_found: dict[str, set[Feature]],
    cancel_check: Callable[[], bool],
    progress: Callable[[str, int, int], None],
    unreadable: Mapping[Feature, frozenset[str]] | None = None,
    markers_error: str = "",
    older: Mapping[Feature, frozenset[str]] | None = None,
    kept_items: Mapping[Feature, frozenset[str]] | None = None,
) -> ServerResult:
    """Count previews and intro/credits for every library of an Emby or Jellyfin server.

    Args:
        cfg: The server's saved configuration.
        server: The live server client.
        nothing_found: Canonical path -> features whose marker search ended with nothing (from markers.db).
        cancel_check: Returns True when the user cancelled the check.
        progress: Called as ``progress(step, done, total)``.
        unreadable: Per feature, the paths a job found it can never do (``failures.unreadable_paths``); counted as
            "can't" rather than to do.
        markers_error: Why ``nothing_found`` couldn't be read; intro and credits are then errors, not counts.
        older: Per intro/credits feature, the paths whose answer an earlier version made (``markers_db.older_answers``).
        kept_items: Per intro/credits feature, the item ids that show this server's own marker
            (``markers_db.kept_items``); their files never count as older.

    Returns:
        The server's per-library cells and the files still to do.

    Raises:
        CheckCancelled: ``cancel_check`` returned True.
    """
    libraries: list[LibraryResult] = []
    todo: list[TodoFile] = []
    for scope in library_scopes(cfg, markers_error=markers_error):
        if cancel_check():
            raise CheckCancelled()
        if not scope.to_count:
            libraries.append(
                LibraryResult(scope.library_id, scope.name, scope.kind, 0, scope.cells(Cell(CellState.COUNTED)))
            )
            continue
        try:
            result, library_todo = _count_library(
                cfg,
                server,
                scope,
                nothing_found=nothing_found,
                cancel_check=cancel_check,
                progress=progress,
                unreadable=unreadable or {},
                older=older or {},
                kept_items=kept_items or {},
            )
        except CheckCancelled:
            raise
        except Exception as exc:  # one library failing must not hide the others
            logger.warning("Library Health: could not count {} on {}: {}", scope.name, cfg.name, exc)
            libraries.append(scope.uncounted(CellState.ERROR, str(exc)))
            continue
        libraries.append(result)
        todo.extend(library_todo)
    return ServerResult(
        server_id=cfg.id, name=cfg.name, type=cfg.type.value, libraries=libraries, todo=todo, access=ACCESS_API
    )


def _version_paths(raw: dict[str, Any], is_jellyfin: bool) -> list[tuple[str, str]]:
    """``(item id, path)`` per file of a listed row.

    Jellyfin merges versions into one row, and the scan fans out per ``MediaSources`` entry (#271), so the
    health check does too. Emby lists each version as its own row.
    """
    top = (str(raw.get("Id") or ""), str(raw.get("Path") or ""))
    if not is_jellyfin:
        return [top] if top[1] else []
    versions: dict[str, str] = {}
    for source in raw.get("MediaSources") or []:
        path = source.get("Path")
        if path and path not in versions:
            versions[path] = str(source.get("Id") or top[0])
    if not versions:
        return [top] if top[1] else []
    return [(item_id, path) for path, item_id in versions.items()]


def _has_trickplay(item: _Item) -> bool:
    """Whether Jellyfin has previews for this version: ``Trickplay`` is keyed by media source id."""
    keys = {str(key).replace("-", "").lower() for key in (item.raw.get("Trickplay") or {})}
    return item.item_id.replace("-", "").lower() in keys


def _list_items(
    cfg: ServerConfig, server: MediaServer, library_id: str, cancel_check: Callable[[], bool]
) -> list[_Item]:
    """Every movie/episode of a library, paged the same way as the app's own listing.

    Raises:
        CheckCancelled: ``cancel_check`` returned True.
        Exception: A page that couldn't be read.
    """
    is_excluded = excluded(cfg)
    fields = _EMBY_FIELDS if cfg.type == ServerType.EMBY else _JELLYFIN_FIELDS
    params = {
        "ParentId": library_id,
        "IncludeItemTypes": "Movie,Episode",
        "Recursive": "true",
        "Fields": fields,
        **NO_BOXSET_COLLAPSE,
    }
    items: list[_Item] = []
    for raw in cast(EmbyApiClient, server).iter_items(params, cancel_check=cancel_check):
        title = format_emby_title(raw, episode_name=True)
        for item_id, source_path in _version_paths(raw, cfg.type == ServerType.JELLYFIN):
            path = path_to_canonical_local(source_path, cfg.path_mappings)
            if not is_excluded(path):
                items.append(_Item(item_id, path, title, raw))
    # A cancelled listing ends early without saying so.
    if cancel_check():
        raise CheckCancelled()
    return items


def _read_segments(
    server: MediaServer,
    items: list[_Item],
    *,
    cancel_check: Callable[[], bool],
    progress: Callable[[str, int, int], None],
) -> int:
    """Fill ``markers`` on each item from Jellyfin's segments; returns how many reads got no answer."""
    failures = 0
    total = len(items)
    reader = cast(Any, server).get_media_segments
    with ThreadPoolExecutor(_SEGMENT_THREADS) as pool:
        for start in range(0, total, _CANCEL_EVERY):
            if cancel_check():
                raise CheckCancelled()
            progress("Checking intro & credits", start, total)
            chunk = items[start : start + _CANCEL_EVERY]
            for item, segments in zip(chunk, pool.map(lambda i: reader(i.item_id), chunk), strict=True):
                if segments is None:
                    failures += 1
                    continue
                item.markers = {_SEGMENT_FEATURES[s["Type"]] for s in segments if s.get("Type") in _SEGMENT_FEATURES}
    progress("Checking intro & credits", total, total)
    return failures


def _read_chapters(items: list[_Item]) -> None:
    for item in items:
        chapters = item.raw.get("Chapters") or []
        item.markers = {
            _CHAPTER_FEATURES[c["MarkerType"]] for c in chapters if c.get("MarkerType") in _CHAPTER_FEATURES
        }


def _library_folders(cfg: ServerConfig, library_id: str) -> list[str]:
    """The library's media folders as this app sees them."""
    library = next((lib for lib in cfg.libraries if lib.id == library_id), None)
    remote_paths = library.remote_paths if library is not None else ()
    return [folder.rstrip("/") for folder in local_folders(remote_paths, cfg.path_mappings)]


def _root_of(path: str, roots: list[str]) -> str:
    """The deepest of ``roots`` holding ``path``, or ""."""
    key = nfc_path(path)
    holding = [root for root in roots if key.startswith(nfc_path(root) + "/")]
    return max(holding, key=len, default="")


def _check_sidecars(
    cfg: ServerConfig,
    library_id: str,
    items: list[_Item],
    *,
    cancel_check: Callable[[], bool],
    progress: Callable[[str, int, int], None],
) -> None:
    """Set ``previews_ok`` by listing each media folder once; one thread, as network shares slow down with more."""
    adapter = adapter_for_server(cfg)
    if adapter is None:
        return  # no preview is written for this server, so every file is still to do
    by_folder: dict[str, list[tuple[_Item, str]]] = defaultdict(list)
    for item in items:
        sidecar = adapter.compute_output_paths(BifBundle.for_lookup(item.path), None, None)[0]
        by_folder[str(sidecar.parent)].append((item, sidecar.name))
    roots = _library_folders(cfg, library_id)
    look = DiskLook()
    total = len(by_folder)
    for number, (folder, entries) in enumerate(by_folder.items()):
        if cancel_check():
            raise CheckCancelled()
        progress("Checking previews", number, total)
        root = _root_of(entries[0][0].path, roots)
        try:
            with os.scandir(folder) as listing:
                present = {entry.name: entry for entry in listing}
        except OSError as exc:
            unseen = look.why_unseen(root, exc)
            for item, _name in entries:
                item.previews_unseen = unseen
            continue
        for item, name in entries:
            entry = present.get(name)
            if entry is None:
                # A folder that lists files is there. An empty one should hold the video: ask the library's folder.
                if not present:
                    item.previews_unseen = look.why_unseen(root, folder=folder)
                continue
            try:
                item.previews_ok = entry.stat().st_size > 0
            except OSError as exc:
                item.previews_unseen = look.why_unseen(root, exc)
    progress("Checking previews", total, total)


def _count_library(
    cfg: ServerConfig,
    server: MediaServer,
    scope: LibraryScope,
    *,
    nothing_found: dict[str, set[Feature]],
    cancel_check: Callable[[], bool],
    progress: Callable[[str, int, int], None],
    unreadable: Mapping[Feature, frozenset[str]],
    older: Mapping[Feature, frozenset[str]],
    kept_items: Mapping[Feature, frozenset[str]],
) -> tuple[LibraryResult, list[TodoFile]]:
    is_jellyfin = cfg.type == ServerType.JELLYFIN
    counted = scope.to_count
    marker_features = [f for f in (Feature.INTRO, Feature.CREDITS) if f in counted]

    progress("Reading the library", 0, 0)
    items = _list_items(cfg, server, scope.library_id, cancel_check)
    cells = scope.cells(Cell(CellState.COUNTED))
    todo: list[TodoFile] = []

    markers_unreadable = False
    if marker_features:
        if is_jellyfin:
            unanswered = _read_segments(server, items, cancel_check=cancel_check, progress=progress)
            markers_unreadable = unanswered > len(items) * UNANSWERED_LIMIT
            if unanswered:
                logger.warning(
                    "Library Health: Jellyfin didn't answer about intro and credits for {} of {} files in {} on {}; {}",
                    unanswered,
                    len(items),
                    scope.name,
                    cfg.name,
                    "keeping the last numbers" if markers_unreadable else "counting those as to do",
                )
            if markers_unreadable:
                reason = f"Jellyfin didn't answer for {unanswered} {'file' if unanswered == 1 else 'files'}"
                for feature in marker_features:
                    cells[feature] = Cell(CellState.ERROR, reason=reason)
        else:
            _read_chapters(items)
    if Feature.PREVIEWS in counted and not is_jellyfin:
        _check_sidecars(cfg, scope.library_id, items, cancel_check=cancel_check, progress=progress)
        unseen = [item.previews_unseen for item in items if item.previews_unseen]
        failed = unseen_previews(unseen, len(items), library=scope.name, server=cfg.name)
        if failed is not None:
            counted.discard(Feature.PREVIEWS)
            cells[Feature.PREVIEWS] = failed

    outside = outside_folders(cfg, [item.path for item in items])
    not_covered: defaultdict[Feature, list[str]] = defaultdict(list)

    def add_todo(feature: Feature, item: _Item) -> None:
        todo.append(TodoFile(feature, item.path, item.title, item.item_id, False, scope.library_id))

    for item in items:
        key = nfc_path(item.path)
        if Feature.PREVIEWS in counted:
            cell = cells[Feature.PREVIEWS]
            cell.total += 1
            ok = _has_trickplay(item) if is_jellyfin else item.previews_ok
            if ok:
                cell.done += 1
            elif key in unreadable.get(Feature.PREVIEWS, ()):
                cell.cant_do += 1
            else:
                add_todo(Feature.PREVIEWS, item)
        if markers_unreadable:
            continue
        for feature in marker_features:
            cell = cells[feature]
            cell.total += 1
            if item.markers is not None and feature in item.markers:
                cell.done += 1
            elif feature in nothing_found.get(key, ()):
                cell.nothing_found += 1
            else:
                if key in unreadable.get(feature, ()):
                    cell.cant_do += 1
                elif item.path in outside[feature]:
                    not_covered[feature].append(item.path)
                else:
                    add_todo(feature, item)
                continue
            # A redo skips a file no saved folder holds, so counting it would never clear.
            if item.path not in outside[feature]:
                cell.older += key in older.get(feature, ()) and item.item_id not in kept_items.get(feature, ())
    set_not_covered(cfg, cells, not_covered)
    return LibraryResult(scope.library_id, scope.name, scope.kind, len(items), cells), todo
