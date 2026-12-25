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
from collections.abc import Iterable, Iterator
from dataclasses import dataclass
from typing import Any

from ..config.paths import swap_prefix, windows_native_path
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


def normalize_path(path: str) -> str:
    """A path in the form paths are compared in: forward slashes, no trailing slash, NFC.

    For comparing only: a server is always sent its own spelling of a path.
    """
    return unicodedata.normalize("NFC", path.replace("\\", "/").rstrip("/"))


def _normalize(path: str) -> str:
    """Return ``path`` with a trailing slash so prefix matches are folder-bounded.

    Without the trailing slash, ``/data/movies`` would falsely match
    ``/data/movies-archive/foo.mkv``.

    Backslashes are converted to forward slashes so a Plex server on
    Windows reporting ``F:\\Musikvideos\\…`` matches a mapping configured
    with prefix ``F:\\``. Linux's path comparison treats ``\\`` as just
    another character, so without this, no Windows-host mapping ever
    matches. Mirrors the same conversion in
    :func:`config.paths._normalize_prefix`.

    Also Unicode-NFC normalises so a Japanese folder like ``メディア``
    typed by the user (NFC) matches the same name read off an HFS+ source
    mount (NFD). NFC is a no-op for ASCII paths.
    """
    return normalize_path(path) + "/"


def apply_webhook_prefixes(webhook_path: str, mappings: list[dict[str, Any]]) -> list[str]:
    """Translate a webhook-source path (Sonarr/Radarr view) to candidate local paths.

    Each ``path_mappings`` entry can list one or more ``webhook_prefixes`` that
    represent how an external sender (Sonarr, Radarr, Tdarr) sees the path
    before it lands on this app's local mount. The same disk often shows up
    under both the sender's view (``/data/Movies/X.mkv``) and the local view
    (``/disk/Movies/X.mkv``). Webhook breadcrumbs / ownership checks
    should be done against the LOCAL path so per-server library remote_paths
    actually match.

    Returns the input path unchanged when no webhook prefix matches — caller
    then knows the path is already in local form (or there's a missing
    mapping, which the dispatcher's resolver will catch downstream).
    """
    if not mappings:
        return [webhook_path]

    candidates: list[str] = []
    for entry in mappings:
        local = entry.get("local_prefix") or ""
        if not local:
            continue
        for wp in entry.get("webhook_prefixes") or []:
            swapped = swap_prefix(webhook_path or "", wp, local) if wp else None
            if swapped is not None:
                candidates.append(swapped)
    if not candidates:
        candidates.append(webhook_path)
    return candidates


def _server_and_local_prefix(entry: dict[str, Any]) -> tuple[str, str]:
    """A ``path_mappings`` entry's server-side prefix (either key it has been stored under) and local prefix."""
    return entry.get("remote_prefix") or entry.get("plex_prefix") or "", entry.get("local_prefix") or ""


def apply_path_mappings(remote_path: str, mappings: list[dict[str, Any]]) -> list[str]:
    """Translate a server-side path to candidate local paths.

    A single ``remote_path`` can map to several local prefixes when the user
    has configured multi-disk mounts. We return every plausible local
    candidate — the caller then matches the canonical path against any of
    them.

    The mapping dict shape mirrors the existing ``path_mappings`` schema in
    ``settings.json``: each entry has ``remote_prefix`` and ``local_prefix``
    (or the legacy ``plex_prefix``/``local_prefix`` shape).
    """
    return [local for local, _root in path_mapping_candidates(remote_path, mappings)]


def path_mapping_candidates(remote_path: str, mappings: list[dict[str, Any]]) -> list[tuple[str, str | None]]:
    """:func:`apply_path_mappings`, with the ``local_prefix`` each candidate came from.

    Args:
        remote_path: A path as the server sees it.
        mappings: The server's ``path_mappings``.

    Returns:
        ``(local path, local_prefix)`` per candidate, in :func:`apply_path_mappings`' order; ``(remote_path, None)``
        when no mapping matches.
    """
    if not mappings:
        return [(remote_path, None)]

    # Convert backslashes up-front on both sides — see apply_webhook_prefixes.
    remote_path_fwd = (remote_path or "").replace("\\", "/")
    candidates: list[tuple[str, str | None]] = []
    for entry in mappings:
        remote, local = _server_and_local_prefix(entry)
        if not remote or not local:
            continue
        swapped = swap_prefix(remote_path_fwd, remote, local)
        if swapped is not None:
            candidates.append((swapped, local.rstrip("/") or "/"))
    if not candidates:
        candidates.append((remote_path, None))
    return candidates


def library_local_folders(remote_folder: str, mappings: list[dict[str, Any]]) -> list[str]:
    """Every folder on this app's disk that holds files of a server's library folder.

    Args:
        remote_folder: A library folder as the server sees it.
        mappings: The server's ``path_mappings``.

    Returns:
        :func:`apply_path_mappings`' candidates, then the ``local_prefix`` of each mapping that names a folder inside
        ``remote_folder`` (a library spread over several disks).
    """
    folders = apply_path_mappings(remote_folder, mappings)
    library = _normalize(remote_folder)
    for entry in mappings or []:
        remote, local = _server_and_local_prefix(entry)
        if remote and local and _normalize(remote) != library and _normalize(remote).startswith(library):
            folders.append(local.rstrip("/") or "/")
    return folders


def apply_inverse_path_mappings(local_path: str, mappings: list[dict[str, Any]]) -> list[str]:
    """Translate a local (canonical) path to candidate server-side paths.

    The inverse of :func:`apply_path_mappings`: matches ``local_path`` against
    each mapping's ``local_prefix`` and substitutes the ``remote_prefix``. Used
    by the Jellyfin reverse-lookup so a path-mapped server resolves the item id
    in its OWN path space — the plugin's ``FindByPath`` and the library scoping
    both key on the path as Jellyfin sees it, not the app's local mount.

    Returns ``[local_path]`` unchanged when no mapping matches (so local==remote
    setups are untouched).
    """
    if not mappings:
        return [local_path]

    local_fwd = (local_path or "").replace("\\", "/")
    candidates: list[str] = []
    for entry in mappings:
        remote, local = _server_and_local_prefix(entry)
        if not remote or not local:
            continue
        swapped = swap_prefix(local_fwd, local, remote)
        if swapped is not None:
            # A server on Windows stores ``D:\Media\TV\x.mkv``, never the mixed ``D:\Media/TV/x.mkv`` built here.
            for form in (windows_native_path(remote, swapped), swapped):
                if form and form not in candidates:
                    candidates.append(form)
    if not candidates:
        candidates.append(local_path)
    return candidates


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
    candidates: list[str] = [path]
    for cfg in configs:
        for translate in (apply_webhook_prefixes, apply_path_mappings):
            for translated in translate(path, cfg.path_mappings or []):
                if translated not in candidates:
                    candidates.append(translated)
    return candidates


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
    """A file's path in the form :func:`_normalize` gives a folder, to compare the two."""
    # Convert backslashes to forward slashes — on Linux, posixpath
    # treats ``\`` as a regular character, so ``dirname("F:\\X\\Y.mkv")``
    # returns ``""`` and the whole Windows path leaks into the basename,
    # which then can never match a forward-slash local_prefix. See #236.
    canonical_path = unicodedata.normalize("NFC", canonical_path).replace("\\", "/")
    # No ".." part may survive: "/movies/../other/x.mkv" starts with a library's folder but isn't in it. Not
    # ``normalise_server_path``, which strips: a file name may end in a space.
    if canonical_path:
        canonical_path = os.path.normpath(canonical_path)
    return _normalize(os.path.dirname(canonical_path)) + os.path.basename(canonical_path)


def _local_folders(server: ServerConfig, library: Library) -> Iterator[str]:
    """A library's folders on this machine, through the server's path mappings."""
    for remote_path in library.remote_paths:
        # An empty/whitespace remote path would normalise to "/" and
        # match every absolute file path; reject those explicitly.
        if (remote_path or "").strip():
            for local_candidate in library_local_folders(remote_path, server.path_mappings):
                if (local_candidate or "").strip():
                    yield local_candidate


# Per library, in match order: its folders as :func:`_normalize` gives them, each with the match it stands for.
LibraryIndex = list[list[tuple[str, OwnershipMatch]]]


def _folder_matches(server: ServerConfig, library: Library) -> Iterator[tuple[str, OwnershipMatch]]:
    """``(normalised folder, match)`` for each of a library's folders on this machine."""
    for folder in _local_folders(server, library):
        yield _normalize(folder), OwnershipMatch(server.id, library.id, library.name, folder)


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
    folders = tuple(_normalize(folder) for library in server.libraries for folder in _local_folders(server, library))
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
