"""Looking at a process a test started."""

from __future__ import annotations

from pathlib import Path


def is_running(pid: int) -> bool:
    """Whether a process is alive. A zombie waiting for its parent to reap it isn't.

    A process that ends between the open and the read raises ProcessLookupError, one gone before it FileNotFoundError.
    """
    try:
        return Path(f"/proc/{pid}/stat").read_text(encoding="ascii").rsplit(")", 1)[1].split()[0] != "Z"
    except (FileNotFoundError, ProcessLookupError):
        return False
