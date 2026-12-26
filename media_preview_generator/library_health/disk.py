"""Looking for preview files on disk: "it isn't there" and "couldn't look" are different answers.

A media share or Plex's Media folder that isn't mounted answers "no such file" for everything under it, so that
answer only counts while the folder above it can be listed and holds something.
"""

from __future__ import annotations

import os
from collections.abc import Sequence

from loguru import logger

from .models import Cell, CellState, error_reason

# Files without an answer (from the disk, or from a server) that a count can carry: they only make the to-do list that
# much longer, and the next check puts them right. With more than this share missing, the count would say more about the
# mount or the server than about the library, so the cell becomes an error and the last good numbers stay on the page.
UNANSWERED_LIMIT = 0.10


class DiskLook:
    """One check's answers about the folders it looks under; each root is listed once."""

    def __init__(self) -> None:
        """Start with nothing listed."""
        self._roots: dict[str, str] = {}

    def why_unseen(self, root: str, error: OSError | None = None, *, folder: str = "") -> str:
        """Why a file that wasn't found can't be called missing.

        Args:
            root: The folder the file must be under: Plex's ``Media/localhost``, or the library's media folder. Empty
                when the server names no folder that holds the file.
            error: What looking raised; None when the file's folder was listed and the file wasn't in it.
            folder: The file's folder, named when there is no root to check.

        Returns:
            "" when the file is known to be missing, otherwise the reason it couldn't be looked for.
        """
        if error is not None and not isinstance(error, FileNotFoundError | NotADirectoryError):
            return str(error)
        if not root:
            return str(error) if error is not None else f"{folder} is empty"
        if root not in self._roots:
            self._roots[root] = _root_problem(root)
        return self._roots[root]


def _root_problem(root: str) -> str:
    """Why ``root`` can't vouch for what is missing under it, or "" when it lists something."""
    try:
        with os.scandir(root) as listing:
            return "" if next(listing, None) is not None else f"{root} is empty"
    except OSError as exc:
        return str(exc)


def unseen_previews(reasons: Sequence[str], total: int, *, library: str, server: str) -> Cell | None:
    """Log the files whose previews couldn't be looked for, and fail the cell when there are too many.

    Args:
        reasons: One reason per file that couldn't be looked for.
        total: Files in the library.
        library: The library's name.
        server: The server's name.

    Returns:
        The ERROR cell to show instead of counts, or None when the count stands (those files are then to do).
    """
    if not reasons:
        return None
    too_many = len(reasons) > total * UNANSWERED_LIMIT
    logger.warning(
        "Library Health: couldn't look for the previews of {} of {} files in {} on {}: {}; {}",
        len(reasons),
        total,
        library,
        server,
        reasons[0],
        "keeping the last numbers" if too_many else "counting those as to do",
    )
    if not too_many:
        return None
    reason = f"Couldn't look for the previews of {len(reasons)} of {total} files: {reasons[0]}"
    return Cell(CellState.ERROR, reason=error_reason(reason))
