"""Worker pools for tests, with their workers given to worker groups the way the app sizes a pool."""

from __future__ import annotations

from media_preview_generator.config.worker_split import split_workers
from media_preview_generator.job_kinds import CPU_ONLY_KINDS, JOB_KINDS
from media_preview_generator.jobs.node_members import NodeHardware, NodeMemberHardware
from media_preview_generator.jobs.worker import Worker, WorkerPool
from media_preview_generator.worker_groups import group_resource_key, groups_from_legacy


def counted_groups(gpu_workers: int = 0, cpu_workers: int = 0, selected_gpus: list | None = None) -> list[dict]:
    """Always-open groups: the GPU workers shared across ``selected_gpus`` in order, then the CPU ones."""
    devices = [device for _type, device, _info in selected_gpus or []]
    shares = split_workers(gpu_workers, len(devices)) if devices else []
    gpu_config = [{"device": d, "workers": n, "enabled": True} for d, n in zip(devices, shares, strict=False) if n]
    groups = groups_from_legacy({"cpu_threads": cpu_workers, "gpu_config": gpu_config})
    return sorted(groups, key=lambda g: g["members"][0]["resource"] == "cpu")


def counted_pool(gpu_workers: int = 0, cpu_workers: int = 0, selected_gpus: list | None = None) -> WorkerPool:
    """A pool with the workers of :func:`counted_groups`."""
    selected = list(selected_gpus or [])
    pool = WorkerPool(selected)
    pool.reconcile_groups(counted_groups(gpu_workers, cpu_workers, selected), selected)
    return pool


class _AnyNode(NodeHardware):
    """Every node has hardware for its members: what a hand-made node worker stands for."""

    def member(self, policy: dict) -> NodeMemberHardware:
        return NodeMemberHardware(True, "", policy["node"])

    def member_can_come_back(self, policy: dict) -> bool:
        return True


def join(pool: WorkerPool, worker: Worker) -> Worker:
    """Put a hand-made worker (any node, any GPU) in the pool as the one worker of its own always-open group."""
    resource = "cpu" if worker.worker_type == "CPU" else "gpu"
    number = len(pool.workers) + 1
    policy = {
        "id": f"hand-{number}:m1",
        "group_id": f"hand-{number}",
        "member_id": "m1",
        "name": f"hand-made {number}",
        "enabled": True,
        "availability": {"mode": "always", "windows": []},
        "resource": resource,
        "device": worker.gpu_device,
        "node": worker.node_id,
        "count": 1,
        "job_types": [kind for kind in JOB_KINDS if resource == "cpu" or kind not in CPU_ONLY_KINDS],
    }
    key = group_resource_key(policy)
    worker.policy_id, worker.group_id, worker.member_id = policy["id"], policy["group_id"], "m1"
    worker.group_name, worker.group_resource = policy["name"], key
    pool._policies[policy["id"]] = policy
    pool._policy_targets[policy["id"]] = 1
    pool._resource_targets[key] = pool._resource_targets.get(key, 0) + 1
    if worker.node_id:
        pool._node_hardware = _AnyNode()
    worker._done_event = pool._worker_done_event
    pool.workers.append(worker)
    return worker
