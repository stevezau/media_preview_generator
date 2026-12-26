"""Bridge saved worker groups to the shared pool without stale per-job policy."""

from __future__ import annotations

import threading
import time
from collections.abc import Callable
from datetime import datetime, timedelta
from typing import TYPE_CHECKING

from loguru import logger

from ..job_kinds import JOB_KIND_SENTENCE_NAMES

if TYPE_CHECKING:
    from ..config import Config
    from ..web.jobs import JobManager
    from ..web.settings_manager import SettingsManager
    from .node_members import NodeHardware
    from .worker import WorkerPool

_capacity_changed = threading.Event()


def current_group_policy(config: Config | None = None) -> tuple[list[dict] | None, int | None]:
    """Read saved groups and their revision together.

    ``(None, None)`` only where there is no ``SettingsManager`` and no config to read them from.
    """
    from ..web.settings_manager import peek_settings_manager

    settings = peek_settings_manager()
    if settings is not None:
        with settings.locked():
            return settings.worker_groups, settings.worker_groups_revision
    groups = getattr(config, "worker_groups", None)
    return (groups, None) if isinstance(groups, list) else (None, None)


def current_groups(config: Config | None = None) -> list[dict] | None:
    """Prefer persisted live application policy to a job's stale config snapshot."""
    return current_group_policy(config)[0]


def capacity_for_groups(
    groups: list[dict],
    selected_gpus: list,
    kind: str,
    *,
    now: datetime | None = None,
    nodes: NodeHardware | None = None,
) -> dict:
    """Distinguish policy, hardware, nodes and hours from ordinary busy worker slots.

    Args:
        groups: Saved groups or member policies.
        selected_gpus: This app's usable GPUs as ``(type, device, info)``.
        kind: Job kind.
        now: Local clock override.
        nodes: The node registry snapshot to judge node members by; read fresh when omitted.

    Returns:
        ``configured``, ``open``, ``available``, ``busy``, ``reason`` (ready, off_hours, hardware, node_unavailable,
        configuration), ``detail`` (the node and its reason when every compatible member is on an unavailable node,
        else ``""``) and ``next_opening``.
    """
    from ..worker_groups import group_is_available, member_policies, next_group_opening, supports_job
    from .node_members import member_detected, read_node_hardware

    devices = {device for _, device, _ in selected_gpus}
    compatible = [g for g in member_policies(groups) if g["enabled"] and supports_job(g, kind)]
    if nodes is None:
        nodes = read_node_hardware(compatible)
    detected = [g for g in compatible if member_detected(g, devices, nodes)]
    opened = [g for g in detected if group_is_available(g, now=now)]
    openings = [next_group_opening(g, now=now) for g in detected]
    future = [value for value in openings if value is not None]
    reason = "ready" if opened else "off_hours" if detected else "hardware" if compatible else "configuration"
    detail = ""
    if reason == "hardware" and all(g.get("node") for g in compatible):
        reason = "node_unavailable"
        detail = "; ".join(
            dict.fromkeys(
                f"{hardware.node_name}: {hardware.reason}" for hardware in (nodes.member(g) for g in compatible)
            )
        )
        # Only jobs ask for capacity, so a job waits on these nodes alone: check them soon, not after a back-off.
        from ..nodes.registry import note_work_waiting

        try:
            note_work_waiting({g["node"] for g in compatible})
        except Exception as exc:  # only brings a check forward; the capacity answer stands
            logger.debug("Couldn't bring the next check of nodes forward: {}", exc)
    return {
        "configured": sum(g["count"] for g in compatible),
        "open": sum(g["count"] for g in opened),
        "available": 0,
        "busy": 0,
        "reason": reason,
        "detail": detail,
        "next_opening": min(future).isoformat() if future else None,
    }


def runtime_capacity(kind: str, *, now: datetime | None = None) -> dict:
    """Read capacity before admission/enumeration without constructing a worker pool."""
    from ..web.settings_manager import peek_settings_manager

    settings = peek_settings_manager()
    groups = current_groups()
    if groups is None:
        # Application startup migrates groups before accepting jobs. Old
        # embedded callers without a SettingsManager retain their prior path.
        return {"configured": 1, "open": 1, "available": 0, "busy": 0, "reason": "ready", "next_opening": None}
    from ..worker_groups import member_policies

    local_gpu = any(p["resource"] == "gpu" and not p.get("node") for p in member_policies(groups))
    assert settings is not None  # without a SettingsManager there are no saved groups
    selected = build_selected_gpus(settings) if local_gpu else []
    return capacity_for_groups(groups, selected, kind, now=now)


def admission_capacity(kind: str) -> int | None:
    """Open compatible workers for the kind: none means its jobs wait at the start-up gate."""
    if current_groups() is None:
        return None
    return runtime_capacity(kind)["open"]


def mark_admission_wait(manager: JobManager, job_id: str, kind: str) -> None:
    """Explain worker-capacity admission separately from the start-up slot limit."""
    message = f"Queued: waiting for {JOB_KIND_SENTENCE_NAMES.get(kind, kind)} worker capacity"
    manager.update_progress(job_id, current_item=message)
    manager.note_slot_wait(job_id)
    job = manager.get_job(job_id)
    parent_id = (job.config or {}).get("parent_job_id") if job else None
    if parent_id:
        manager.update_progress(parent_id, current_item=message)


def admission_options(manager: JobManager, job_id: str, kind: str | None) -> dict:
    """Carry a runner's kind and visible resource wait into the start-up gate."""
    if kind is None:
        return {}
    options = {"kind": kind, "on_resource_wait": lambda: mark_admission_wait(manager, job_id, kind)}
    from ..web.job_gate import get_job_gate

    gate = get_job_gate()
    if gate.has_request(job_id):
        gate.complete_preflight(job_id)
        options["request_id"] = job_id
    return options


def refresh_worker_groups(
    pool: WorkerPool, config: Config | None = None, selected_gpus: list | None = None, *, force: bool = False
) -> bool:
    """Reconcile current policy and time; periodic calls do no hardware discovery.

    Settings saves and initializers supply a fresh detected selection. The
    dispatch loop only reevaluates cached hardware and current policy, at most
    once per second, unless the node registry changed since the last refresh
    (a node going offline or coming back) while a member uses a node. Returns
    False when there are no saved groups to read (``current_group_policy``).
    """
    from .node_members import registry_revision

    now = time.monotonic()
    uses_nodes = any(policy.get("node") for policy in pool._policies.values())
    # Only read the registry when a member uses a node: its revision syncs from settings, and this runs on every
    # dispatch pass.
    node_revision = registry_revision() if uses_nodes else None
    nodes_changed = uses_nodes and node_revision != pool._node_revision
    if not force and selected_gpus is None and not nodes_changed and now - pool._group_refresh_at < 1:
        return True
    groups, revision = current_group_policy(config)
    if groups is None:
        return False
    pool.reconcile_groups(groups, selected_gpus, revision=revision)
    pool._group_refresh_at = now
    if node_revision is None:
        # Policies that just gained a node member: the revision the reconcile read the registry at.
        node_revision = pool._node_hardware.revision
    pool._node_revision = node_revision
    return True


def wake_group_runtime() -> None:
    """Wake the existing dispatcher after policy changes; never initialize one."""
    from .dispatcher import get_dispatcher

    _capacity_changed.set()
    dispatcher = get_dispatcher()
    if dispatcher is not None:
        dispatcher.wake()


def _opening_text(opening: object) -> str:
    """When a worker group opens, in the app's time zone: ``03:00`` within a day, ``Fri 03:00`` within a week.

    The message is written once, not redrawn, so "within a day" (not "today") keeps a bare time unambiguous.
    """
    from ..worker_groups import application_timezone, local_now

    try:
        when = datetime.fromisoformat(str(opening))
    except ValueError:
        return str(opening)
    zone = application_timezone()
    when = (when if when.tzinfo is not None else when.replace(tzinfo=zone)).astimezone(zone)
    ahead = when - local_now()
    if ahead < timedelta(days=1):
        return when.strftime("%H:%M")
    if ahead < timedelta(days=7):
        return when.strftime("%a %H:%M")
    return when.strftime("%Y-%m-%d %H:%M")


def capacity_wait_message(capacity: dict) -> str:
    """Explain resource waiting separately from the start-up gate."""
    reason = capacity.get("reason")
    if reason == "hardware":
        return "Waiting for configured hardware: check the worker group's device"
    if reason == "node_unavailable":
        detail = capacity.get("detail")
        return f"Waiting for a node: {detail}" if detail else "Waiting for a node to come back"
    if reason == "off_hours":
        opening = capacity.get("next_opening")
        if not opening:
            return "Waiting for worker availability"
        return f"Waiting for worker availability until {_opening_text(opening)}"
    if reason == "configuration":
        return "Waiting for worker configuration: add or enable a compatible worker group"
    return "Waiting for worker availability"


def wait_for_capacity(
    manager: JobManager,
    job_id: str,
    kind: str,
    cancel_check: Callable[[], bool],
    pause_check: Callable[[], bool] | None = None,
) -> bool:
    """Wait before admission without creating workers, retry attempts or large queues."""
    last = None
    while not cancel_check():
        if pause_check is None or not pause_check():
            capacity = runtime_capacity(kind)
            if capacity["open"]:
                return True
            reason = capacity_wait_message(capacity)
            state = (reason, capacity.get("next_opening"))
            if state != last:
                manager.mark_resource_wait(job_id, reason, next_eligible=capacity.get("next_opening"))
                last = state
        _capacity_changed.wait(timeout=1.0)
        _capacity_changed.clear()
    return False


def build_selected_gpus(settings: SettingsManager, detected: list[dict] | None = None) -> list:
    """Build the selected_gpus list from the worker groups, gpu_config and the GPU cache.

    The worker groups say which GPUs have workers and how many; gpu_config holds each GPU's tuning. Only detected,
    working GPUs that an enabled group uses are returned.
    The ``ffmpeg_threads`` value from gpu_config is attached to each
    gpu_info dict so WorkerPool._create_worker can pick it up.

    Args:
        settings: SettingsManager instance.
        detected: GPUs from ``ensure_gpu_cache()``. Callers holding the settings lock must pass it (taken before
            the lock) so detection, which can take seconds, never runs under that lock. When omitted, GPUs are
            detected (or read from the cache) here.

    Returns:
        List of (gpu_type, gpu_device, gpu_info) tuples for enabled GPUs.

    """
    if detected is None:
        from ..web.routes._helpers import ensure_gpu_cache

        detected = ensure_gpu_cache()
    cached_gpus = detected

    gpu_config = settings.gpu_config  # list of per-GPU config dicts

    # Build a lookup from device path -> gpu_config entry
    config_by_device = {
        entry["device"]: entry for entry in gpu_config if isinstance(entry, dict) and entry.get("device")
    }

    from ..worker_groups import member_policies

    # A node's GPU is not this app's hardware, even when its device string matches a local one.
    policies = [p for p in member_policies(settings.worker_groups) if not p.get("node")]
    grouped_devices = {p["device"] for p in policies if p["resource"] == "gpu" and p["enabled"]}
    selected = []
    for g in cached_gpus:
        device = g.get("device", "")
        if device not in grouped_devices or g.get("status") == "failed":
            continue
        info = dict(g)
        info["ffmpeg_threads"] = config_by_device.get(device, {}).get("ffmpeg_threads", 2)
        selected.append((g["type"], device, info))
    return selected


def fit_pool_to_settings(pool: WorkerPool, settings: SettingsManager, config: Config | None = None) -> bool:
    """Give a running pool the workers the saved settings and the detected GPUs ask for.

    Register the pool first, so a save that lands later finds it. The settings are read and applied under their lock,
    so a save landing in between isn't undone; detection never runs while that lock is held.

    Args:
        pool: The running worker pool.
        settings: SettingsManager instance.
        config: The job's config, when a job starts.

    Returns:
        False when the pool couldn't be fitted and keeps the workers it has; the reason is logged as a warning.
    """
    from ..web.routes._helpers import ensure_gpu_cache

    try:
        detected = None
        # Again when a late GPU check or a rescan ended meanwhile: the older list would undo the workers it added.
        while detected != (latest := ensure_gpu_cache()):
            detected = latest
            with settings.locked():
                selected = build_selected_gpus(settings, detected=detected)
                refresh_worker_groups(pool, config, selected, force=True)
    except Exception:
        logger.opt(exception=True).warning(
            "Couldn't match the running workers to the saved worker settings, so they stay as they were. "
            "The app log has the traceback."
        )
        return False
    return True
