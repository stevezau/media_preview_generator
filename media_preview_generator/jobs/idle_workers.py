"""The Workers panel's rows before a job has started any worker: one idle row per worker the saved groups ask for."""

from __future__ import annotations

from loguru import logger

from ..gpu.cache import ensure_gpu_cache
from ..worker_groups import group_is_available, group_resource_key, member_policies
from .node_members import read_node_hardware
from .worker_naming import cpu_worker_label, friendly_device_label, gpu_worker_label, node_worker_label

# What an idle worker's row says about work, as ``JobDispatcher.build_worker_statuses`` says it: a field missing here
# would change how the row is drawn once a job starts.
_NO_WORK = {
    "status": "idle",
    "job_id": None,
    "current_file": "",
    "current_title": "",
    "progress_percent": 0,
    "speed": "0.0x",
    "remaining_time": 0.0,
    "fallback_active": False,
    "fallback_reason": None,
    "fallback_title": "",
    "fallback_until": None,
    "ffmpeg_started": False,
    "current_phase": "",
    "chapter_progress": None,
    "node": None,
    "node_state": None,
    "node_cause": None,
}


def idle_worker_statuses() -> list[dict]:
    """One idle row per saved worker that could run now, named and numbered as the live pool will name and number it.

    Returns:
        Rows shaped like ``JobDispatcher.build_worker_statuses``'; empty when the settings can't be read.
    """
    try:
        from ..web.settings_manager import get_settings_manager

        groups = get_settings_manager().worker_groups
    except Exception:
        logger.opt(exception=True).debug("Could not read worker counts from settings")
        return []

    gpus = {info.get("device"): info for info in ensure_gpu_cache() if info.get("status") != "failed"}
    statuses: list[dict] = []
    policies = member_policies(groups)
    nodes = read_node_hardware(policies)
    type_seq: dict[tuple[str | None, str], int] = {}
    for policy in policies:
        if not policy["enabled"] or not group_is_available(policy):
            continue
        node = policy.get("node")
        hardware = nodes.member(policy) if node else None
        if hardware is not None and not hardware.available:
            continue
        if not node and policy["resource"] == "gpu" and policy["device"] not in gpus:
            continue
        for index in range(policy["count"]):
            seq_key = (node, policy["resource"])
            seq = type_seq[seq_key] = type_seq.get(seq_key, 0) + 1
            if policy["resource"] == "gpu":
                gpu = (hardware.gpu if hardware is not None else gpus.get(policy["device"])) or {}
                label = gpu_worker_label(seq, friendly_device_label(gpu, policy["device"], gpu.get("type")))
            else:
                label = cpu_worker_label(seq)
            entry = {
                **_NO_WORK,
                "worker_id": len(statuses) + 1,
                "slot_number": index + 1,
                "worker_type": policy["resource"].upper(),
                "worker_name": label,
                "group_id": policy["group_id"],
                "member_id": policy["member_id"],
                "group_name": policy["name"],
                "group_resource": policy["resource"],
                "device": policy["device"] if policy["resource"] == "gpu" else None,
                "retiring": False,
            }
            if node and hardware is not None:
                entry["worker_name"] = node_worker_label(hardware.node_name, label)
                entry["group_resource"] = group_resource_key(policy)
                entry["node"] = nodes.node_ref(node)
                entry["node_state"] = nodes.node_state(node)
                entry["node_cause"] = nodes.node_cause(node)
            statuses.append(entry)
    return statuses
