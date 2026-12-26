"""A node registry over fake nodes, shared by the tests of what nodes report."""

from __future__ import annotations

from media_preview_generator.nodes import registry as reg
from media_preview_generator.nodes.protocol import ROLE_WORKER
from tests.markers.fakes import SettableClock

APP_VERSION = "9.9.9"


def _info(uid="uid-1", version=APP_VERSION, roles=(ROLE_WORKER,), gpus=None, **extra):
    return {
        "ok": True,
        "node": {"id": uid, "name": "nuc", "version": version, "protocols": [1], "roles": list(roles)},
        "platform": {"os": "Linux", "arch": "x86_64", "python": "3.12"},
        "worker": {
            "gpus": gpus if gpus is not None else [],
            "cpu": {"cores": 8, "load1": 0.5, "ram_total": 16, "ram_available": 8},
            "busy": False,
        },
        **extra,
    }


GPU_OK = {"type": "NVIDIA", "device": "cuda:0", "name": "RTX", "status": "ok", "error": None}

GPU_BAD = {**GPU_OK, "status": "failed", "error": "driver gone"}


def _rescan_answer(*gpus):
    """A node's answer to a GPU rescan."""
    return {"ok": True, "worker": {"gpus": list(gpus), "gpu_error": None}}


def check_now(registry: reg.NodeRegistry, node_id: str = "n1") -> reg.NodeView | None:
    """``request_check``'s check, run here and now: it waits for one already running, then asks the node again."""
    view = registry.view(node_id)
    if view is None or not registry._nodes[node_id].record.get("enabled", True):
        return view
    registry._nodes[node_id].access_wanted = True
    registry._run_check(node_id)
    return registry.view(node_id)


class FakeClient:
    """Answers ``info`` / ``rescan_gpus`` from scripted queues; an exception instance in a queue is raised."""

    def __init__(self, record):
        self.record = record
        self.infos: list = []
        self.default_info: object = _info()
        self.rescans: list = []
        self.info_calls = 0
        self.rescan_calls = 0

    def info(self):
        self.info_calls += 1
        answer = self.infos.pop(0) if self.infos else self.default_info
        if isinstance(answer, Exception):
            raise answer
        return answer

    def rescan_gpus(self):
        self.rescan_calls += 1
        answer = self.rescans.pop(0) if self.rescans else _rescan_answer(GPU_OK)
        if isinstance(answer, Exception):
            raise answer
        return answer


class Harness:
    def __init__(self, nodes=None, access_store=None, attempt_gap_s=0.0, client_factory=None, legacy_ping=None):
        self.nodes = nodes if nodes is not None else [_record()]
        self.revision = 1
        self.clients: dict[str, FakeClient] = {}
        self.uids: list[tuple[str, str]] = []
        self.legacy = ("connected", "1.3.0")
        self.quick = True
        self.unseen_asked: list[list[str]] = []
        self.libraries: list[str] = []
        self.clock = SettableClock(1000.0)
        self.app_build = ""
        self.served_plex_ids = reg._default_served_plex_ids
        self.registry = reg.NodeRegistry(
            revision_provider=lambda: self.revision,
            nodes_provider=lambda: [dict(n) for n in self.nodes],
            client_factory=client_factory or self._client,
            legacy_ping=legacy_ping or (lambda url, key: self.legacy),
            record_uid=lambda node_id, uid, url: self.uids.append((node_id, uid)),
            quick_access=lambda client, mappings, unseen: self.unseen_asked.append(unseen) or self.quick,
            library_names=lambda paths: list(self.libraries),
            served_plex_ids=lambda node_id: self.served_plex_ids(node_id),
            app_version=lambda: APP_VERSION,
            app_build=lambda: self.app_build,
            attempt_gap_s=attempt_gap_s,
            clock=self.clock,
            wall_clock=lambda: 1_700_000_000.0,
            access_store=access_store,
        )

    def _client(self, record):
        client = FakeClient(record)
        self.clients[record["id"]] = client
        return client

    def client(self, node_id="n1") -> FakeClient:
        self.registry.views()  # builds the clients
        return self.clients[node_id]

    def change(self, **fields):
        self.nodes[0] = {**self.nodes[0], **fields}
        self.revision += 1


MAPPINGS = [{"app_prefix": "/data", "node_prefix": "/mnt"}]


def _record(**fields):
    return {
        "id": "n1",
        "node_uid": None,
        "name": "nuc",
        "url": "http://nuc:9494",
        "key": "k",
        "enabled": True,
        "path_mappings": list(MAPPINGS),
        **fields,
    }
