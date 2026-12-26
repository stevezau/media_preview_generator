"""The files a job runs: the paths it was sent, or the libraries it lists, and how many a retry takes."""

from __future__ import annotations

import dataclasses
import os
import random
from collections.abc import Callable, Collection
from types import SimpleNamespace
from typing import Any

from ..processing.types import ProcessableItem
from ..scan_filters import ScanFilters, pick_filter_config
from ..servers.base import ServerConfig
from .lifecycle import server_pin

# Largest retry (or verify) job, and the most files one Check servers run takes; a bigger backlog (a new library's
# unindexed files, many drifted items) waits for a later run instead.
MAX_RETRY_FILES = 500


def _all_libraries_listed(cfg: ServerConfig) -> ServerConfig:
    # Vendor enumeration skips libraries with previews turned off; the other features have their own library selection.
    return dataclasses.replace(cfg, libraries=[dataclasses.replace(lib, enabled=True) for lib in cfg.libraries])


# Config keys of job types removed from the app; a job saved by an older build must not fall through to a full scan.
RETIRED_JOB_CONFIG_KEYS = frozenset({"decide_again", "online_recheck", "version_rerun"})


def build_items(
    job_config: dict,
    *,
    registry: Any,
    cancel_check: Callable[[], bool] | None = None,
    progress_callback: Callable[..., None] | None = None,
    enabled: Callable[[ServerConfig], bool],
    libraries: Callable[[ServerConfig], list],
    label: str,
    sort_by: str | None = None,
    finished: Collection[str] = (),
) -> tuple[list[ProcessableItem], list[str], dict[str, str]]:
    """Files for a job: explicit paths (webhook, manual, Inspector) or library enumeration.

    Args:
        job_config: The job's config (``file_paths`` + ``webhook_item_id_hints``, or ``libraries``).
        registry: The job's ``ServerRegistry``.
        cancel_check: True once the job is cancelled (stops enumeration).
        progress_callback: ``(current, total, message)`` for the enumeration banner.
        enabled: Whether the feature is on for a server.
        libraries: The libraries the feature goes to on a server.
        label: The feature's name, for warnings and the enumeration banner.
        sort_by: Start new job's Processing Order: ``newest``/``oldest`` (date added, within each library) or
            ``random``; anything else keeps the season-folder order.
        finished: Local paths a retry's chain has already finished with; none of them is listed again.

    Returns:
        Items in ``sort_by`` order, else sorted by season folder then path (a season's episodes run together), warnings
        for the job, and for explicit paths the path each item was given as (a sender's view, before path mapping);
        empty for a listing.
    """
    from ..allowed_paths import PATH_OUTSIDE_MEDIA_ROOT
    from ..servers.plex_client import expand_directory_to_media_files
    from . import orchestrator

    warnings: list[str] = []
    items: list[ProcessableItem] = []
    sender_paths: dict[str, str] = {}
    file_paths = [str(p).strip() for p in (job_config.get("file_paths") or []) if str(p).strip()]
    if file_paths:
        # A feature's ownership ignores the preview opt-in (markers/ownership.py), so the local path is picked among
        # every library; with preview-enabled libraries only, a markers-only library's sender path would stay unmapped.
        configs = [_all_libraries_listed(cfg) for cfg in registry.configs()]
        mappings = [m for cfg in configs for m in (cfg.path_mappings or [])]
        hints = job_config.get("webhook_item_id_hints") or {}
        pin = server_pin(job_config)
        by_path: dict[str, ProcessableItem] = {}
        for raw in expand_directory_to_media_files(file_paths, mappings, cancel_check=cancel_check):
            canonical, _owners = orchestrator.resolve_webhook_path_to_canonical(raw, configs, log_resolution=False)
            # More than one form when servers see the file under different local paths.
            forms = orchestrator.webhook_path_forms(raw, canonical, configs, hints.get(raw) or {}, pin)
            if not forms:
                warnings.append(f"{PATH_OUTSIDE_MEDIA_ROOT} Not processed: {raw}")
            for index, (form, sender_hints) in enumerate(forms):
                if form in finished:
                    continue
                known = by_path.get(form)
                if known is not None:
                    # Two senders (Sonarr and Plex, say) reported one file: one item, with each server's id either
                    # knows; the first sender's id wins a clash.
                    for server_id, item_id in sender_hints.items():
                        known.item_id_by_server.setdefault(server_id, item_id)
                    continue
                # Only the first form stands for the sent path: a later job for another form lists that form alone,
                # so each file keeps its own row and count in the retry chain.
                if index == 0:
                    sender_paths[form] = raw
                by_path[form] = ProcessableItem(
                    canonical_path=form,
                    server_id="",
                    item_id_by_server=sender_hints,
                    title=os.path.basename(form),
                )
        items = list(by_path.values())
    elif RETIRED_JOB_CONFIG_KEYS & job_config.keys():
        warnings.append("This job type was retired; nothing to do")
    else:
        requested: dict[str, list[str]] = {}
        for entry in job_config.get("libraries") or []:
            requested.setdefault(str(entry["server_id"]), []).append(str(entry["library_id"]))
        library_ids: dict[str, list[str]] = {}
        candidates: list[ServerConfig] = []
        known_ids: set[str] = set()
        for cfg in registry.configs():
            known_ids.add(cfg.id)
            if requested and cfg.id not in requested:
                continue
            name = cfg.name or cfg.id
            if not cfg.enabled:
                if requested:
                    warnings.append(f"Skipped {name}: {name} is disabled")
                continue
            if not enabled(cfg):
                if requested:
                    warnings.append(f"Skipped {name}: {label} is turned off on {name}")
                continue
            allowed = [lib.id for lib in libraries(cfg)]
            if cfg.id in requested:
                names = {lib.id: lib.name for lib in cfg.libraries}
                ids = [lid for lid in requested[cfg.id] if lid in allowed]
                warnings.extend(
                    f"Skipped {names.get(lid) or lid}: {label} isn't on for it"
                    for lid in requested[cfg.id]
                    if lid not in allowed
                )
            else:
                ids = allowed
            if not ids:
                continue
            library_ids[cfg.id] = ids
            candidates.append(_all_libraries_listed(cfg))
        warnings.extend(
            f"Skipped server {sid}: {sid} is no longer configured" for sid in requested if sid not in known_ids
        )
        filters = ScanFilters.from_config(SimpleNamespace(**pick_filter_config(job_config)))
        pairs, errors = orchestrator.enumerate_items_for_servers(
            candidates,
            enumerate_one=lambda processor, cfg: processor.list_canonical_paths(
                cfg,
                library_ids=library_ids[cfg.id],
                sort_by=sort_by,
                filters=filters,
                cancel_check=cancel_check,
                progress_callback=progress_callback,
            ),
            cancel_check=cancel_check,
            label=label,
            progress_callback=progress_callback,
        )
        items = [item for _cfg, item in pairs]
        warnings.extend(f"Couldn't list {name}: {err}" for name, err in errors)
    if sort_by == "random":
        # One show's episodes usually sit on one disk; mixed up, parallel workers read from several disks at once.
        random.Random().shuffle(items)
    elif sort_by not in ("newest", "oldest"):
        items.sort(key=lambda i: (os.path.dirname(i.canonical_path), i.canonical_path))
    unique: dict[str, ProcessableItem] = {}
    for item in items:
        unique.setdefault(item.canonical_path, item)
    return list(unique.values()), warnings, sender_paths
