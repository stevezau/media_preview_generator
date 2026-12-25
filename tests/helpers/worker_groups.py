"""Worker groups as Settings saves them, for tests."""

from __future__ import annotations

# The job types a member takes when a test doesn't say: what each kind of device is usually set to.
DEFAULT_JOB_TYPES = {"cpu": ("previews", "loudness"), "gpu": ("previews", "intro_credits")}


def member(
    member_id: str = "m1",
    resource: str = "cpu",
    device: str | None = None,
    count: int = 1,
    job_types: list[str] | tuple[str, ...] | None = None,
    node: str | None = None,
) -> dict:
    """One device in a group; ``node`` is left out for this app's own hardware, as in the saved settings."""
    raw = {
        "id": member_id,
        "resource": resource,
        "device": device,
        "count": count,
        "job_types": list(job_types or DEFAULT_JOB_TYPES[resource]),
    }
    if node is not None:
        raw["node"] = node
    return raw


def group(
    group_id: str, *members: dict, name: str | None = None, enabled: bool = True, availability: dict | None = None
) -> dict:
    """A group of ``members``, always available unless ``availability`` says otherwise."""
    return {
        "id": group_id,
        "name": name or group_id,
        "enabled": enabled,
        "availability": availability or {"mode": "always", "windows": []},
        "members": list(members),
    }


def cpu_group(**changes) -> dict:
    """A group in the flat shape from before members, which saving turns into the current one."""
    return {
        "id": "cpu-a",
        "name": "Loudness",
        "enabled": True,
        "resource": "cpu",
        "device": None,
        "count": 2,
        "job_types": ["loudness"],
        "availability": {"mode": "always", "windows": []},
        **changes,
    }
