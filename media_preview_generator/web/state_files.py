"""The JSON files this app keeps in its config folder: what each one holds, and the newest backup that can be read."""

import json
from collections.abc import Callable
from pathlib import Path
from typing import Any

from ..utils import timestamped_backups


def _is_setup_state(data: Any) -> bool:
    # The step is compared with a number on every page until setup is finished (``is_setup_complete``).
    return isinstance(data, dict) and type(data.get("step", 0)) is int and isinstance(data.get("data", {}), dict)


# Whether a file's contents have its shape. One that doesn't (cut short by a full disk, or edited by hand) must not be
# used: settings.json would read as a new install, which lets its first visitor choose the access token, and
# schedules.json as no schedules while their crons go on running.
_SHAPES: dict[str, Callable[[Any], bool]] = {
    "settings.json": lambda data: isinstance(data, dict),
    # Its schedules an object too: a load that meets anything else fails part way, as on a corrupt file.
    "schedules.json": lambda data: isinstance(data, dict) and isinstance(data.get("schedules", {}), dict),
    "webhook_history.json": lambda data: isinstance(data, list),
    "setup_state.json": _is_setup_state,
    # Without a token, the app would make a new one and every script holding the old one would stop working.
    "auth.json": lambda data: isinstance(data, dict) and isinstance(data.get("token"), str) and bool(data["token"]),
}


def check_shape(name: str, data: Any) -> None:
    """Refuse contents that aren't what the app keeps in one of its files.

    Args:
        name: The file, for example ``settings.json``.
        data: Its parsed contents.

    Raises:
        ValueError: ``data`` doesn't have the file's shape.
    """
    if not _SHAPES[name](data):
        raise ValueError(f"the contents aren't what this app keeps in {name}")


def read_state_file(name: str, path: str | Path) -> Any:
    """Read one of the app's files, or a backup of one.

    Args:
        name: The file whose shape the contents must have, for example ``settings.json``.
        path: Where to read it from.

    Returns:
        The parsed contents.

    Raises:
        OSError: The file can't be opened.
        ValueError: It isn't JSON, or doesn't have the shape of ``name``.
    """
    with open(path, encoding="utf-8") as handle:
        data = json.load(handle)
    check_shape(name, data)
    return data


def newest_readable_backup(path: str | Path) -> str | None:
    """The backup to restore one of the app's files from by hand.

    Args:
        path: The live file.

    Returns:
        The newest of the app's own backups that can be read. The single ``<file>.bak`` of older app versions comes
        last: newer versions leave it where it is, so it can be years old. None when no backup can be read.
    """
    for backup in (*reversed(timestamped_backups(str(path))), f"{path}.bak"):
        try:
            read_state_file(Path(path).name, backup)
        except (OSError, ValueError):
            continue
        return backup
    return None
