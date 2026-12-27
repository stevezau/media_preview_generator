"""The workers as the app shows them now: one row each for the Dashboard, and grouped by machine for the Nodes page."""

import os
from typing import Any

from loguru import logger

from ..jobs.idle_workers import idle_worker_statuses
from .jobs import get_job_manager

# This app's own machine, where a node's id would be (``work_by_machine``).
THIS_APP = ""


def current_worker_rows() -> list[dict[str, Any]]:
    """Every worker's row, busy or idle.

    Workers are always-present slots that jobs feed files into, so the configured ones show whatever is going on:

    1. A job feeds the workers: the rows it keeps up to date.
    2. A job runs but no row came yet: on a big library, listing the files first takes 30-60 s. Idle rows from the
       saved groups, numbered as the live ones will be, so nothing is swapped on screen when they come.
    3. No job runs: the pool's own workers, or idle rows from the saved groups before the first job made a pool.
    """
    manager = get_job_manager()
    if statuses := manager.get_worker_statuses():
        return [status.to_dict() for status in statuses]
    if manager.get_running_jobs():
        return idle_worker_statuses()
    return _pool_rows()


def _pool_rows() -> list[dict[str, Any]]:
    """The dispatcher's workers, idle ones from the saved groups when there is none yet, or nothing on an error."""
    try:
        from ..jobs.dispatcher import get_dispatcher

        dispatcher = get_dispatcher()
        if dispatcher is not None:
            return dispatcher.build_worker_statuses()
    except Exception:
        logger.opt(exception=True).debug("Could not get dispatcher worker statuses")
        return []
    return idle_worker_statuses()


def work_by_machine(rows: list[dict[str, Any]]) -> dict[str, dict[str, list[dict[str, Any]]]]:
    """What each machine's workers are doing.

    Args:
        rows: Every worker's row (``current_worker_rows``).

    Returns:
        Node id (or ``THIS_APP``) -> ``{"workers", "running"}``. ``workers`` is ``{"device", "count"}`` for each GPU and
        for the CPU (``device`` None). ``running`` is ``{"title", "kind", "percent", "device", "on_cpu"}`` for each file
        a worker holds, in slot order; ``on_cpu`` is True while a GPU worker does its file on the CPU, because its GPU
        couldn't. A machine with no workers isn't in it.
    """
    machines: dict[str, dict[str, list[dict[str, Any]]]] = {}
    for row in sorted(rows, key=lambda row: row["worker_id"]):
        machine = machines.setdefault(row["node"]["id"] if row["node"] else THIS_APP, {"workers": [], "running": []})
        device = row["device"]
        workers = next((entry for entry in machine["workers"] if entry["device"] == device), None)
        if workers is None:
            machine["workers"].append({"device": device, "count": 1})
        else:
            workers["count"] += 1
        path, title = row["current_file"], row["current_title"]
        if row["status"] != "processing" or not path:
            continue
        machine["running"].append(
            {
                # A file with no title of its own carries its path there.
                "title": title if title and title != path else os.path.basename(path),
                "kind": row.get("job_kind") or "",
                "percent": float(row["progress_percent"] or 0),
                "device": device,
                "on_cpu": bool(row["fallback_active"]),
            }
        )
    return machines
