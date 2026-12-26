"""A ``NodeRegistry`` over fake nodes, each with its own ``/v1/info`` answer, for tests of what the registry makes of
it."""

from __future__ import annotations

import copy
from typing import Any

from media_preview_generator.nodes import protocol
from media_preview_generator.nodes import registry as reg
from tests.nodes.registry_harness import check_now

APP_VERSION = "9.9.9"


def gpu(device: str, *, status: str = "ok", error: str | None = None, **facts: Any) -> dict[str, Any]:
    return {"type": "NVIDIA", "device": device, "name": f"RTX {device}", "status": status, "error": error, **facts}


def node_info(
    uid: str = "uid-1",
    *,
    version: str = APP_VERSION,
    roles: tuple[str, ...] = (protocol.ROLE_WORKER,),
    gpus: tuple[dict, ...] = (),
    **blocks: Any,
) -> dict[str, Any]:
    """A node's ``/v1/info`` answer; ``blocks`` replaces or adds top-level ones."""
    return {
        "ok": True,
        "node": {"id": uid, "name": "nuc", "version": version, "protocols": [1], "roles": list(roles)},
        "platform": {"os": "Linux", "arch": "x86_64", "python": "3.12"},
        "worker": {
            "gpus": list(gpus),
            "gpu_error": None,
            "cpu": {"cores": 8, "load1": 0.5, "ram_total": 16, "ram_available": 8},
            "temp": {"path": "/tmp/node", "free_bytes": 10**9, "problem": None},
            "ffmpeg": {"path": "/usr/bin/ffmpeg", "version": "ffmpeg version 7.1"},
            "busy": 0,
        },
        **blocks,
    }


class FakeNode:
    """Answers from ``answer`` (a rescan from its GPUs, as a node does); an exception there is raised instead."""

    def __init__(self) -> None:
        self.answer: Any = node_info()

    def info(self) -> dict[str, Any]:
        if isinstance(self.answer, Exception):
            raise self.answer
        return copy.deepcopy(self.answer)

    def rescan_gpus(self) -> dict[str, Any]:
        worker = self.info()["worker"]
        return {"ok": True, "worker": {"gpus": worker["gpus"], "gpu_error": worker["gpu_error"]}}


def record(node_id: str = "n1", **fields: Any) -> dict[str, Any]:
    """A saved node, at an address of its own."""
    return {
        "id": node_id,
        "node_uid": None,
        "name": "nuc",
        "url": f"http://{node_id}:9494",
        "key": "k",
        "enabled": True,
        "path_mappings": [],
        **fields,
    }


class Nodes:
    """Saved nodes, the fake node behind each one, and the registry over them.

    What the registry hands to its health checks' pool runs at once, on the calling thread.
    """

    def __init__(self, *records: dict[str, Any], **registry_options: Any) -> None:
        self.records = list(records) or [record()]
        self.fakes: dict[str, FakeNode] = {}
        self.now = 1000.0
        self.revision = 1
        self.recorded: list[tuple[str, str]] = []
        options: dict[str, Any] = {
            "legacy_ping": lambda url, key: ("unreachable", ""),
            "record_uid": lambda node_id, uid, url: self.recorded.append((node_id, uid)),
            "served_plex_ids": lambda node_id: [],
            **registry_options,
        }
        self.registry = reg.NodeRegistry(
            revision_provider=lambda: self.revision,
            nodes_provider=lambda: [dict(saved) for saved in self.records],
            client_factory=lambda saved: self.node(saved["id"]),
            app_version=lambda: APP_VERSION,
            app_build=lambda: "",
            attempt_gap_s=0.0,
            clock=lambda: self.now,
            wall_clock=lambda: 1_700_000_000.0,
            **options,
        )
        self.registry._submit = lambda fn, *args: fn(*args)

    def node(self, node_id: str = "n1") -> FakeNode:
        return self.fakes.setdefault(node_id, FakeNode())

    def change(self, node_id: str = "n1", **fields: Any) -> None:
        """Save other values in a node's record, as the Nodes page does."""
        self.records = [{**saved, **fields} if saved["id"] == node_id else saved for saved in self.records]
        self.revision += 1

    def check(self, answer: Any = None, node_id: str = "n1") -> reg.NodeView:
        """Run a health check, of ``answer`` when one is given."""
        if answer is not None:
            self.node(node_id).answer = answer
        view = check_now(self.registry, node_id)
        assert view is not None
        return view
