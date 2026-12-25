"""Worker groups as Settings saves them, and the nodes their members can run on, for tests."""

from __future__ import annotations

import pytest

from media_preview_generator.nodes.registry import (
    STATE_GPU_LOST,
    STATE_READY,
    NodeCapacity,
    NodeRegistry,
    NodeView,
    set_registry,
)

# The job types a member takes when a test doesn't say: what each kind of device is usually set to.
DEFAULT_JOB_TYPES = {"cpu": ("previews", "loudness"), "gpu": ("previews", "intro_credits")}

NODE_GPU = {"type": "nvidia", "device": "cuda:0", "name": "Quadro P5000", "status": "ok"}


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
        "job_types": list(DEFAULT_JOB_TYPES[resource] if job_types is None else job_types),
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


def window(days: list[int], start: str = "23:00", end: str = "07:00") -> dict:
    """An ``availability`` open from ``start`` to ``end`` on ``days`` (0 is Monday)."""
    return {"mode": "scheduled", "windows": [{"days": days, "start": start, "end": end}]}


class FakeRegistry(NodeRegistry):
    """In-memory registry: each node has a view and a capacity; ``revision`` bumps on every change."""

    # A plain class attribute shadows NodeRegistry's read-only property so the fake can bump it directly.
    revision = 0

    def __init__(self) -> None:
        self.revision = 0
        self._views: dict[str, NodeView] = {}
        self._capacity: dict[str, NodeCapacity] = {}
        self.reads = 0
        self.waiting: list[list[str]] = []

    def put(
        self,
        node_id: str,
        *,
        state: str = STATE_READY,
        gpus: tuple = (NODE_GPU,),
        reason: str = "",
        name=None,
        roles: tuple = ("worker",),
        cause: str = "",
    ) -> None:
        self._views[node_id] = NodeView(
            id=node_id,
            name=name or node_id,
            url=f"http://{node_id}:9494",
            enabled=True,
            state=state,
            reason=reason,
            version="1",
            roles=tuple(roles),
            gpus=tuple(gpus),
            cpu_cores=24,
            legacy=False,
            last_seen=None,
            cause=cause,
        )
        ready = state == STATE_READY
        self._capacity[node_id] = NodeCapacity(cpu=ready or state == STATE_GPU_LOST, gpu=ready, reason=reason)
        self.revision += 1

    def remove(self, node_id: str) -> None:
        self._views.pop(node_id, None)
        self._capacity.pop(node_id, None)
        self.revision += 1

    def views(self) -> list[NodeView]:
        return list(self._views.values())

    def view(self, node_id: str) -> NodeView | None:
        self.reads += 1
        return self._views.get(node_id)

    def capacity(self, node_id: str) -> NodeCapacity:
        return self._capacity.get(node_id, NodeCapacity(False, False, "node removed"))

    def work_waiting(self, node_ids) -> None:
        self.waiting.append(sorted(node_ids))


@pytest.fixture
def registry():
    """A ``FakeRegistry`` in place of the app's; a test module takes it with ``registry = worker_groups.registry``."""
    fake = FakeRegistry()
    set_registry(fake)
    yield fake
    set_registry(None)
