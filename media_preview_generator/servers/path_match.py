"""Matching a server's file paths against this app's path for the same file."""

from __future__ import annotations

import unicodedata


def path_key(path: str) -> str:
    """A file path in the form used to compare a server's paths with ours: NFC, forward slashes."""
    return unicodedata.normalize("NFC", path.replace("\\", "/"))


def folder_and_name(path: str) -> str:
    """The parent folder and file name of ``path`` (the file name alone when it has no folder)."""
    return "/".join(path_key(path).rstrip("/").split("/")[-2:]).lstrip("/")


def ends_in(path: str, tail: str) -> bool:
    """Whether ``path`` ends in the whole components ``tail``, as :func:`folder_and_name` gives them."""
    key = path_key(path)
    return key == tail or key.endswith("/" + tail)
