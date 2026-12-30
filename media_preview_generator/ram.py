"""How much RAM this process may use, and how much of it is free now."""

from __future__ import annotations

import os


def _meminfo(path: str = "/proc/meminfo") -> tuple[int | None, int | None]:
    values: dict[str, int] = {}
    try:
        with open(path, encoding="ascii", errors="replace") as handle:
            for line in handle:
                name, _, rest = line.partition(":")
                parts = rest.split()
                if parts and parts[0].isdigit():
                    values[name] = int(parts[0]) * 1024
    except OSError:
        return None, None
    return values.get("MemTotal"), values.get("MemAvailable")


def _read_int(path: str) -> int | None:
    try:
        with open(path, encoding="ascii") as handle:
            text = handle.read().strip()
    except OSError:
        return None
    return int(text) if text.isdigit() else None


def _inactive_file(path: str, key: str) -> int:
    try:
        with open(path, encoding="ascii", errors="replace") as handle:
            for line in handle:
                name, _, value = line.partition(" ")
                if name == key and value.strip().isdigit():
                    return int(value)
    except OSError:
        pass
    return 0


def _cgroup_memory(cgroup_root: str = "/sys/fs/cgroup") -> tuple[int | None, int | None]:
    """A container's memory limit (``--memory``) and how much of it is free, from cgroup v2 or v1.

    Free is the limit less what the container uses, its page cache that the kernel drops first not counted (as
    ``docker stats`` counts it).

    Args:
        cgroup_root: Where the cgroup files are (v2's ``memory.max``, or v1's ``memory/memory.limit_in_bytes``).

    Returns:
        ``(limit, free)`` in bytes, or ``(None, None)`` with no limit to read (v2's ``max``, or not in a cgroup). v1's
        "no limit" is a huge number, which the caller's host figures cap.
    """
    v1 = os.path.join(cgroup_root, "memory")
    for folder, limit_name, usage_name, inactive_key in (
        (cgroup_root, "memory.max", "memory.current", "inactive_file"),
        (v1, "memory.limit_in_bytes", "memory.usage_in_bytes", "total_inactive_file"),
    ):
        if not os.path.exists(os.path.join(folder, limit_name)):
            continue
        limit = _read_int(os.path.join(folder, limit_name))
        usage = _read_int(os.path.join(folder, usage_name))
        if limit is None or usage is None:
            return None, None
        used = max(0, usage - _inactive_file(os.path.join(folder, "memory.stat"), inactive_key))
        return limit, max(0, limit - used)
    return None, None


def ram_total_and_free(
    meminfo_path: str = "/proc/meminfo", cgroup_root: str = "/sys/fs/cgroup"
) -> tuple[int | None, int | None]:
    """The RAM this process may use and how much of it is free: the host's, capped by a container's memory limit.

    ``/proc/meminfo`` is the host's: a container started with ``--memory 2g`` on a 192 GB host would say 192 GB.

    Returns:
        ``(total, free)`` in bytes; either is None when it can't be read (macOS and Windows have neither file).
    """
    total, available = _meminfo(meminfo_path)
    limit, free = _cgroup_memory(cgroup_root)
    if limit is not None:
        total = min(total, limit) if total is not None else limit
    if free is not None:
        available = min(available, free) if available is not None else free
    return total, available
