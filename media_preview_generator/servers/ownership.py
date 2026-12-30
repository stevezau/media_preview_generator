"""Library-ownership resolution for the multi-server dispatcher.

A canonical local file path arriving at the dispatcher must be matched against
every configured server to decide:

1. Which servers will publish the BIF/trickplay output for this file.
2. Which servers should be skipped permanently (no enabled library covers the
   path) — so the dispatcher does not retry those.

The functions in this module are pure (no I/O, no global state) so they can be
unit-tested without spinning up a server registry. The dispatcher composes
them with the live :class:`MediaServer` registry to produce a publisher list
per inbound event.

Server-side library folder paths are translated to local paths via the
server's ``path_mappings`` before comparison; this is what lets the same
on-disk file be owned by Plex (mounted at ``/media``), Emby (mounted at
``/em-media``) and Jellyfin (``/jf-media``) simultaneously.
"""

from __future__ import annotations

import os
import unicodedata
from collections.abc import Collection, Iterable, Iterator, Mapping
from dataclasses import dataclass
from typing import Any

from ..path_mapping import folder_form, local_folders, translated_paths
from .base import PHOTO_LIBRARY_KIND, Library, ServerConfig


@dataclass(frozen=True)
class OwnershipMatch:
    """Result of a positive ownership check.

    Attributes:
        server_id: ``ServerConfig.id`` of the matching server.
        library_id: ``Library.id`` whose folder covers the path.
        library_name: Human-readable library name (for logs).
        local_prefix: The local-path prefix that matched, useful for logging
            "matched under /data/movies".
    """

    server_id: str
    library_id: str
    library_name: str
    local_prefix: str


def webhook_path_candidates(path: str, configs: list[ServerConfig]) -> list[str]:
    """Every local form a webhook path can take on this app's disk: the path itself, then each server's translations.

    Two namespaces arrive from webhooks and each needs its own translator: Sonarr/Radarr/Tdarr send their own view
    (``/data/...``), mapped by the ``webhook_prefixes`` of any server's mappings; a Plex/Emby/Jellyfin ``library.new``
    webhook resolves the file through the server's API, so it arrives in that server's view (``/mnt/Media/...``),
    mapped like a library's ``remote_paths`` (issue #254). No disk access.

    Args:
        path: The path as the sender reported it.
        configs: Server configs in registry order.

    Returns:
        Distinct candidates, the raw path first, then per server its webhook-prefix and path-mapping translations.
    """
    translated = [local for cfg in configs for local in translated_paths(path, cfg.path_mappings or [])]
    return list(dict.fromkeys([path, *translated]))


def server_owns_path(
    canonical_path: str,
    server: ServerConfig,
) -> OwnershipMatch | None:
    """Decide whether a server should publish the BIF for ``canonical_path``.

    A server "owns" a path when:

    - the server is enabled, **and**
    - some enabled library has at least one ``remote_paths`` entry which,
      after applying the server's ``path_mappings`` (:func:`library_local_folders`),
      is a folder-bounded prefix of ``canonical_path``.

    Returns the first matching :class:`OwnershipMatch` or ``None``. Servers
    can declare overlapping libraries (e.g. "Movies" + "4K Movies"); the
    first match wins because that's enough to know the server should
    publish.
    """
    if not server.enabled:
        return None
    return next(_library_matches(canonical_path, server, _enabled_libraries(server)), None)


def _normalize_file(canonical_path: str) -> str:
    """A file's path in the form :func:`.path_mapping.folder_form` gives a folder, to compare the two."""
    # Convert backslashes to forward slashes — on Linux, posixpath
    # treats ``\`` as a regular character, so ``dirname("F:\\X\\Y.mkv")``
    # returns ``""`` and the whole Windows path leaks into the basename,
    # which then can never match a forward-slash local_prefix. See #236.
    canonical_path = unicodedata.normalize("NFC", canonical_path).replace("\\", "/")
    # No ".." part may survive: "/movies/../other/x.mkv" starts with a library's folder but isn't in it. Not
    # ``normalise_server_path``, which strips: a file name may end in a space.
    if canonical_path:
        canonical_path = os.path.normpath(canonical_path)
    return folder_form(os.path.dirname(canonical_path)) + os.path.basename(canonical_path)


# Per library, in match order: its folders in `folder_form`, each with the match it stands for.
LibraryIndex = list[list[tuple[str, OwnershipMatch]]]


def _folder_matches(server: ServerConfig, library: Library) -> Iterator[tuple[str, OwnershipMatch]]:
    """``(normalised folder, match)`` for each of a library's folders on this machine."""
    for folder in local_folders(library.remote_paths, server.path_mappings):
        yield folder_form(folder), OwnershipMatch(server.id, library.id, library.name, folder)


def _by_library(server: ServerConfig, libraries: list[Library]) -> Iterator[Iterator[tuple[str, OwnershipMatch]]]:
    """:func:`_folder_matches` of each library, photo libraries last: a caller that takes the first match gets the
    movie or TV library, the one Plex runs its own jobs on and every other feature works with."""
    for library in sorted(libraries, key=lambda lib: lib.kind == PHOTO_LIBRARY_KIND):
        yield _folder_matches(server, library)


def _covering(norm_path: str, libraries: Iterable[Iterable[tuple[str, OwnershipMatch]]]) -> Iterator[OwnershipMatch]:
    """Each library's first folder that holds ``norm_path`` (a :func:`_normalize_file` form)."""
    for folders in libraries:
        match = next((match for prefix, match in folders if norm_path.startswith(prefix)), None)
        if match is not None:
            yield match


def _library_matches(canonical_path: str, server: ServerConfig, libraries: list[Library]) -> Iterator[OwnershipMatch]:
    """Yield a match for each of ``libraries`` whose mapped folder covers ``canonical_path``, photo libraries last.

    Lazy: a caller that takes the first match translates no folder beyond it.
    """
    return _covering(_normalize_file(canonical_path), _by_library(server, libraries))


def library_index(servers: Iterable[ServerConfig]) -> LibraryIndex:
    """Every enabled server's library folders, translated once, for matching many files with :func:`indexed_matches`.

    Args:
        servers: Server configs in registry order.
    """
    return [
        list(folders) for server in servers if server.enabled for folders in _by_library(server, list(server.libraries))
    ]


def indexed_matches(path: str, index: LibraryIndex) -> list[OwnershipMatch]:
    """:func:`find_library_matches` over a :func:`library_index`.

    Args:
        path: Local path of the file.
        index: The servers' translated library folders.
    """
    return list(_covering(_normalize_file(path), index))


def find_library_matches(canonical_path: str, servers: list[ServerConfig]) -> list[OwnershipMatch]:
    """Every library of every enabled server whose folder covers ``canonical_path``.

    Unlike :func:`find_owning_servers` this ignores the preview opt-in (``Library.enabled``) and keeps every
    matching library: Intro & Credits picks its own libraries per server (``markers.library_ids``), and a file in
    overlapping libraries ("Movies" + "4K Movies") belongs to each of them.

    Args:
        canonical_path: Local path of the file.
        servers: Server configs in registry order.

    Returns:
        Matches ordered by server, then by library with photo libraries last.
    """
    matches: list[OwnershipMatch] = []
    for server in servers:
        if server.enabled:
            matches.extend(_library_matches(canonical_path, server, list(server.libraries)))
    return matches


def paths_in_libraries(paths: Iterable[str], server: ServerConfig) -> set[str]:
    """Those of many files that :func:`find_library_matches` finds a library for on one server.

    Args:
        paths: Local paths of the files.
        server: The server's config, with the libraries to look in.

    Returns:
        The paths a library's folder covers; none when the server is off.
    """
    if not server.enabled:
        return set()
    folders = tuple(
        folder_form(folder)
        for library in server.libraries
        for folder in local_folders(library.remote_paths, server.path_mappings)
    )
    return {path for path in paths if _normalize_file(path).startswith(folders)}


def only_in_photo_libraries(matches: Iterable[OwnershipMatch], servers: Iterable[ServerConfig]) -> bool:
    """Whether every library holding a file is a Plex Photo library, which makes the file a clip, not a film.

    Args:
        matches: The libraries holding the file (:func:`find_library_matches`).
        servers: The configs of those servers.

    Returns:
        False when a film or TV library holds it too, or none does.
    """
    kinds = {(server.id, library.id): library.kind for server in servers for library in server.libraries}
    return {kinds.get((match.server_id, match.library_id)) for match in matches} == {PHOTO_LIBRARY_KIND}


def find_owning_servers(
    canonical_path: str,
    servers: list[ServerConfig],
) -> list[OwnershipMatch]:
    """Return ownership matches across every server in ``servers``.

    Order in the returned list follows the order in ``servers``; the
    dispatcher relies on that to keep telemetry stable across runs.
    """
    matches: list[OwnershipMatch] = []
    for server in servers:
        match = server_owns_path(canonical_path, server)
        if match is not None:
            matches.append(match)
    return matches


def _enabled_libraries(server: ServerConfig) -> list[Library]:
    """Return libraries for which the user has opted in, preserving order."""
    return [lib for lib in server.libraries if lib.enabled]


def left_alone(
    folders: Mapping[str, Iterable[str]], off: Collection[str], mappings: list[dict[str, Any]] | None
) -> set[str]:
    """The libraries whose preview settings on the server aren't this app's business: it makes no previews there.

    One that shares a folder with a library whose previews are on isn't left alone: the server may go by its settings
    for the same videos. Folders are compared where this app sees them: a server can hold one disk under two paths.

    Args:
        folders: Every library's folders on the server, by library id.
        off: The libraries whose previews are off in this app.
        mappings: The server's ``path_mappings``.
    """
    seen = {lib_id: [folder_form(f) for f in local_folders(paths, mappings)] for lib_id, paths in folders.items()}
    in_use = [folder for lib_id, own in seen.items() if lib_id not in off for folder in own]
    return {
        lib_id
        for lib_id in off
        if not any(own.startswith(on) or on.startswith(own) for own in seen.get(lib_id, ()) for on in in_use)
    }
