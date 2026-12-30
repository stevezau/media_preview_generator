"""Translating a path between what a server or webhook sender calls a file and where this app's disk has it.

A mapping row is ``{remote_prefix or plex_prefix, local_prefix, webhook_prefixes?}``.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Iterable
from typing import Any

from .config.paths import normalize_prefix, path_matches_prefix

# A drive letter ("D:", "D:\Media", "D:/Media") or a UNC share ("\\nas\media"): a path on a Windows server.
_WINDOWS_PATH_RE = re.compile(r"^(?:[A-Za-z]:(?:[\\/]|$)|\\\\[^\\/])")


def windows_native_path(prefix: str, path: str) -> str | None:
    """``path`` with backslashes, as a server on Windows stores it, when ``prefix`` is a Windows path; else None.

    The mapping helpers build every path with forward slashes, which a Plex on Windows never stores: its database
    names ``D:\\Media\\TV\\x.mkv``, and the loudness and chapter lookups compare paths exactly.

    Args:
        prefix: The mapping prefix ``path`` was built from, as the user typed it.
        path: The mapped path.
    """
    if not _WINDOWS_PATH_RE.match((prefix or "").strip()):
        return None
    native = path.replace("/", "\\")
    # A prefix typed with its trailing separator ("D:\") leaves a doubled one at the join; a UNC path keeps its two.
    head = "\\\\" if native.startswith("\\\\") else ""
    return head + re.sub(r"\\{2,}", r"\\", native[len(head) :])


def path_after_prefix(path: str, prefix: str) -> str:
    """What follows ``prefix``'s folders in a forward-slashed ``path`` under it, spelled as in ``path``.

    Counts folders: the two may be in different Unicode forms, whose lengths differ. The result starts with ``/``
    unless it is empty.
    """
    depth = prefix.rstrip("/").count("/") + 1
    return "".join(f"/{part}" for part in path.split("/")[depth:])


def swap_prefix(path: str, from_prefix: str, to_prefix: str) -> str | None:
    """Replace the folder ``from_prefix`` at the start of ``path`` with ``to_prefix``.

    The two are compared composed (NFC), but the rest of the path keeps the spelling it has in ``path``: a file copied
    from macOS is stored decomposed (NFD) and only opens under that name.

    Args:
        path: An absolute path, with either kind of slash.
        from_prefix: The folder to replace, as the user typed it.
        to_prefix: The folder to put there, as the user typed it.

    Returns:
        The path with forward slashes, or None when ``path`` isn't ``from_prefix`` or inside it.
    """
    if not path_matches_prefix(path, from_prefix):
        return None
    base = to_prefix.replace("\\", "/").rstrip("/")
    rest = path_after_prefix(path.strip().replace("\\", "/"), normalize_prefix(from_prefix)).lstrip("/")
    return f"{base}/{rest}" if rest else (base or "/")


def normalize_path(path: str) -> str:
    """A path in the form paths are compared in: forward slashes, no trailing slash, NFC.

    For comparing only: a server is always sent its own spelling of a path.
    """
    return unicodedata.normalize("NFC", path.replace("\\", "/").rstrip("/"))


def folder_form(path: str) -> str:
    """Return ``path`` with a trailing slash so prefix matches are folder-bounded.

    Without the trailing slash, ``/data/movies`` would falsely match
    ``/data/movies-archive/foo.mkv``.

    Backslashes are converted to forward slashes so a Plex server on
    Windows reporting ``F:\\Musikvideos\\…`` matches a mapping configured
    with prefix ``F:\\``. Linux's path comparison treats ``\\`` as just
    another character, so without this, no Windows-host mapping ever
    matches. Mirrors the same conversion in
    :func:`..config.paths.normalize_prefix`.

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


def translated_paths(path: str, mappings: list[dict[str, Any]]) -> list[str]:
    """The distinct local forms of a path that is in a webhook sender's view or in the server's own; no disk access.

    ``path`` itself is among them when one of the two views has no mapping for it.
    """
    return list(dict.fromkeys([*apply_webhook_prefixes(path, mappings), *apply_path_mappings(path, mappings)]))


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
    library = folder_form(remote_folder)
    for entry in mappings or []:
        remote, local = _server_and_local_prefix(entry)
        if remote and local and folder_form(remote) != library and folder_form(remote).startswith(library):
            folders.append(local.rstrip("/") or "/")
    return folders


def local_folders(remote_folders: Iterable[str], mappings: list[dict[str, Any]] | None) -> list[str]:
    """:func:`library_local_folders` for all of a library's folders, in order.

    A blank folder is left out on either side: it would normalise to "/" and hold every file.

    Args:
        remote_folders: The library's folders as the server sees them.
        mappings: The server's ``path_mappings``.
    """
    return [
        local
        for remote in remote_folders
        if (remote or "").strip()
        for local in library_local_folders(remote, mappings or [])
        if (local or "").strip()
    ]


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


def path_to_canonical_local(path: str, path_mappings: list[dict[str, Any]]) -> str:
    """Map any path (Plex, webhook, or local) to canonical local path.

    Uses the first matching mapping: the server prefix (``remote_prefix``,
    or legacy ``plex_prefix``) or any webhook_prefix is replaced by
    local_prefix, and the rest of the path keeps its own spelling. If no
    mapping matches, the path is returned unchanged (treated as already local).

    Args:
        path: Absolute path as seen by Plex, webhook, or this app.
        path_mappings: Normalized rows or raw per-server rows (``remote_prefix`` or legacy ``plex_prefix``).

    Returns:
        Path in the form this app can use for file access / comparison.

    """
    if not path or not path_mappings:
        return path or ""
    path = path.strip().replace("\\", "/")
    for m in path_mappings:
        local_prefix = m.get("local_prefix") or ""
        if not local_prefix:
            continue
        server_prefix = m.get("remote_prefix") or m.get("plex_prefix") or ""
        for prefix in (server_prefix, *(m.get("webhook_prefixes") or [])):
            mapped = swap_prefix(path, prefix, local_prefix)
            if mapped is not None:
                return mapped
    return path


def expand_path_mapping_candidates(path: str, path_mappings: list[dict[str, Any]]) -> list[str]:
    """Return equivalent path candidates across all configured mapping rows.

    This helper expands a single input path into every plausible equivalent path
    using each mapping row. It is used for webhook matching so paths like
    ``/data/...`` can be tested against all mapped Plex roots (for example
    ``/disk...``, ``/disk2...``), not just the first matching row.

    Args:
        path: Absolute path reported by webhook/Plex/app.
        path_mappings: Normalized rows or raw per-server rows (``remote_prefix`` or legacy ``plex_prefix``).

    Returns:
        Ordered unique list of candidate paths. The original input path is first. A mapped name with accents keeps
        its own spelling, which is how the server stores it, followed by the composed (NFC) one.

    """
    if not path:
        return []

    cleaned_path = str(path).strip().replace("\\", "/")
    if not cleaned_path:
        return []
    if not path_mappings:
        return [cleaned_path]

    candidates = [cleaned_path]
    seen = {cleaned_path}

    def _add_mapped_candidate(source_prefix: str, target_prefix: str) -> None:
        if not target_prefix:
            return
        mapped = swap_prefix(cleaned_path, source_prefix, target_prefix)
        if mapped is None:
            return
        for candidate in (mapped, unicodedata.normalize("NFC", mapped)):
            for form in (candidate, windows_native_path(target_prefix, candidate)):
                if form and form not in seen:
                    seen.add(form)
                    candidates.append(form)

    for mapping in path_mappings:
        plex_prefix = mapping.get("remote_prefix") or mapping.get("plex_prefix") or ""
        local_prefix = mapping.get("local_prefix") or ""
        webhook_prefixes = mapping.get("webhook_prefixes") or []

        # Bidirectional Plex/local expansion for all rows.
        _add_mapped_candidate(plex_prefix, local_prefix)
        _add_mapped_candidate(local_prefix, plex_prefix)

        # Webhook aliases should fan out into both local and Plex forms.
        for webhook_prefix in webhook_prefixes:
            _add_mapped_candidate(webhook_prefix, local_prefix)
            _add_mapped_candidate(webhook_prefix, plex_prefix)
            _add_mapped_candidate(local_prefix, webhook_prefix)
            _add_mapped_candidate(plex_prefix, webhook_prefix)

    return candidates
