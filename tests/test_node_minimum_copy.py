"""The Plex database node version the docs and the app ask for covers every Plex the app supports."""

from __future__ import annotations

import re
from pathlib import Path

import pytest

from media_preview_generator.markers.publishers.plex_db import NODE_FOR_PMS

pytestmark = [pytest.mark.tooling, pytest.mark.docs]

ROOT = Path(__file__).resolve().parent.parent
APP = ROOT / "media_preview_generator"
SOURCES = sorted(
    [
        *(ROOT / "docs").rglob("*.md"),
        *(APP / "web" / "templates").glob("*.html"),
        *(APP / "servers").glob("*.py"),
    ]
)
# "version 1.2.2 or newer" and "node 1.2.2 or newer".
STATED_MINIMUM = re.compile(r"(?:version|node)\s+(\d+\.\d+\.\d+) or (?:newer|later)")


def _parts(version: str) -> tuple[int, ...]:
    return tuple(int(part) for part in version.split("."))


def test_no_stated_node_minimum_is_older_than_the_newest_plex_needs() -> None:
    newest_needed = max(NODE_FOR_PMS.values(), key=_parts)
    stated = [
        (str(path.relative_to(ROOT)), version)
        for path in SOURCES
        for version in STATED_MINIMUM.findall(path.read_text(encoding="utf-8"))
    ]

    assert stated, "no node minimum found, update the pattern"
    too_old = [(path, version) for path, version in stated if _parts(version) < _parts(newest_needed)]
    assert not too_old, f"a node this old refuses the newest supported Plex, say {newest_needed}: {too_old}"
