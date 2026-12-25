"""Which folders a path from a request may name, and the one rule for whether it does.

The rule compares paths as they are written, so a library or a Plex config folder behind a symlink stays readable under
the name the user gave it. A path that must stay inside ``MEDIA_ROOT`` or ``PLEX_DATA_ROOT`` also goes through
``_helpers.safe_resolve_within``, which resolves symlinks.
"""

from __future__ import annotations

import os
from collections.abc import Iterable

from ...servers import ServerRegistry
from ...servers.base import ServerConfig
from ...servers.path_mapping import library_local_folders
from ...utils import sanitize_path


def clean_absolute_path(path: object) -> str | None:
    """A caller's path, trimmed and normalised.

    Args:
        path: What the caller sent.

    Returns:
        The path without ``..`` or repeated separators, or None when it isn't absolute text or holds a null byte.
    """
    if not isinstance(path, str) or "\x00" in path:
        return None
    cleaned = sanitize_path(path.strip())
    return cleaned if os.path.isabs(cleaned) else None


def path_under_roots(path: object, roots: Iterable[str]) -> str | None:
    """A caller's path when it is one of ``roots`` or inside one.

    Args:
        path: What the caller sent.
        roots: Folders the path may be in.

    Returns:
        The path from :func:`clean_absolute_path`, or None when it is refused there or lies outside every root.
    """
    cleaned = clean_absolute_path(path)
    if cleaned is None:
        return None
    for root in roots:
        # Without its trailing separator "/" is empty, so the prefix below is "/" again and not "//".
        folder = os.path.normpath(root).rstrip(os.sep)
        if cleaned == folder or cleaned.startswith(folder + os.sep):
            return cleaned
    return None


def server_library_roots(cfg: ServerConfig) -> list[str]:
    """Local folders of every library on one server, whatever the library's preview switch."""
    return [
        local
        for library in cfg.libraries
        for remote in library.remote_paths
        if (remote or "").strip()
        for local in library_local_folders(remote, cfg.path_mappings or [])
        if (local or "").strip()
    ]


def library_roots(registry: ServerRegistry) -> list[str]:
    """Local folders of every library on every enabled server, whatever the library's preview switch."""
    return [root for cfg in registry.configs() if cfg.enabled for root in server_library_roots(cfg)]
