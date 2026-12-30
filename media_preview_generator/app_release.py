"""Where the app is published and which versions are its own releases. Standard library only:
``scripts/refresh_release_notes.py`` runs without the app's packages."""

from __future__ import annotations

import re

REPOSITORY = "stevezau/media_preview_generator"
API_URL = f"https://api.github.com/repos/{REPOSITORY}"

# App releases are bare version tags; plugin and node releases have their own prefixes.
_APP_TAG = re.compile(r"^v?\d+\.\d+\.\d+$")


def is_release(version: str) -> bool:
    """Whether a version or tag is one of the app's releases, which have an image tag and a Mac download of their own.

    A dev build's version goes on after the third number.
    """
    return _APP_TAG.match(version) is not None
