"""Can this app open a server's files, and save previews beside them? Asked in setup, before any job runs.

It takes one real file from each library folder and looks for it here. When the server and this app see the same files
under different folders, it also works out the path mapping that joins them. Nothing is written: whether a folder can be
written to is asked of the system, never tried.
"""

from __future__ import annotations

import os
from itertools import islice
from typing import Any

from ..allowed_paths import MEDIA_ROOT, user_path_within
from ..config.paths import normalize_prefix, path_matches_prefix
from ..filesystem import PROC_MOUNTINFO, mount_points, mount_type_and_read_only
from ..path_mapping import path_after_prefix, path_to_canonical_local
from ..utils import get_config_dir
from .base import Library, MediaItem, MediaServer, ServerConfig, ServerType

# A file or two may have been deleted since the server's last scan, so one missing file says nothing yet.
_FILES_PER_FOLDER = 3
# How far into a library's listing to look for a file of each of its folders: one page of every server's.
_ITEMS_READ = 200
# How deep below a mounted folder a library folder is looked for: a share, and a folder in it.
_SEARCH_DEPTH = 2
# A folder with more subfolders than this holds titles, not libraries.
_MAX_SUBFOLDERS = 100


def check_files(server: MediaServer, config: ServerConfig, mappings: list[dict[str, Any]]) -> dict[str, Any]:
    """Check one file from each folder of the server's enabled libraries.

    Args:
        server: The live client the files are listed with.
        config: The server's settings: its libraries, and where its previews go.
        mappings: The path mappings to check with, which needn't be saved yet.

    Returns:
        ``files``, a row for each library folder (``library_id``, ``library``, ``server_path``, ``local_path``,
        ``status``, ``reason``, ``title``, ``kind``, ``size``), and ``suggested_mappings``, the mappings that would
        make its missing files found. ``status`` is ``ok``, ``read_only`` (previews go beside the video and can't be
        saved there), ``unreadable``, ``not_found``, ``empty`` (the library has no videos) or ``unlisted`` (the server
        didn't list it; ``reason`` says why).
    """
    files: list[dict[str, Any]] = []
    suggested: list[dict[str, str]] = []
    folders: list[str] | None = None
    for library in config.libraries:
        if not library.enabled:
            continue
        try:
            by_folder = _files_by_folder(server, library)
        except Exception as exc:  # one library the server can't list must not hide the others
            files.append(_row(library, "unlisted", reason=str(exc)))
            continue
        if not by_folder:
            files.append(_row(library, "empty"))
        for folder, items in by_folder.items():
            row = _check_folder(library, items, config, mappings)
            files.append(row)
            if row["status"] != "not_found":
                continue
            if folders is None:
                folders = _folders_to_search()
            mapping = _mapping_for(items[0].remote_path, folder, folders)
            if mapping and mapping not in suggested:
                suggested.append(mapping)
    return {"files": files, "suggested_mappings": suggested}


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
        "kind": (item.media_type if item else "") or "",
        "size": size,
    }


def _check_folder(
    library: Library, items: list[MediaItem], config: ServerConfig, mappings: list[dict[str, Any]]
) -> dict[str, Any]:
    """The row for one library folder: its smallest file that is here, or why none of them is any use."""
    found = []
    for item in items:
        local = path_to_canonical_local(item.remote_path, mappings)
        path = user_path_within(local, MEDIA_ROOT)
        if path and os.path.isfile(path):
            found.append((os.path.getsize(path), path, item))
    if not found:
        return _row(library, "not_found", items[0], path_to_canonical_local(items[0].remote_path, mappings))
    size, path, item = min(found, key=lambda entry: entry[0])
    if not os.access(path, os.R_OK):
        reason = "This app can't read that file. Check PUID and PGID on this app's container."
        return _row(library, "unreadable", item, path, reason=reason, size=size)
    if _saves_beside_the_video(config) and not os.access(os.path.dirname(path), os.W_OK):
        return _row(library, "read_only", item, path, reason=_why_not_writable(os.path.dirname(path)), size=size)
    return _row(library, "ok", item, path, size=size)


def _saves_beside_the_video(config: ServerConfig) -> bool:
    if config.type is ServerType.JELLYFIN:
        return bool((config.output or {}).get("save_with_media", True))
    return config.type is ServerType.EMBY


def _why_not_writable(folder: str) -> str:
    mount = mount_type_and_read_only(os.path.realpath(folder))
    if mount and mount[1]:
        return f"{folder} is mounted read-only. Remove :ro from the media volume and recreate the container."
    return f"This app can't write to {folder}. Check PUID and PGID on this app's container."


def _folders_to_search() -> list[str]:
    """The folders mounted into this container and those just below them, the top ones first."""
    config_dir = os.path.realpath(get_config_dir())
    level = [folder for folder in mount_points(mountinfo_path=PROC_MOUNTINFO) if os.path.realpath(folder) != config_dir]
    found = dict.fromkeys(level)
    for _ in range(_SEARCH_DEPTH):
        level = [subfolder for folder in level for subfolder in _subfolders(folder)]
        found.update(dict.fromkeys(level))
    return list(found)


def _subfolders(folder: str) -> list[str]:
    try:
        with os.scandir(folder) as entries:
            names = [entry.path for entry in entries if entry.is_dir() and not entry.name.startswith(".")]
    except OSError:
        return []
    return sorted(names) if len(names) <= _MAX_SUBFOLDERS else []


def _mapping_for(server_path: str, library_folder: str, folders: list[str]) -> dict[str, str] | None:
    """The path mapping that turns ``server_path`` into the same file in one of ``folders``, or None.

    Everything below the library folder has to be the same on both sides; of the folders that fit, the one that shares
    the most of the path wins, so libraries beside each other get one mapping.

    Args:
        server_path: The file as the server names it.
        library_folder: The library folder that holds it, as the server names it.
        folders: Where to look (:func:`_folders_to_search`).
    """
    path = server_path.strip().replace("\\", "/")
    parts = path.split("/")
    if ".." in parts:
        return None
    below = path_after_prefix(path, normalize_prefix(library_folder)) if library_folder else ""
    # Without its library folder, a file's own folder and name have to match.
    shared = below.count("/") or 2
    for start in range(1, len(parts) - shared + 1):
        remote = "/".join(parts[:start])
        if not remote.strip("/"):
            continue
        for folder in folders:
            local = os.path.join(folder, *parts[start:])
            mapping = {"remote_prefix": remote, "local_prefix": folder}
            if os.path.isfile(local) and path_to_canonical_local(server_path, [mapping]) == local:
                return mapping
    return None
