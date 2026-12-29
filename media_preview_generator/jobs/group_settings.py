"""Saved worker groups: what they can run, changing one, and putting a saved change into the running pool."""

from typing import TYPE_CHECKING

from loguru import logger

from ..gpu.cache import ensure_gpu_cache
from ..web.settings_manager import SettingsManager, get_settings_manager
from ..worker_groups import MAX_CPU_WORKERS, MAX_GPU_WORKERS, future_capacity, groups_from_legacy, member_policies

if TYPE_CHECKING:
    from .worker import WorkerPool


def future_job_capacity(settings: SettingsManager, kind: str) -> int:
    """Count configured compatible capacity with some time outside global quiet hours."""
    return future_capacity(settings.worker_groups, settings.get("quiet_hours"), kind)


def use_detected_gpus() -> None:
    """Give each GPU that works a group of one worker while the app is being set up.

    A new install starts with a CPU worker only, because its groups are made before the GPUs are known. Once setup is
    finished a GPU without a group is what the user chose, so nothing changes then.
    """
    settings = get_settings_manager()
    # Before the lock: the check runs FFmpeg.
    working = [gpu for gpu in ensure_gpu_cache() if gpu.get("status") != "failed"]
    with settings.locked():
        if settings.is_setup_complete():
            return
        groups = settings.worker_groups
        used = {policy["device"] for policy in member_policies(groups) if not policy.get("node")}
        added = groups_from_legacy({"cpu_threads": 0}, [gpu for gpu in working if gpu.get("device") not in used])
        if not added:
            return
        settings.update_worker_groups([*groups, *added])
    logger.info("Added a worker for each GPU found: {}", ", ".join(group["name"] for group in added))
    reconcile_group_settings(settings)


def reconcile_group_settings(settings: SettingsManager) -> str | None:
    """Apply the saved policy and wake waiters; never manufacture a processing pool."""
    from . import shared_pool
    from .group_runtime import fit_pool_to_settings, wake_group_runtime

    error = None
    failed = "Worker groups were saved, but the live worker refresh failed. Check the application log."
    try:
        pool = shared_pool.get_shared_worker_pool()
        if pool is not None and not fit_pool_to_settings(pool, settings):
            error = failed
        resize_text_detection_cpu_helpers()
    except Exception:
        logger.exception("Worker groups saved, but live reconciliation failed")
        error = failed
    finally:
        wake_group_runtime()
    return error


def resize_text_detection_cpu_helpers() -> None:
    """Resize credit text detection's CPU helpers (one per CPU worker) to the saved CPU worker count.

    Called outside the settings lock: the helper pool reads the saved count itself, never while holding its own lock.
    """
    try:
        from ..markers.credits.textdet_helper import reconcile_textdet_cpu_helpers

        reconcile_textdet_cpu_helpers()
    except Exception:
        logger.opt(exception=True).warning(
            "Could not resize credit text detection's CPU helpers to the new CPU worker count. "
            "The setting was saved and applies to the next file; idle helpers stop on their own within 10 minutes. "
            "The app log has the traceback.",
        )


def live_member_rows(pool: "WorkerPool | None") -> dict[tuple[str, str], dict]:
    """Index the pool's per-member snapshots by ``(group_id, member_id)``; empty when no pool is running."""
    if pool is None or not hasattr(pool, "member_snapshots"):
        return {}
    return {(row["group_id"], row["member_id"]): row for row in pool.member_snapshots()}


class ScaleRefused(Exception):
    """A quick-scale request that cannot be applied; carries the HTTP status and any extra response fields."""

    def __init__(self, message: str, status: int, **extra: object) -> None:
        super().__init__(message)
        self.status = status
        self.extra = extra


def scale_saved_member(group_id: str, member_id: str, delta: int) -> None:
    """Change one member's count by ``delta`` under the same lock and validation as a full edit.

    Raises:
        ScaleRefused: Unknown group or member (404), disabled group (409) or a count outside 1-64 (400).
        ValueError: The aggregate policy was refused (for example the weekly peak).
    """
    settings = get_settings_manager()
    with settings.locked():
        groups = settings.worker_groups
        group = next((entry for entry in groups if entry["id"] == group_id), None)
        if group is None:
            raise ScaleRefused("Worker group no longer exists", 404)
        member = next((entry for entry in group["members"] if entry["id"] == member_id), None)
        if member is None:
            raise ScaleRefused("That device is no longer in this group", 404)
        if not group["enabled"]:
            raise ScaleRefused("Enable the group first", 409)
        count = member["count"] + delta
        limit = MAX_CPU_WORKERS if member["resource"] == "cpu" else MAX_GPU_WORKERS
        if not 1 <= count <= limit:
            raise ScaleRefused(
                f"A device needs 1 to {limit} workers. To use zero, remove it in Settings, Workers.", 400
            )
        member["count"] = count
        settings.update_worker_groups(groups)


def scale_saved_group(
    group_id: str, *, delta: int | None = None, enabled: bool | None = None, member_id: str | None = None
) -> None:
    """Change one saved group under the same lock and validation as a full edit.

    A ``delta`` on a single-member group keeps the old meaning (at zero the group is disabled). On a
    multi-member group it needs ``member_id`` and then follows the strict member rules.

    Raises:
        KeyError: The group does not exist.
        ScaleRefused: A multi-member group without ``member_id`` (409) or a refused member change.
        ValueError: The aggregate policy was refused.
    """
    settings = get_settings_manager()
    with settings.locked():
        groups = settings.worker_groups
        group = next((entry for entry in groups if entry["id"] == group_id), None)
        if group is None:
            raise KeyError(group_id)
        if enabled is not None:
            group["enabled"] = enabled
        elif delta is not None:
            if len(group["members"]) > 1 or member_id is not None:
                if member_id is None:
                    raise ScaleRefused(
                        "Choose a device to scale",
                        409,
                        members=[member["id"] for member in group["members"]],
                    )
                scale_saved_member(group_id, member_id, delta)
                return
            member = group["members"][0]
            target = (member["count"] if group["enabled"] else 0) + delta
            if target <= 0:
                group["enabled"] = False
            else:
                member["count"] = target
                group["enabled"] = True
        settings.update_worker_groups(groups)
