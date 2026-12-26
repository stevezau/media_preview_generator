"""Which of an item's files are Plex's optimized copies, which the app leaves alone everywhere.

A copy carries ``media_items.proxy_type`` (``proxyType`` in Plex's API) and lives under a "Plex Versions" folder,
wherever its "Version storage location" is. Both must hold, so an ordinary file is never skipped on one sign alone.
Stdlib only, so a Plex database node can import it.
"""

from __future__ import annotations

_FOLDER = "Plex Versions"


def is_optimized_copy(proxy_type: int | str | None, file: str | None) -> bool:
    """Whether a version's file is one of Plex's optimized copies."""
    return bool(proxy_type) and _FOLDER in (file or "").replace("\\", "/").split("/")


def not_optimized_copy_sql(item: str = "mi", part: str = "mp") -> str:
    """:func:`is_optimized_copy` negated, as an SQL condition on the ``media_items`` and ``media_parts`` aliases.

    ``instr`` matches case exactly; ``LIKE`` would not.
    """
    return (
        f"NOT (COALESCE({item}.proxy_type, 0) != 0 "
        f"AND instr('/' || REPLACE(COALESCE({part}.file, ''), char(92), '/') || '/', '/{_FOLDER}/') > 0)"
    )
