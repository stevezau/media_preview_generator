"""macOS answers for the Plex database role: where Plex keeps its data and its server id.

The rest of the role runs as it does on Linux: the POSIX lock probe (``fcntl``, with the BSD ``struct flock`` layout,
``markers/publishers/plex_db.py``), the filesystem type from statfs(2) instead of ``/proc/self/mountinfo``
(``markers/fs.py``), and users by uid. Plex on macOS writes no ``Preferences.xml``: its preferences, the server id among
them, are a property list in the user's ``Library/Preferences`` (support.plex.tv/articles/201105343).

Standard library only, so the module imports anywhere.
"""

from __future__ import annotations

import os
import plistlib

PLEX_PREFS_DOMAIN = "com.plexapp.plexmediaserver"
# Plex's hidden setting for a data folder moved off the default place: the folder "Plex Media Server" is made in.
PLEX_DATA_PATH_KEY = "LocalAppDataPath"
PLEX_MACHINE_ID_KEY = "ProcessedMachineIdentifier"


def plex_prefs_path() -> str:
    """``~/Library/Preferences/com.plexapp.plexmediaserver.plist``: the preferences of the Plex this user runs."""
    return os.path.join(os.path.expanduser("~"), "Library", "Preferences", f"{PLEX_PREFS_DOMAIN}.plist")


def _plex_pref(name: str) -> str | None:
    """One of Plex's preferences as text, or None when the file or the value isn't there."""
    try:
        with open(plex_prefs_path(), "rb") as fh:
            prefs = plistlib.load(fh)
    except (OSError, plistlib.InvalidFileException, ValueError):
        return None
    value = prefs.get(name) if isinstance(prefs, dict) else None
    return (str(value).strip() or None) if value is not None else None


def default_plex_config_dir() -> str:
    """The "Plex Media Server" folder of the Plex that runs as this user.

    ``~/Library/Application Support/Plex Media Server``, or the folder Plex's ``LocalAppDataPath`` preference names
    when the user moved it there.
    """
    moved = os.path.expanduser(_plex_pref(PLEX_DATA_PATH_KEY) or "")
    base = moved or os.path.join(os.path.expanduser("~"), "Library", "Application Support")
    return os.path.join(base, "Plex Media Server")


def plex_machine_identifier(plex_config_dir: str) -> str:
    """The ``ProcessedMachineIdentifier`` of the Plex whose data folder is ``plex_config_dir``, from its preferences.

    The preferences file belongs to the one Plex that runs as this user, so its value only names a folder that is that
    Plex's own (:func:`default_plex_config_dir`); any other folder belongs to some other Plex, and gets "".

    Args:
        plex_config_dir: Plex's data folder as this node was given it.

    Returns:
        The identifier, or "" when it isn't there or the folder isn't this user's Plex's.
    """
    # samefile, not a path compare: APFS ignores case, so "~/library/..." is the same folder.
    try:
        if not os.path.samefile(plex_config_dir, default_plex_config_dir()):
            return ""
    except OSError:
        return ""
    return _plex_pref(PLEX_MACHINE_ID_KEY) or ""
