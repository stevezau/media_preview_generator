"""Private, atomic continuations for jobs parked outside worker availability.

Only unfinished work and aggregate accounting are saved. Clients, registries,
worker objects and cached Plex bundle metadata never cross this boundary.
"""

from __future__ import annotations

import json
import os
import re
import tempfile
import time
import uuid
from pathlib import Path
from typing import Any

from ..processing.types import ProcessableItem
from ..utils import _fsync_dir

_SAFE_ID = re.compile(r"[A-Za-z0-9_-]{1,128}\Z")
# A checkpoint is on disk for a moment before the job's reference to it is saved: a younger file is left alone.
_UNREFERENCED_AFTER_S = 600


def _drop_names(value: object) -> bool:
    return isinstance(value, list) and all(isinstance(name, str) for name in value)


def _validate_accounting(snapshot: dict) -> None:
    """Reject corrupt accounting rather than prematurely completing remaining work."""
    state = snapshot.get("state")
    if not isinstance(state, dict):
        raise ValueError("Invalid checkpoint accounting")
    for key in ("successful", "failed", "cpu_fallback_files", "slow_path_files", "slow_path_interval", "total_items"):
        value = state.get(key, 0)
        if type(value) is not int or value < 0:
            raise ValueError("Invalid checkpoint counter")
    if "total_items" in state and state["total_items"] != (
        len(snapshot["items"]) + state.get("successful", 0) + state.get("failed", 0)
    ):
        raise ValueError("Checkpoint work and counters disagree")
    outcomes = state.get("outcome_counts", {})
    if not isinstance(outcomes, dict) or any(type(v) is not int or v < 0 for v in outcomes.values()):
        raise ValueError("Invalid checkpoint outcomes")
    failed = state.get("failed_paths", [])
    if not isinstance(failed, list) or any(not isinstance(path, str) for path in failed):
        raise ValueError("Invalid checkpoint failed work")
    node_failures = state.get("node_failures", {})
    if not isinstance(node_failures, dict) or any(
        not isinstance(path, str) or not isinstance(why, str) for path, why in node_failures.items()
    ):
        raise ValueError("Invalid checkpoint node failures")
    drops = state.get("node_drops", {})
    if not isinstance(drops, dict) or any(
        not isinstance(path, str) or not _drop_names(names) for path, names in drops.items()
    ):
        raise ValueError("Invalid checkpoint node tries")
    starts = state.get("node_start_failures", {})
    if not isinstance(starts, dict) or any(
        not isinstance(path, str) or type(count) is not int or count < 0 for path, count in starts.items()
    ):
        raise ValueError("Invalid checkpoint node tries")
    dropped_on = state.get("dropped_on", {})
    if not isinstance(dropped_on, dict) or any(
        not isinstance(path, str) or not isinstance(node, str) for path, node in dropped_on.items()
    ):
        raise ValueError("Invalid checkpoint node drops")
    excluded = state.get("excluded_nodes", {})
    if not isinstance(excluded, dict) or any(
        not isinstance(path, str)
        or not isinstance(nodes, dict)
        or any(not isinstance(node, str) or not isinstance(name, str) for node, name in nodes.items())
        for path, nodes in excluded.items()
    ):
        raise ValueError("Invalid checkpoint excluded nodes")
    if not isinstance(state.get("publishers_aggregate", {}), dict):
        raise ValueError("Invalid checkpoint publisher accounting")


def item_descriptor(item: ProcessableItem) -> dict[str, Any]:
    """Keep a work item's identity while discarding enumeration-time caches."""
    return {
        "canonical_path": item.canonical_path,
        "server_id": item.server_id,
        "item_id_by_server": dict(item.item_id_by_server),
        "title": item.title,
        "library_id": item.library_id,
        "original_title": item.original_title,
    }


def checkpoint_items(snapshot: dict) -> list[ProcessableItem]:
    """Validate and reconstruct unfinished work, without stale bundle metadata."""
    raw_items = snapshot.get("items")
    if not isinstance(raw_items, list):
        raise ValueError("Checkpoint items must be a list")
    items = []
    for raw in raw_items:
        if not isinstance(raw, dict):
            raise ValueError("Invalid checkpoint work item")
        path = raw.get("canonical_path")
        server_id = raw.get("server_id")
        ids = raw.get("item_id_by_server", {})
        if not isinstance(path, str) or not os.path.isabs(path) or not isinstance(server_id, str):
            raise ValueError("Invalid checkpoint work identity")
        if not isinstance(ids, dict) or not all(isinstance(k, str) and isinstance(v, str) for k, v in ids.items()):
            raise ValueError("Invalid checkpoint server identifiers")
        title = raw.get("title", "")
        library = raw.get("library_id")
        if not isinstance(title, str) or (library is not None and not isinstance(library, str)):
            raise ValueError("Invalid checkpoint work metadata")
        original = raw.get("original_title")
        if original is not None and not isinstance(original, str):
            raise ValueError("Invalid checkpoint work metadata")
        items.append(ProcessableItem(path, server_id, dict(ids), title, library, original))
    return items


def _directory(config_dir: str | Path, job_id: str) -> Path:
    if not isinstance(job_id, str) or not _SAFE_ID.fullmatch(job_id):
        raise ValueError("Invalid checkpoint job ID")
    return Path(config_dir) / "job_checkpoints"


def _path(config_dir: str | Path, job_id: str, reference: str) -> Path:
    directory = _directory(config_dir, job_id)
    if not isinstance(reference, str) or not re.fullmatch(re.escape(job_id) + r"\.[0-9a-f]{32}\.json", reference):
        raise ValueError("Invalid checkpoint reference")
    return directory / reference


def write_checkpoint(config_dir: str | Path, job_id: str, snapshot: dict, *, bookkeeping: dict | None = None) -> str:
    """Durably save a new continuation; caller commits its reference before detaching.

    Failure leaves the caller's live tracker intact. Unique references ensure a
    later attempt cannot overwrite an earlier committed continuation.
    """
    checkpoint_items(snapshot)
    _validate_accounting(snapshot)
    directory = _directory(config_dir, job_id)
    directory.mkdir(mode=0o700, parents=True, exist_ok=True)
    reference = f"{job_id}.{uuid.uuid4().hex}.json"
    payload = {**snapshot, "version": 1, "job_id": job_id, "bookkeeping": bookkeeping or {}}
    temporary = None
    try:
        with tempfile.NamedTemporaryFile(mode="w", encoding="utf-8", dir=directory, delete=False) as output:
            temporary = output.name
            json.dump(payload, output, ensure_ascii=False, separators=(",", ":"), allow_nan=False)
            output.flush()
            os.fsync(output.fileno())
        os.replace(temporary, directory / reference)
        temporary = None
        _fsync_dir(str(directory))
    finally:
        if temporary is not None:
            Path(temporary).unlink(missing_ok=True)
    return reference


def read_checkpoint(config_dir: str | Path, job_id: str, reference: str) -> dict:
    """Read only the named job's private continuation and validate its identity."""
    path = _path(config_dir, job_id, reference)
    fd = os.open(path, os.O_RDONLY | os.O_NOFOLLOW)
    with os.fdopen(fd, encoding="utf-8") as source:
        payload = json.load(source)
    if not isinstance(payload, dict) or payload.get("version") != 1 or payload.get("job_id") != job_id:
        raise ValueError("Checkpoint belongs to another job or format")
    checkpoint_items(payload)
    _validate_accounting(payload)
    if not isinstance(payload.get("bookkeeping", {}), dict):
        raise ValueError("Invalid checkpoint bookkeeping")
    return payload


def delete_checkpoint(config_dir: str | Path, job_id: str, reference: str) -> None:
    """Remove a continuation only after its job no longer needs it."""
    _path(config_dir, job_id, reference).unlink(missing_ok=True)


def delete_unreferenced_checkpoints(
    config_dir: str | Path, referenced: set[str | None], *, keep_job_ids: set[str]
) -> int:
    """Remove continuations no job refers to, as a stop between writing one and saving its reference leaves.

    Args:
        config_dir: The app's config folder.
        referenced: Every checkpoint reference a job holds.
        keep_job_ids: Jobs whose references can't be read; their files stay.

    Returns:
        The number of files removed.
    """
    cutoff = time.time() - _UNREFERENCED_AFTER_S
    removed = 0
    try:
        files = list((Path(config_dir) / "job_checkpoints").iterdir())
    except OSError:
        return 0
    for path in files:
        if path.name in referenced or path.name.split(".", 1)[0] in keep_job_ids:
            continue
        try:
            if path.stat().st_mtime < cutoff:
                path.unlink()
                removed += 1
        except OSError:
            continue
    return removed
