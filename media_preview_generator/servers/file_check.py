"""Can this app open a server's files, and save previews beside them? Asked in setup, before any job runs.

It takes one real file from each library folder and looks for it here. When the server and this app see the same files
under different folders, it also works out the path mapping that joins them. Nothing is written: whether a folder can be
written to is asked of the system, never tried.
"""

from __future__ import annotations

import os
from collections.abc import Callable
from functools import partial
from itertools import islice
from typing import Any

from ..allowed_paths import MEDIA_ROOT, user_path_within
from ..config.paths import normalize_prefix, path_matches_prefix
from ..filesystem import NAS_FOLDERS, PROC_MOUNTINFO, mount_points, mount_type_and_read_only, read_within
from ..path_mapping import apply_path_mappings, path_after_prefix
from ..utils import get_config_dir
from .base import Library, MediaItem, MediaServer, ServerConfig

# A file or two may have been deleted since the server's last scan, so one missing file says nothing yet.
_FILES_PER_FOLDER = 3
# How far into a library's listing to look for a file of each of its folders: one page of every server's.
_ITEMS_READ = 200
# How deep below a mounted folder a library folder is looked for: a share, and a folder in it.
_SEARCH_DEPTH = 2
# A folder with more subfolders than this holds titles, not libraries.
_MAX_SUBFOLDERS = 100
# The longest to wait for this app's disks, once for the files and once for the search: somebody is watching.
_DISK_BUDGET_S = 10.0


def check_files(server: MediaServer, config: ServerConfig, mappings: list[dict[str, Any]]) -> dict[str, Any]:
    """Check one file from each folder of the server's enabled libraries.

    Args:
        server: The live client the files are listed with.
        config: The server's settings: its libraries, and where its previews go.
        mappings: The path mappings to check with, which needn't be saved yet.

    Returns:
        ``files``, a row for each library folder (``library_id``, ``library``, ``server_path``, ``local_path``,
        ``status``, ``reason``, ``title``, ``size``), and ``suggested_mappings``, the mappings that would make its
        missing files found; two with one ``remote_prefix`` are copies to choose between. ``status`` is ``ok``,
        ``read_only`` (previews go beside the video and can't be saved there), ``unreadable`` (or its disk didn't
        answer in time), ``not_found``, ``empty`` (the library has no videos) or ``unlisted`` (the server didn't list
        it; ``reason`` says why).
    """
    listed: list[tuple[Library, str, list[MediaItem]]] = []
    unlisted: list[dict[str, Any]] = []
    for library in config.libraries:
        if not library.enabled:
            continue
        try:
            by_folder = _files_by_folder(server, library)
        except Exception as exc:  # one library the server can't list must not hide the others
            unlisted.append(_row(library, "unlisted", reason=str(exc)))
            continue
        if not by_folder:
            unlisted.append(_row(library, "empty"))
        listed.extend((library, folder, items) for folder, items in by_folder.items())

    checks: list[Callable[[], dict[str, Any]]] = [
        partial(_check_folder, library, items, config, mappings) for library, _, items in listed
    ]
    rows = [
        row or _timed_out(library, items[0], mappings)
        for row, (library, _, items) in zip(read_within(_DISK_BUDGET_S, checks), listed, strict=True)
    ]
    missing = [
        (items[0].remote_path, folder)
        for row, (_, folder, items) in zip(rows, listed, strict=True)
        if row["status"] == "not_found"
    ]
    order = [library.id for library in config.libraries]
    files = sorted(rows + unlisted, key=lambda row: order.index(row["library_id"]))
    return {"files": files, "suggested_mappings": _suggest(missing)}


def _suggest(missing: list[tuple[str, str]]) -> list[dict[str, str]]:
    """The mappings that would make ``missing`` files found, each given with the library folder it is in."""
    if not missing:
        return []
    folders = _folders_to_search()
    found = read_within(_DISK_BUDGET_S, [partial(_mappings_for, path, folder, folders) for path, folder in missing])
    suggested: list[dict[str, str]] = []
    for mapping in (mapping for mappings in found for mapping in mappings or []):
        if mapping not in suggested:
            suggested.append(mapping)
    return suggested


def _files_by_folder(server: MediaServer, library: Library) -> dict[str, list[MediaItem]]:
    """The first few files in each of the library's folders; a file outside all of them counts under ""."""
    by_folder: dict[str, list[MediaItem]] = {}
    expected = max(1, len(library.remote_paths))
    for item in islice(server.list_items(library.id), _ITEMS_READ):
        folder = next((f for f in library.remote_paths if path_matches_prefix(item.remote_path, f)), "")
        items = by_folder.setdefault(folder, [])
        if len(items) < _FILES_PER_FOLDER:
            items.append(item)
        if len(by_folder) >= expected and all(len(items) == _FILES_PER_FOLDER for items in by_folder.values()):
            break
    return by_folder


def _row(
    library: Library, status: str, item: MediaItem | None = None, local: str = "", *, reason: str = "", size: int = 0
) -> dict[str, Any]:
    return {
        "library_id": library.id,
        "library": library.name,
        "server_path": item.remote_path if item else "",
        "local_path": local,
        "status": status,
        "reason": reason,
        "title": item.title if item else "",
        "size": size,
    }


def _find_here(item: MediaItem, mappings: list[dict[str, Any]]) -> str | None:
    """Where this app has the file: one server folder can be spread over several disks here, so each is tried."""
    for local in apply_path_mappings(item.remote_path, mappings):
        path = user_path_within(local, MEDIA_ROOT)
        if path and os.path.isfile(path):
            return path
    return None


def _check_folder(
    library: Library, items: list[MediaItem], config: ServerConfig, mappings: list[dict[str, Any]]
) -> dict[str, Any]:
    """The row for one library folder: its smallest file that is here, or why none of them is any use."""
    found = [(os.path.getsize(path), path, item) for item in items if (path := _find_here(item, mappings))]
    if not found:
        return _row(library, "not_found", items[0], apply_path_mappings(items[0].remote_path, mappings)[0])
    size, path, item = min(found, key=lambda entry: entry[0])
    if not os.access(path, os.R_OK):
        reason = "This app can't read that file. Check PUID and PGID on this app's container."
        return _row(library, "unreadable", item, path, reason=reason, size=size)
    if config.saves_beside_the_video and not os.access(os.path.dirname(path), os.W_OK):
        return _row(library, "read_only", item, path, reason=_why_not_writable(os.path.dirname(path)), size=size)
    return _row(library, "ok", item, path, size=size)


def _timed_out(library: Library, item: MediaItem, mappings: list[dict[str, Any]]) -> dict[str, Any]:
    local = apply_path_mappings(item.remote_path, mappings)[0]
    reason = f"{local} didn't answer within {_DISK_BUDGET_S:g} seconds. Check the disk or network share it is on."
    return _row(library, "unreadable", item, local, reason=reason)


def _why_not_writable(folder: str) -> str:
    mount = mount_type_and_read_only(os.path.realpath(folder))
    if mount and mount[1]:
        return f"{folder} is mounted read-only. Remove :ro from the media volume and recreate the container."
    return f"This app can't write to {folder}. Check PUID and PGID on this app's container."


def _folders_to_search() -> list[str]:
    """The folders mounted into this container and those just below them, the top ones first."""
    config_dir = os.path.realpath(get_config_dir())
    mounts = [folder for folder in mount_points(mountinfo_path=PROC_MOUNTINFO) if folder != config_dir]
    searched = read_within(_DISK_BUDGET_S, [partial(_folders_by_depth, mount) for mount in mounts])
    # A mount inside another one is met twice.
    return list(
        dict.fromkeys(
            folder for depth in range(_SEARCH_DEPTH + 1) for levels in searched if levels for folder in levels[depth]
        )
    )


def _folders_by_depth(mount: str) -> list[list[str]]:
    """``mount``, then the folders in it, then those in them. A mounted file has none."""
    levels = [[mount] if os.path.isdir(mount) else []]
    for _ in range(_SEARCH_DEPTH):
        levels.append([subfolder for folder in levels[-1] for subfolder in _subfolders(folder)])
    return levels


def _subfolders(folder: str) -> list[str]:
    try:
        with os.scandir(folder) as entries:
            names = [
                entry.path
                for entry in entries
                if not entry.name.startswith(".") and entry.name.casefold() not in NAS_FOLDERS and entry.is_dir()
            ]
    except OSError:
        return []
    return sorted(names) if len(names) <= _MAX_SUBFOLDERS else []


def _mappings_for(server_path: str, library_folder: str, folders: list[str]) -> list[dict[str, str]]:
    """The path mappings that turn ``server_path`` into the same file in one of ``folders``.

    Everything below the library folder has to be the same on both sides; of the folders that fit, the ones that share
    the most of the path win, so libraries beside each other get one mapping. More than one is left when this app
    holds copies of the file, such as a backup of the library: only the user knows which one the server plays.

    Args:
        server_path: The file as the server names it.
        library_folder: The library folder that holds it, as the server names it.
        folders: Where to look (:func:`_folders_to_search`).
    """
    path = server_path.strip().replace("\\", "/")
    parts = path.split("/")
    if ".." in parts:
        return []
    below = path_after_prefix(path, normalize_prefix(library_folder)) if library_folder else ""
    # Without its library folder, a file's own folder and name have to match.
    shared = below.count("/") or 2
    for start in range(1, len(parts) - shared + 1):
        remote = "/".join(parts[:start])
        if not remote.strip("/"):
            continue
        fits: list[tuple[str, dict[str, str]]] = []
        for folder in folders:
            local = os.path.join(folder, *parts[start:])
            mapping = {"remote_prefix": remote, "local_prefix": folder}
            if apply_path_mappings(server_path, [mapping]) != [local]:
                continue
            found = user_path_within(local, MEDIA_ROOT)
            # The same folder mounted twice is one place.
            if found and os.path.isfile(found) and not any(os.path.samefile(found, other) for other, _ in fits):
                fits.append((found, mapping))
        if fits:
            return [mapping for _, mapping in fits]
    return []
