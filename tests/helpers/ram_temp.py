"""Whether pytest's temp folders can live in ``/dev/shm`` (RAM) on this machine."""

from __future__ import annotations

import os
import shutil
from pathlib import Path

# A run writes about 1.3 GB; the rest is headroom for a second run on the same machine.
_NEEDED_BYTES = 4 * 1024**3
# systemd's default SYSTEM_UID_MAX. Logind never cleans up after a system user.
_SYSTEM_UID_MAX = 999


def ram_temp_root(
    shm: Path = Path("/dev/shm"),
    logind: Path = Path("/run/systemd/seats"),
    linger: Path = Path("/var/lib/systemd/linger"),
) -> str | None:
    """The RAM folder to put pytest's temp folders in, or None to keep the default temp folder.

    Args:
        shm: The tmpfs folder.
        logind: A folder that exists only while systemd-logind runs (``pam_systemd`` makes the same check).
        linger: Where logind keeps one file per user whose session outlives their logins.

    Returns:
        ``shm`` when it has the room and nothing will empty it during the run; None otherwise.
    """
    if not shm.is_dir() or shutil.disk_usage(shm).free < _NEEDED_BYTES:
        return None
    if logind.is_dir() and _logind_empties_it_at_logout(linger):
        return None
    return str(shm)


def _logind_empties_it_at_logout(linger: Path) -> bool:
    """Whether logind deletes this user's ``/dev/shm`` files when their last login ends (``RemoveIPC=yes``, its
    default).

    A run started by an agent, tmux or a service outlives that login and loses its temp folders while it uses them. On
    a machine with ``RemoveIPC=no``, set ``PYTEST_DEBUG_TEMPROOT=/dev/shm``: logind.conf isn't read here.
    """
    import pwd

    uid = os.getuid()
    if uid <= _SYSTEM_UID_MAX:
        return False
    try:
        user = pwd.getpwuid(uid).pw_name
    except KeyError:
        return False  # no account, so no login of this user to end
    return not (linger / user).exists()
