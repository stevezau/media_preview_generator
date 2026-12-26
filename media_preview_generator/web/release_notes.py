"""Which GitHub releases are the app's own, and the shape the What's New popup reads them in.

Shared by the web app's live fetch and ``scripts/refresh_release_notes.py``, which writes the image's bundle on a CI
runner that has none of the app's packages installed: standard library only.
"""

from __future__ import annotations

import re

RELEASES_URL = "https://api.github.com/repos/stevezau/media_preview_generator/releases"
# GitHub's largest page, and how many of the app's own releases are kept from it: plugin and node releases share the
# list, so asking for only as many as are kept would return fewer.
PAGE_SIZE = 100
KEPT = 30
# App releases are bare version tags; plugin and node releases have their own prefixes.
_APP_TAG = re.compile(r"^v?\d+\.\d+\.\d+$")


def is_release(version: str) -> bool:
    """Whether a version or tag is one of the app's releases, which have an image tag and a Mac download of their own.

    A dev build's version goes on after the third number.
    """
    return _APP_TAG.match(version) is not None


def app_releases(releases: list[dict]) -> list[dict]:
    """The app's newest published releases out of GitHub's list, in the order given.

    Args:
        releases: The releases as GitHub's API returns them.

    Returns:
        At most ``KEPT`` dicts with version, name, date, body (markdown) and url.
    """
    return [
        {
            "version": release["tag_name"].lstrip("v"),
            "name": release.get("name") or release["tag_name"],
            "date": release.get("published_at") or "",
            "body": release.get("body") or "",
            "url": release.get("html_url") or "",
        }
        for release in releases
        if not release.get("draft") and is_release(release.get("tag_name") or "")
    ][:KEPT]
