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

from ..allowed_paths import MEDIA_ROOT, first_file_within, user_path_within
from ..config.paths import normalize_prefix, path_matches_prefix
from ..filesystem import NAS_FOLDERS, PROC_MOUNTINFO, mount_points, mount_type_and_read_only, read_within
from ..path_mapping import apply_path_mappings, library_local_folders, path_after_prefix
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

    A folder that none of the library's first files is in is looked for itself, and gets a row only when it can't be
    used.

    Args:
        server: The live client the files are listed with.
        config: The server's settings: its libraries, and where its previews go.
        mappings: The path mappings to check with, which needn't be saved yet.

    Returns:
        ``files``, a row for each library folder (``library_id``, ``library``, ``server_path``, ``local_path``,
        ``status``, ``reason``, ``title``, ``size``), ``saves_beside_the_video``, whether that is where this server's
        previews go, and ``suggested_mappings``, the mappings that would make its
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
        partial(_check_files_of, library, items, config, mappings)
        if items
        else partial(_check_folder_itself, library, folder, config, mappings)
        for library, folder, items in listed
    ]
    rows = [
        _timed_out(library, items[0].remote_path if items else folder, mappings) if row is None else row
        for row, (library, folder, items) in zip(read_within(_DISK_BUDGET_S, checks), listed, strict=True)
    ]
    missing = [
        (items[0].remote_path, folder)
        for row, (_, folder, items) in zip(rows, listed, strict=True)
        if items and row["status"] == "not_found"
    ]
    order = [library.id for library in config.libraries]
    files = sorted([row for row in rows if row] + unlisted, key=lambda row: order.index(row["library_id"]))
    return {
        "files": files,
        "suggested_mappings": _suggest(missing),
        "saves_beside_the_video": config.saves_beside_the_video,
    }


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
    """The first few files in each of the library's folders, none for a folder whose files come later in the listing.

    A file outside all of them counts under "", and then nothing is said of the folders without one: the server names
    its files another way. Empty when the library is.
    """
    by_folder: dict[str, list[MediaItem]] = {}
    expected = max(1, len(library.remote_paths))
    for item in islice(server.list_items(library.id), _ITEMS_READ):
        folder = next((f for f in library.remote_paths if path_matches_prefix(item.remote_path, f)), "")
        items = by_folder.setdefault(folder, [])
        if len(items) < _FILES_PER_FOLDER:
            items.append(item)
        if len(by_folder) >= expected and all(len(items) == _FILES_PER_FOLDER for items in by_folder.values()):
            break
    if by_folder and "" not in by_folder:
        for folder in library.remote_paths:
            by_folder.setdefault(folder, [])
    return by_folder


def _row(
    library: Library,
    status: str,
    server_path: str = "",
    local: str = "",
    *,
    title: str = "",
    reason: str = "",
    size: int = 0,
) -> dict[str, Any]:
    return {
        "library_id": library.id,
        "library": library.name,
        "server_path": server_path,
        "local_path": local,
        "status": status,
        "reason": reason,
        "title": title,
        "size": size,
    }


def _check_files_of(
    library: Library, items: list[MediaItem], config: ServerConfig, mappings: list[dict[str, Any]]
) -> dict[str, Any]:
    """The row for one library folder: the smallest of ``items`` that is here, or why none of them is any use."""
    found = []
    for item in items:
        # One server folder can be spread over several disks here, so each place it may be in is tried.
        if path := first_file_within(apply_path_mappings(item.remote_path, mappings), MEDIA_ROOT):
            found.append((os.path.getsize(path), path, item))
    if not found:
        server_path = items[0].remote_path
        return _row(library, "not_found", server_path, apply_path_mappings(server_path, mappings)[0])
    size, path, item = min(found, key=lambda entry: entry[0])
    row = partial(_row, library, server_path=item.remote_path, local=path, title=item.title, size=size)
    if not os.access(path, os.R_OK):
        return row(
            status="unreadable", reason="This app can't read that file. Check PUID and PGID on this app's container."
        )
    if config.saves_beside_the_video and not os.access(os.path.dirname(path), os.W_OK):
        return row(status="read_only", reason=_why_not_writable(os.path.dirname(path)))
    return row(status="ok")


def _check_folder_itself(
    library: Library, folder: str, config: ServerConfig, mappings: list[dict[str, Any]]
) -> dict[str, Any]:
    """The row for a library folder with none of the listed files in it; empty when nothing is wrong with it."""
    locals_ = library_local_folders(folder, mappings)
    here = [path for local in locals_ if (path := user_path_within(local, MEDIA_ROOT)) and os.path.isdir(path)]
    if not here:
        return _row(library, "not_found", folder, locals_[0])
    for path in here if config.saves_beside_the_video else []:
        # Previews go into the folders inside this one, which can be writable when it isn't. Not on a read-only mount.
        if _is_mounted_read_only(path):
            return _row(library, "read_only", folder, path, reason=_why_not_writable(path))
    return {}


def _timed_out(library: Library, server_path: str, mappings: list[dict[str, Any]]) -> dict[str, Any]:
    local = apply_path_mappings(server_path, mappings)[0]
    reason = f"{local} didn't answer within {_DISK_BUDGET_S:g} seconds. Check the disk or network share it is on."
    return _row(library, "unreadable", server_path, local, reason=reason)


def _is_mounted_read_only(folder: str) -> bool:
    mount = mount_type_and_read_only(os.path.realpath(folder))
    return mount is not None and mount[1]


def _why_not_writable(folder: str) -> str:
    if _is_mounted_read_only(folder):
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
            found = first_file_within([local], MEDIA_ROOT)
            # The same folder mounted twice is one place.
            if found and not any(os.path.samefile(found, other) for other, _ in fits):
                fits.append((found, mapping))
        if fits:
            return [mapping for _, mapping in fits]
    return []
