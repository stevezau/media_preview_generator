"""Which folders a path from a request may name, and the one rule for whether it does.

The rule compares paths as they are written, so a library or a Plex config folder behind a symlink stays readable under
the name the user gave it. A path that must stay inside ``MEDIA_ROOT`` or ``PLEX_DATA_ROOT`` also goes through
``safe_resolve_within``, which resolves symlinks.
"""

from __future__ import annotations

import os
from collections.abc import Iterable

from .path_mapping import library_local_folders
from .servers import ServerRegistry
from .servers.base import ServerConfig
from .utils import sanitize_path

PATH_OUTSIDE_MEDIA_ROOT = "That path is outside the media folder."

# Safe root directories for user-provided paths. All user-supplied
# paths must resolve within these directories before any filesystem
# operations are performed. Defaults to "/" (no restriction beyond
# null-byte / symlink-escape sanitisation in safe_resolve_within),
# since this is a self-hosted single-operator app and the user is
# also the operator. Operators who want defense-in-depth can pin the
# allowed root via env var (e.g. PLEX_DATA_ROOT=/plex).
PLEX_DATA_ROOT = os.path.realpath(os.environ.get("PLEX_DATA_ROOT", "/"))
MEDIA_ROOT = os.path.realpath(os.environ.get("MEDIA_ROOT", "/"))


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


def safe_resolve_within(user_path: str, allowed_root: str) -> str | None:
    """Resolve a user-provided path and verify it stays within *allowed_root*.

    Returns the canonical absolute path on success, or ``None`` when the
    path contains null bytes or escapes the allowed root directory.

    The implementation uses ``os.path.normpath`` followed by a
    ``str.startswith`` guard, which is the pattern recognised by CodeQL
    as path-traversal sanitisation (py/path-injection).
    """
    if "\x00" in user_path:
        return None

    normalized = os.path.normpath(user_path)
    resolved = os.path.realpath(normalized)
    root_real = os.path.realpath(allowed_root)

    if resolved == root_real:
        return resolved
    if root_real == os.sep:
        return resolved
    if not resolved.startswith(root_real + os.sep):
        return None

    return resolved


def user_path_within(user_path: str, allowed_root: str) -> str | None:
    """A user's absolute path to work on, normalised, with its symlinks kept; None when it leaves *allowed_root*.

    A relative path is refused: it would name something under the app's own working folder.
    ``safe_resolve_within`` makes the check, on the path the links lead to. The path itself is returned as it was
    given because libraries are matched by folder: a show folder that links to another disk is in its library, and
    the place it links to is in none.
    """
    absolute = clean_absolute_path(user_path)
    if absolute is None or safe_resolve_within(absolute, allowed_root) is None:
        return None
    # POSIX keeps two leading slashes, and "//media/TV" is in no library either.
    return absolute[1:] if absolute.startswith("//") else absolute


def first_file_within(user_paths: Iterable[str], allowed_root: str) -> str | None:
    """The first of ``user_paths`` that is a file inside *allowed_root*, as :func:`user_path_within` gives it."""
    for user_path in user_paths:
        path = user_path_within(user_path, allowed_root)
        if path and os.path.isfile(path):
            return path
    return None
