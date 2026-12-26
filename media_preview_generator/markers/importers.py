"""Which crowd skip database a server's importer plugin copies its markers from.

Kept free of any import from this app: the markers store reads it, and the store sits under the server clients.
"""

from __future__ import annotations

import re
from collections.abc import Iterable

# Plugins that write IntroDB / TheIntroDB / SkipDB / AniSkip answers as the server's own segments, by the database they
# import ("intro db" covers TheIntroDB too). Intro Skipper is left out on purpose: it fingerprints the server's own
# files (local detection), it doesn't copy a crowd database.
_IMPORTER_DATABASES = {
    "introdb": re.compile(r"intro[ _-]?db", re.IGNORECASE),
    "skipdb": re.compile(r"skip[ _-]?db", re.IGNORECASE),
    "aniskip": re.compile(r"ani[ _-]?skip", re.IGNORECASE),
}


def importer_plugin(plugin_names: Iterable[str]) -> str | None:
    """The installed plugins that import a crowd skip database, so the server's markers are that data again.

    Args:
        plugin_names: Names of the server's installed plugins.

    Returns:
        Their names joined with ", " in the server's order, or None when there is none.
    """
    names = [name for name in plugin_names if any(p.search(name) for p in _IMPORTER_DATABASES.values())]
    return ", ".join(names) or None


def importer_database(text: str) -> str:
    """Which crowd database importer plugin names (or the :func:`imported_detail` naming them) point to.

    Args:
        text: Plugin names, or an imported evidence row's detail.

    Returns:
        "introdb", "skipdb" or "aniskip"; "" when none matches or several do (a server with importers of two
        databases: its markers could be a copy of either).
    """
    found = [database for database, pattern in _IMPORTER_DATABASES.items() if pattern.search(text)]
    return found[0] if len(found) == 1 else ""


def imported_detail(plugin_names: str) -> str:
    """Why a server's markers don't count as a second opinion (shown with its evidence in the Inspector)."""
    return f"Markers on this server look imported from {plugin_names}; not a second opinion for that database"
