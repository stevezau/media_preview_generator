"""Settings and setup wizard API routes."""

import os
import shutil
import sqlite3
import tempfile
import uuid
from collections.abc import Callable
from typing import Any
from urllib.parse import urlparse

from flask import jsonify, request, send_file
from loguru import logger

from ...config import MAX_CPU_THREADS, VALID_TONEMAP_ALGORITHMS, validate_processing_thread_totals
from ...jobs import routing
from ...markers.settings import mask_global
from ...processing.retry_queue import DEFAULT_RETRY_COUNT
from ...utils import is_docker_environment
from ...worker_groups import legacy_group_view
from .. import auth
from ..auth import api_token_required, login_required, setup_or_auth_required
from ..config_backup import BackupRejected, extract_full_backup, write_full_backup
from ..jobs import PRIORITY_FROM_LABEL, PRIORITY_HIGH, PRIORITY_LABELS, parse_priority
from . import api
from ._helpers import (
    MEDIA_ROOT,
    PATH_OUTSIDE_MEDIA_ROOT,
    PLEX_DATA_ROOT,
    _safe_resolve_within,
)

_LOOPBACK_HOSTS = frozenset({"localhost", "127.0.0.1", "::1"})


def _url_has_loopback_host(url: str) -> bool:
    """True when the URL's hostname resolves to the local loopback interface."""
    if not url:
        return False
    try:
        host = (urlparse(url).hostname or "").lower()
    except (ValueError, AttributeError):
        return False
    return host in _LOOPBACK_HOSTS


def _loopback_in_docker_warning(url: str) -> str | None:
    """Return a user-facing warning when `url` points at localhost from a container.

    Inside a Docker container, `localhost` refers to the container itself —
    not the host — so any URL the user configured against `localhost` will be
    unreachable from the running app. Outside Docker (native install) we
    stay out of the way because loopback URLs work fine there.
    """
    if _url_has_loopback_host(url) and is_docker_environment():
        return (
            f"The webhook URL '{url}' points to localhost, which inside a Docker "
            "container is the container itself, not the host. Use the "
            "Docker host's LAN IP or a DNS name reachable from both this "
            "container and your Plex Media Server "
            "(e.g. http://192.168.1.50:9191/api/webhooks/incoming)."
        )
    return None


def _reconcile_live_gpu_workers(settings) -> None:
    """Sync the live WorkerPool with the current gpu_config.

    After gpu_config is persisted, rebuild the selected-GPU list and
    reconcile the running pool so that disabled GPUs are removed and
    newly enabled GPUs are added without requiring a restart.
    """
    try:
        from ._helpers import _ensure_gpu_cache
        from .api_jobs import _get_shared_worker_pool
        from .job_runner import _build_selected_gpus

        pool = _get_shared_worker_pool()
        if pool is None:
            return
        # Detect GPUs (slow the first time) before taking the lock, and use that list under it: detection never
        # runs while the lock is held. Then read gpu_config and resize under the lock, the same way the CPU count
        # is handled, so a concurrent save can't be undone by this one's stale config.
        detected_gpus = _ensure_gpu_cache()
        with settings.locked():
            pool.reconcile_gpu_workers(_build_selected_gpus(settings, detected=detected_gpus))
    except Exception:
        logger.warning(
            "Could not reconcile the live worker pool with the new GPU settings. "
            "The settings were saved, but you may need to restart the app for the GPU changes to fully "
            "take effect. Currently-running jobs are unaffected. "
            "See the traceback below for the underlying cause.",
            exc_info=True,
        )


def _reconcile_live_cpu_workers(settings) -> int:
    """Sync the live WorkerPool's CPU workers with the current cpu_threads.

    After cpu_threads is persisted, resize the running pool so the new
    count applies without a restart. Busy workers finish their current
    task before they retire.

    Returns:
        How many busy CPU workers are still due to retire; 0 when there is no pool yet or the resize failed.
    """
    try:
        from .api_jobs import _get_shared_worker_pool

        pool = _get_shared_worker_pool()
        if pool is None:
            return 0
        # Read the saved count and resize under the settings lock, which every save takes: no save can land between
        # the read and the resize, so the last hook to run leaves the pool at the last saved count. Only the pool's
        # own lock is taken inside it; nothing holding that lock reads settings.
        with settings.locked():
            return pool.reconcile_cpu_workers(settings.cpu_threads)["retiring"]
    except Exception:
        logger.warning(
            "Could not resize the live worker pool to the new CPU worker count. "
            "The setting was saved, but you may need to restart the app for it to take effect. "
            "Currently-running jobs are unaffected. "
            "See the traceback below for the underlying cause.",
            exc_info=True,
        )
        return 0


def _resize_text_detection_cpu_helpers() -> None:
    """Resize credit text detection's CPU helpers (one per CPU worker) to the saved CPU worker count.

    Called outside the settings lock: the helper pool reads the saved count itself, never while holding its own lock.
    """
    try:
        from ...markers.credits.textdet_helper import reconcile_textdet_cpu_helpers

        reconcile_textdet_cpu_helpers()
    except Exception:
        logger.warning(
            "Could not resize credit text detection's CPU helpers to the new CPU worker count. "
            "The setting was saved and applies to the next file; idle helpers stop on their own within 10 minutes. "
            "See the traceback below for the underlying cause.",
            exc_info=True,
        )


def _auto_pause_if_needed(settings) -> None:
    """Pause processing when all worker counts drop to zero."""
    if settings.processing_paused:
        return
    settings.pause_for_no_workers()
    logger.info("Processing auto-paused: no workers configured")
    try:
        from ..jobs import get_job_manager

        get_job_manager().emit_processing_paused_changed(True)
    except Exception:
        logger.debug("Could not emit pause event", exc_info=True)


_PER_SERVER_FIELDS = frozenset(
    {
        "plex_url",
        "plex_token",
        "plex_verify_ssl",
        "plex_config_folder",
        "selected_libraries",
        "path_mappings",
        "exclude_paths",
    }
)


def _route_legacy_plex_fields_into_media_servers(settings, updates: dict) -> tuple[dict, list[dict] | None]:
    """Pluck legacy Plex-flavoured fields out of ``updates`` and fold them into ``media_servers[0]``.

    The Setup Wizard and the legacy Settings page both POST flat
    ``plex_url`` / ``plex_token`` / ``selected_libraries`` /
    ``path_mappings`` / ``exclude_paths`` / ``plex_config_folder`` keys.
    The multi-server refactor stops persisting those at the top level and
    instead writes them into the first Plex entry of the ``media_servers``
    list — the single source of truth every reader already prefers.

    Returns a tuple of:

    1. A new ``updates`` dict with the per-server fields removed (so the
       caller can persist whatever's left as global settings).
    2. The new ``media_servers`` list to persist (or ``None`` if no
       per-server fields were touched).

    The caller is responsible for adding the returned ``media_servers``
    list back into ``updates`` when persisting.

    Behaviour:

    - The token field of value ``"****"`` (four asterisks) means
      "the user didn't change it" — the existing token is preserved.
    - When no Plex entry exists yet (fresh install, completing the
      Setup Wizard), a new entry is created with a UUID id matching
      the shape of every other server in ``media_servers`` (the legacy
      ``plex-default`` slug was retired by the v12 schema migration).
    - Per-library toggles in the existing ``media_servers[0].libraries``
      list are preserved when ``selected_libraries`` is updated; only
      the ``enabled`` flag is recomputed from the new selection.
    """
    touched = _PER_SERVER_FIELDS & updates.keys()
    if not touched:
        return updates, None

    # Pull the per-server fields out of updates so the caller doesn't
    # write them as global keys too (avoids dual state).
    payload = {k: updates[k] for k in touched}
    new_updates = {k: v for k, v in updates.items() if k not in touched}

    # Default frame_interval for any newly-synthesised / setdefault'd output
    # block. Prefer the about-to-be-persisted update (so a wizard save that
    # changes both plex_url and thumbnail_interval ends up with the new
    # interval everywhere), then the already-persisted global, then the
    # documented 10s default. Matches the read-side resolve_frame_interval
    # fallback chain so writes can never disagree with subsequent reads.
    default_interval = updates.get("thumbnail_interval") or settings.get("thumbnail_interval") or 10
    default_interval = (
        int(default_interval) if isinstance(default_interval, int) or str(default_interval).isdigit() else 10
    )

    media_servers = list(settings.get("media_servers") or [])
    plex_index = next(
        (i for i, e in enumerate(media_servers) if isinstance(e, dict) and (e.get("type") or "").lower() == "plex"),
        None,
    )
    if plex_index is None:
        # Fresh install: synthesise a new Plex entry. Match the shape
        # produced by upgrade.py::_legacy_plex_to_media_server so old
        # and new flow result in identical settings.json.
        plex_entry: dict = {
            "id": uuid.uuid4().hex,
            "type": "plex",
            "name": "Plex",
            "enabled": True,
            "url": "",
            "auth": {},
            "verify_ssl": True,
            "timeout": 60,
            "libraries": [],
            "path_mappings": [],
            "exclude_paths": [],
            "output": {"adapter": "plex_bundle", "plex_config_folder": "", "frame_interval": default_interval},
        }
        media_servers.append(plex_entry)
        plex_index = len(media_servers) - 1
    plex_entry = dict(media_servers[plex_index])  # shallow copy so we don't mutate input

    if "plex_url" in payload:
        plex_entry["url"] = str(payload["plex_url"] or "").strip()
    if "plex_verify_ssl" in payload:
        plex_entry["verify_ssl"] = bool(payload["plex_verify_ssl"])
    if "plex_token" in payload:
        token_val = payload["plex_token"]
        # The GET endpoint returns "****" as a placeholder; ignore that
        # so the user's existing token isn't wiped by re-saving the form.
        if token_val and token_val != "****":
            auth = dict(plex_entry.get("auth") or {})
            auth.setdefault("method", "token")
            auth["token"] = token_val
            plex_entry["auth"] = auth
    if "plex_config_folder" in payload:
        output = dict(plex_entry.get("output") or {})
        output.setdefault("adapter", "plex_bundle")
        output.setdefault("frame_interval", default_interval)
        output["plex_config_folder"] = str(payload["plex_config_folder"] or "").strip()
        plex_entry["output"] = output
    if "selected_libraries" in payload:
        new_selected = payload["selected_libraries"] or []
        if not isinstance(new_selected, list):
            new_selected = []
        new_selected_set = {str(x) for x in new_selected if x}
        existing_libs = list(plex_entry.get("libraries") or [])
        if existing_libs:
            # Re-flag existing entries; new ids that aren't in the cached
            # library list get appended as minimal stubs (a Refresh
            # Libraries call will fill in the names).
            updated: list[dict] = []
            seen_ids: set[str] = set()
            for lib in existing_libs:
                if not isinstance(lib, dict):
                    continue
                lib_id = str(lib.get("id") or lib.get("name") or "")
                seen_ids.add(lib_id)
                lib_copy = dict(lib)
                lib_copy["enabled"] = lib_id in new_selected_set
                updated.append(lib_copy)
            for lib_id in new_selected_set - seen_ids:
                updated.append({"id": lib_id, "name": lib_id, "remote_paths": [], "enabled": True})
            plex_entry["libraries"] = updated
        else:
            # No cached libraries yet — wizard provided the IDs only.
            plex_entry["libraries"] = [
                {"id": lib_id, "name": lib_id, "remote_paths": [], "enabled": True}
                for lib_id in sorted(new_selected_set)
            ]
    if "path_mappings" in payload:
        pm = payload["path_mappings"] or []
        plex_entry["path_mappings"] = list(pm) if isinstance(pm, list) else []
    if "exclude_paths" in payload:
        ep = payload["exclude_paths"] or []
        plex_entry["exclude_paths"] = list(ep) if isinstance(ep, list) else []

    media_servers[plex_index] = plex_entry
    return new_updates, media_servers


def _auto_resume_if_needed(settings) -> None:
    """Undo the zero-workers auto-pause once workers are available again.

    Any other pause (Pause all, quiet hours) is the user's and a settings save leaves it in place.
    """
    if not settings.processing_auto_paused:
        return
    from ..scheduler import is_now_in_any_quiet_window

    if is_now_in_any_quiet_window(settings.get("quiet_hours")):
        # Quiet hours take the pause over; the window's end resumes processing.
        settings.processing_paused = True
        logger.info("Workers available again, but the Pause schedule is active: processing stays paused until it ends")
        return
    settings.processing_paused = False
    logger.info("Processing auto-resumed: workers available")
    try:
        from ..jobs import get_job_manager
        from .job_runner import resume_running_and_drain_pending

        get_job_manager().emit_processing_paused_changed(False)
        resume_running_and_drain_pending()
    except Exception:
        logger.debug("Could not emit resume event", exc_info=True)


# ============================================================================
# Settings
# ============================================================================


@api.route("/settings")
@setup_or_auth_required
def get_settings():
    """Get all settings.

    Per-server Plex fields (URL, token, libraries, path mappings,
    exclude paths, config folder) are projected from ``media_servers[0]``
    when present so the legacy Settings UI keeps working. Legacy global
    keys remain as a fallback for very-old installs.
    """
    from ...config import derive_legacy_plex_view
    from ..settings_manager import get_settings_manager

    settings = get_settings_manager()
    plex_view = derive_legacy_plex_view(settings.get("media_servers") or [])

    def _from_view(view_key, fallback):
        val = plex_view.get(view_key)
        return val if val not in (None, "", []) else fallback

    return jsonify(
        {
            "plex_url": _from_view("plex_url", settings.plex_url or ""),
            "plex_token": "****" if (plex_view.get("plex_token") or settings.plex_token) else "",
            "plex_name": settings.plex_name or "",
            "plex_verify_ssl": plex_view.get("plex_verify_ssl", settings.plex_verify_ssl),
            "plex_config_folder": _from_view("plex_config_folder", settings.plex_config_folder or "/plex"),
            "selected_libraries": _from_view("selected_libraries", settings.selected_libraries),
            "media_path": settings.media_path or "",
            "plex_videos_path_mapping": settings.get("plex_videos_path_mapping", ""),
            "plex_local_videos_path_mapping": settings.get("plex_local_videos_path_mapping", ""),
            "path_mappings": _from_view("path_mappings", settings.get("path_mappings", [])),
            "exclude_paths": _from_view("exclude_paths", settings.get("exclude_paths", [])),
            "gpu_config": settings.gpu_config,
            "gpu_threads": settings.gpu_threads,
            "cpu_threads": settings.cpu_threads,
            "worker_groups": [{**group, **legacy_group_view(group)} for group in settings.worker_groups],
            "worker_groups_revision": settings.worker_groups_revision,
            # Library-scanning concurrency for full scans. 0 = Auto. Clamped
            # to [0, 256] so a manually-edited settings.json can't surface an
            # absurd value in the UI. See issue #243.
            "scan_workers": max(0, min(256, int(settings.get("scan_workers", 0) or 0))),
            "ffmpeg_threads": settings.get("ffmpeg_threads", 2),
            "thumbnail_interval": settings.thumbnail_interval,
            "thumbnail_quality": settings.thumbnail_quality,
            "tonemap_algorithm": settings.tonemap_algorithm,
            "log_level": settings.get("log_level", "INFO"),
            "log_rotation_size": settings.get("log_rotation_size", "10 MB"),
            "log_retention_count": settings.get("log_retention_count", 5),
            "job_history_days": settings.get("job_history_days", 30),
            "webhook_enabled": settings.get("webhook_enabled", True),
            "webhook_delay": settings.get("webhook_delay", 60),
            "webhook_retry_count": settings.get("webhook_retry_count", DEFAULT_RETRY_COUNT),
            "webhook_retry_delay": settings.get("webhook_retry_delay", 30),
            "webhook_secret": "****" if settings.get("webhook_secret") else "",
            "auto_requeue_on_restart": settings.get("auto_requeue_on_restart", True),
            "requeue_max_age_minutes": settings.get("requeue_max_age_minutes", 720),
            # Issue #285 — priority stamped on jobs the app creates for
            # itself (webhooks + Recently Added sweeps). Defaults to High
            # so newly-imported media overtakes a running full scan
            # without the user having to demote the scan by hand.
            "incoming_job_priority": parse_priority(settings.get("incoming_job_priority", PRIORITY_HIGH)),
            "loudness_nice_level": settings.get("loudness_nice_level", 10),
            # Every routing rule's switch (jobs.routing): as saved, else the rule's default.
            "routing_rules": routing.rule_states(settings.get("routing_rules")),
            # Files processed at once per folder (config.read_limits), as stored: the page shows a bad row to fix.
            "read_limits": settings.get("read_limits") or [],
            # backup retention (count + max-age days). 0 max_age_days
            # disables age-based pruning so existing installs keep behaving
            # exactly as before until the user opts in.
            "config_backup_keep": settings.get("config_backup_keep", 10),
            "config_backup_max_age_days": settings.get("config_backup_max_age_days", 0),
            # B0c — frame_reuse block. The Settings → Processing UI
            # populates its toggle/TTL/disk-cap inputs from this field;
            # without it here the panel shows defaults forever and
            # POST below silently drops user changes.
            "frame_reuse": settings.get("frame_reuse")
            or {"enabled": True, "ttl_minutes": 60, "max_cache_disk_mb": 2048},
            # Intro & Credits global detection settings; TheIntroDB api_key is masked (never
            # sent to the client in the clear — see markers.settings.mask_global).
            "markers": mask_global(settings.get("markers")),
        }
    )


_SAVE_SETTINGS_ALLOWED_FIELDS = (
    "plex_url",
    "plex_token",
    "plex_name",
    "plex_verify_ssl",
    "plex_config_folder",
    "selected_libraries",
    "media_path",
    "plex_videos_path_mapping",
    "plex_local_videos_path_mapping",
    "path_mappings",
    "exclude_paths",
    "gpu_config",
    "gpu_threads",
    "cpu_threads",
    "scan_workers",
    "ffmpeg_threads",
    "thumbnail_interval",
    "thumbnail_quality",
    "tonemap_algorithm",
    "log_level",
    "log_rotation_size",
    "log_retention_count",
    "job_history_days",
    "webhook_enabled",
    "webhook_delay",
    "webhook_retry_count",
    "webhook_retry_delay",
    "webhook_secret",
    "auto_requeue_on_restart",
    "requeue_max_age_minutes",
    "incoming_job_priority",
    "loudness_nice_level",
    "routing_rules",
    "read_limits",
    "frame_reuse",
    "config_backup_keep",
    "config_backup_max_age_days",
    "markers",
)


def _json_object() -> dict:
    """Return the request's JSON body, or ``{}`` when it is empty or not an object (e.g. a list)."""
    data = request.get_json()
    return data if isinstance(data, dict) else {}


_SAVE_SETTINGS_INT_RANGES = {
    "thumbnail_interval": (1, 60),
    "thumbnail_quality": (1, 10),
    "ffmpeg_threads": (0, 32),
    "loudness_nice_level": (0, 19),
}
_VALID_LOG_LEVELS = ("DEBUG", "INFO", "WARNING", "ERROR", "CRITICAL")

_SAVE_SETTINGS_INT_FIELDS = (
    "cpu_threads",
    "scan_workers",
    "gpu_threads",
    "ffmpeg_threads",
    "thumbnail_interval",
    "thumbnail_quality",
    "log_retention_count",
    "job_history_days",
    "webhook_delay",
    "webhook_retry_count",
    "webhook_retry_delay",
    "requeue_max_age_minutes",
    "loudness_nice_level",
    "config_backup_keep",
    "config_backup_max_age_days",
)

_SAVE_SETTINGS_BOOL_FIELDS = ("plex_verify_ssl", "webhook_enabled", "auto_requeue_on_restart")


def _merge_sources_update(stored: list[dict], posted: list) -> list:
    """Posted source entries over the stored ones, matched by id.

    A list naming every stored source sets their order (the Settings page sends them all); a shorter list updates the
    named sources where they are. A list with an entry that isn't an object, or naming a source twice, is left for
    ``validate_global`` to reject (merged by id, the second entry would silently win).
    """
    if not all(isinstance(entry, dict) for entry in posted):
        return posted
    stored_by_id = {entry.get("id"): entry for entry in stored}
    posted_by_id = {entry.get("id"): entry for entry in posted}
    if len(posted_by_id) != len(posted):
        return posted
    if set(stored_by_id) <= set(posted_by_id):
        return [{**stored_by_id.get(entry.get("id"), {}), **entry} for entry in posted]
    merged = [{**entry, **posted_by_id.get(entry.get("id"), {})} for entry in stored]
    return merged + [entry for entry in posted if entry.get("id") not in stored_by_id]


def _merge_global_markers_update(stored: object, posted: object) -> object:
    """Deep-merge a posted global ``markers`` block over the stored one, like the per-server block on PUT.

    Without it a partial save (``{"credits_window": {"tv_s": 600}}``) resets detection, locks and the sources (their order
    and switches) to the defaults, which also changes the detection fingerprint, so files are decided again.

    Args:
        stored: The stored block normalised by ``validate_global``, or None when there's none (or it's invalid).
        posted: The posted block.

    Returns:
        The merged block, or ``posted`` unchanged when either side isn't an object (validation handles it).
    """
    if not isinstance(posted, dict) or not isinstance(stored, dict):
        return posted
    merged = {**stored, **posted}
    if isinstance(stored.get("detect"), dict) and isinstance(posted.get("detect"), dict):
        merged["detect"] = {**stored["detect"], **posted["detect"]}
    if isinstance(stored.get("credits_window"), dict) and isinstance(posted.get("credits_window"), dict):
        merged["credits_window"] = {**stored["credits_window"], **posted["credits_window"]}
    if isinstance(stored.get("sources"), list) and isinstance(posted.get("sources"), list):
        merged["sources"] = _merge_sources_update(stored["sources"], posted["sources"])
    return merged


def _validate_and_coerce_settings_updates(
    data: dict, existing_markers: object = None, existing_routing_rules: object = None
) -> tuple[dict | None, tuple | None]:
    """Filter, validate, and coerce an incoming settings POST payload.

    Args:
        data: The raw POST body.
        existing_markers: The currently-stored ``markers`` block, needed to resolve a masked
            TheIntroDB ``api_key`` (``****``) back to the real key. Passed in by the caller
            rather than read here so this function stays pure (no settings.json access).
        existing_routing_rules: The stored ``routing_rules``, which a post naming only some rules is
            merged over.

    Returns:
        ``(updates, error_response)``. Exactly one is non-None:
        - ``(updates, None)`` on success — ``updates`` is the cleaned dict ready to
          hand to ``settings.update()``. May be ``{}`` if the caller posted only
          unknown keys.
        - ``(None, (jsonify, status))`` on validation failure — bubble up to the
          route as ``return *error_response``.

    Validation covers: allow-listing, frame_reuse shape, typed-int coercion,
    typed-bool rejection, masked-secret sentinel handling, gpu_config
    sanitisation, the Intro & Credits ``markers`` block, and the ``routing_rules`` switches.
    """
    updates = {k: v for k, v in data.items() if k in _SAVE_SETTINGS_ALLOWED_FIELDS}

    # Validate frame_reuse shape — the UI sends a dict with three keys.
    # Reject malformed payloads early so we don't poison settings.json
    # with garbage that the cache reader will then fail to parse.
    if "frame_reuse" in updates:
        fr = updates["frame_reuse"]
        if not isinstance(fr, dict):
            return None, (jsonify({"error": "frame_reuse must be an object"}), 400)
        try:
            updates["frame_reuse"] = {
                "enabled": bool(fr.get("enabled", True)),
                "ttl_minutes": max(1, int(fr.get("ttl_minutes", 60) or 60)),
                "max_cache_disk_mb": max(64, int(fr.get("max_cache_disk_mb", 2048) or 2048)),
            }
        except (TypeError, ValueError):
            return None, (jsonify({"error": "frame_reuse ttl_minutes and max_cache_disk_mb must be integers"}), 400)

    # Validate the Intro & Credits global block. ``validate_global`` needs the currently-stored
    # block to resolve a masked TheIntroDB api_key (``****``) back to the real key on save.
    if "markers" in updates:
        from ...markers.settings import validate_global

        # Merged over the stored block as readers see it: a stored block that doesn't validate reads as the defaults.
        stored_block, _stored_err = validate_global(existing_markers, existing_markers)
        if stored_block is None and isinstance(existing_markers, dict):
            # As ``load_global`` does: a bad stored window reads as Automatic on its own, so a partial post can't
            # reset the sources and switches beside it to the defaults.
            stored_block, _stored_err = validate_global({**existing_markers, "credits_window": None}, existing_markers)
        merged = _merge_global_markers_update(stored_block, updates["markers"])
        block, err = validate_global(merged, existing_markers)
        if err:
            return None, (jsonify({"error": err}), 400)
        updates["markers"] = block

    # Coerce/reject typed-int fields so a malformed POST can't poison
    # settings.json with a string (e.g. ``cpu_threads: "notanumber"``)
    # that later crashes ``load_config``'s ``int()`` calls.
    for field in _SAVE_SETTINGS_INT_FIELDS:
        if field in updates:
            try:
                updates[field] = int(updates[field])
            except (TypeError, ValueError):
                return None, (jsonify({"error": f"{field} must be an integer"}), 400)

    # load_config rejects a CPU count above MAX_CPU_THREADS, so saving one would stop every later job from starting.
    if "cpu_threads" in updates and not 0 <= updates["cpu_threads"] <= MAX_CPU_THREADS:
        return None, (
            jsonify({"error": f"cpu_threads must be between 0 and {MAX_CPU_THREADS} (got {updates['cpu_threads']})"}),
            400,
        )

    # Same bounds as config/validation.py: a value outside them is saved but then stops every later job from starting.
    for field, (low, high) in _SAVE_SETTINGS_INT_RANGES.items():
        if field in updates and not low <= updates[field] <= high:
            return None, (jsonify({"error": f"{field} must be between {low} and {high} (got {updates[field]})"}), 400)

    if "tonemap_algorithm" in updates and updates["tonemap_algorithm"] not in VALID_TONEMAP_ALGORITHMS:
        return None, (
            jsonify({"error": f"tonemap_algorithm must be one of {', '.join(VALID_TONEMAP_ALGORITHMS)}"}),
            400,
        )

    if "log_level" in updates:
        level = updates["log_level"]
        if not isinstance(level, str) or level.upper() not in _VALID_LOG_LEVELS:
            return None, (jsonify({"error": f"log_level must be one of {', '.join(_VALID_LOG_LEVELS)}"}), 400)
        updates["log_level"] = level.upper()

    # Issue #285 — priority for webhook / Recently Added jobs. Accepts
    # either the label the UI sends ("high") or the raw int, and is
    # normalised to an int so downstream readers never have to branch.
    # Rejected rather than coerced when unrecognised: silently saving
    # Normal for a typo'd value would leave the user believing their
    # webhooks jump the queue when they don't. ``isinstance(raw, bool)``
    # is excluded explicitly — ``True in {1: ...}`` is True in Python,
    # so a stray JSON ``true`` would otherwise validate as High.
    if "incoming_job_priority" in updates:
        raw = updates["incoming_job_priority"]
        valid_int = isinstance(raw, int) and not isinstance(raw, bool) and raw in PRIORITY_LABELS
        valid_label = isinstance(raw, str) and raw.lower() in PRIORITY_FROM_LABEL
        if not (valid_int or valid_label):
            return None, (
                jsonify({"error": "incoming_job_priority must be one of: high, normal, low (or 1, 2, 3)"}),
                400,
            )
        updates["incoming_job_priority"] = parse_priority(raw)

    # Library-scanning concurrency. 0 = Auto; an explicit value is bounded
    # to [1, 256]. Reject out-of-range rather than silently clamping so Save
    # shows the user what they get.
    if "scan_workers" in updates:
        value = updates["scan_workers"]
        if value < 0 or value > 256:
            return None, (
                jsonify({"error": "scan_workers must be between 0 (Auto) and 256"}),
                400,
            )

    for field in _SAVE_SETTINGS_BOOL_FIELDS:
        if field in updates and not isinstance(updates[field], bool):
            return None, (jsonify({"error": f"{field} must be a boolean"}), 400)

    # Routing rules (jobs.routing): rule id -> true/false, for the rules the app has. Stored for every rule, so the
    # file says what each switch is; a rule added later takes its default until saved.
    if "routing_rules" in updates:
        posted = updates["routing_rules"]
        if not isinstance(posted, dict):
            return None, (
                jsonify({"error": "Couldn't save routing_rules: it must be an object of rule id to true or false"}),
                400,
            )
        stored = routing.rule_states(existing_routing_rules)
        unknown = sorted(str(rule) for rule in posted if rule not in stored)
        if unknown:
            known = ", ".join(stored) or "none"
            return None, (
                jsonify({"error": f"Couldn't save routing_rules: there is no rule {unknown[0]!r} (rules: {known})"}),
                400,
            )
        not_bool = sorted(rule for rule, enabled in posted.items() if not isinstance(enabled, bool))
        if not_bool:
            return None, (
                jsonify({"error": f"Couldn't save routing_rules: {not_bool[0]!r} must be true or false"}),
                400,
            )
        updates["routing_rules"] = {**stored, **posted}

    if "read_limits" in updates:
        from ...config.read_limits import validate_read_limits

        try:
            updates["read_limits"] = validate_read_limits(updates["read_limits"])
        except ValueError as exc:
            return None, (jsonify({"error": f"Couldn't save the folder limits: {exc}"}), 400)

    # GET masks ``webhook_secret`` to "****". If a UI/script reads the
    # current settings and POSTs them back wholesale (a common pattern
    # when only one field actually changed), an unchanged "****" value
    # would otherwise be saved as the literal new secret — silently
    # locking the user out and turning the masked sentinel into a valid
    # auth token. Treat the masked sentinel (and an empty string) as
    # "no change requested" so the existing secret survives the round
    # trip.
    if "webhook_secret" in updates:
        candidate = str(updates["webhook_secret"] or "").strip()
        if not candidate or candidate == "****":
            del updates["webhook_secret"]

    # Sanitize gpu_config: must be a list of dicts with a device key.
    # Normalize: workers <= 0 forces enabled=false (contradictory state).
    if "gpu_config" in updates:
        raw = updates["gpu_config"]
        if not isinstance(raw, list):
            return None, (jsonify({"error": "gpu_config must be a list"}), 400)
        cleaned = []
        for entry in raw:
            if not isinstance(entry, dict) or not entry.get("device"):
                continue
            if entry.get("enabled") and (entry.get("workers") or 0) <= 0:
                entry["enabled"] = False
                entry["workers"] = 0
            cleaned.append(entry)
        updates["gpu_config"] = cleaned

    return updates, None


def _reregister_plex_webhooks_after_secret_rotation(settings) -> list[str]:
    """Re-register each Plex server's direct webhook that is still on plex.tv, so Plex picks up the new token.

    Rotating ``webhook_secret`` invalidates the ``?token=`` query embedded in
    every previously-registered Plex webhook URL. Without re-registering, Plex
    Media Server keeps posting with the stale token and we silently start
    rejecting all of its events.

    A saved ``webhook_public_url`` outlives Unregister (it pre-fills the user's
    host on the server card), so only a webhook plex.tv still lists is
    re-registered: one the user removed stays removed (#438).

    Best-effort per server — one failed registration shouldn't block the
    others or the save itself. Each failure logs a traceback so the operator
    can re-register manually from Servers → Edit → Webhook & Scanner.

    Returns:
        The names of the servers whose webhook was re-registered.
    """
    reregistered: list[str] = []
    try:
        from .. import plex_webhook_registration as pwh
        from .api_plex_webhook import _plex_webhook_auth_token

        for entry in settings.get("media_servers") or []:
            if not isinstance(entry, dict) or (entry.get("type") or "").lower() != "plex":
                continue
            token = (entry.get("auth") or {}).get("token") or entry.get("token") or ""
            token = str(token).strip()
            public_url = ((entry.get("output") or {}).get("webhook_public_url") or "").strip()
            if not token or not public_url:
                continue
            new_auth = _plex_webhook_auth_token()
            if not new_auth:
                continue
            name = entry.get("name") or entry.get("id")
            try:
                # list_webhooks, not is_registered: that one reads a plex.tv failure as "not registered", which
                # would skip the warning below and leave Plex posting with the old token.
                target = pwh._base_url(public_url)
                if not any(pwh._base_url(url) == target for url in pwh.list_webhooks(token)):
                    logger.info("Plex webhook for {!r} isn't registered on plex.tv; leaving it unregistered", name)
                    continue
                # No ``server_id=`` kwarg — the per-server path already
                # encodes it; appending it as a query would land a
                # redundant ``&server_id=`` on the URL plex.tv stores.
                pwh.register(token, public_url, auth_token=new_auth)
                reregistered.append(str(name))
                logger.info("Plex webhook re-registered for {!r} after secret rotation", name)
            except Exception:
                logger.warning(
                    "Could not re-register Plex webhook for {!r} after secret rotation. "
                    "Plex will keep posting with the old token until you re-register from "
                    "Servers → Edit → Webhook & Scanner.",
                    name,
                    exc_info=True,
                )
    except Exception:
        logger.warning(
            "Webhook secret rotation re-registration failed unexpectedly.",
            exc_info=True,
        )
    return reregistered


def _apply_post_save_hooks(settings, updates: dict, incoming_field_keys: set[str]) -> dict:
    """Run side-effects that fire after settings.update() persists the change.

    Hooks (in apply order):

    1. **Worker reconciliation** — if ``gpu_config`` or ``cpu_threads``
       changed, scale the live worker pool to match. A ``cpu_threads`` save
       reports how many busy CPU workers will stop after their current file,
       and resizes credit text detection's CPU helpers (one per CPU worker).
    2. **Worker-count gate** — if total processing threads dropped to zero,
       auto-pause; if they rose above zero while that auto-pause holds,
       auto-resume. Any other pause is left alone. Reports the warning for
       the response.
    3. **Library cache bust** — if any Plex connection field changed (URL,
       token, verify_ssl), invalidate the cached library list. Uses
       ``incoming_field_keys`` rather than ``updates`` so the hook still
       fires when those fields get re-routed into ``media_servers[0]``.
    4. **Webhook secret rotation** — if ``webhook_secret`` changed, re-
       register each Plex server's direct webhook still on plex.tv so PMS
       picks up the new token (otherwise it keeps posting with the stale
       token), and report which servers were re-registered.
    5. **Logging reconfiguration** — if any log_* field changed, rebuild
       the loguru handlers with the new level/rotation/retention.
    6. **Thumbnail interval propagation** — if ``thumbnail_interval`` changed,
       update ``frame_interval`` in every server's ``output`` config so the
       BIF writer, Jellyfin trickplay registration, Emby sidecar naming, and
       BIF viewer all use the new value immediately.

    Returns:
        Extra fields for the JSON response: ``warning`` when no workers are
        configured, ``cpu_workers_retiring`` when ``cpu_threads`` was saved,
        and ``plex_webhooks_reregistered`` (server names) after a secret rotation.
    """
    response_fields: dict = {}
    grouped = isinstance(settings.get("worker_groups"), list)
    if grouped and {"worker_groups", "gpu_config"} & updates.keys():
        from .api_worker_groups import reconcile_group_settings

        error = reconcile_group_settings(settings)
        if error:
            response_fields["warning"] = error
    if grouped and "cpu_threads" in incoming_field_keys:
        from .api_jobs import _get_shared_worker_pool
        from .api_worker_groups import live_member_rows

        pool = _get_shared_worker_pool()
        response_fields["cpu_workers_retiring"] = sum(
            row.get("finishing", 0) for row in live_member_rows(pool).values() if row.get("resource") == "cpu"
        )
    if not grouped and "gpu_config" in updates:
        _reconcile_live_gpu_workers(settings)
    if not grouped and "cpu_threads" in updates:
        response_fields["cpu_workers_retiring"] = _reconcile_live_cpu_workers(settings)
        _resize_text_detection_cpu_helpers()

    ok, thread_warning = validate_processing_thread_totals(settings.get_all())
    if grouped and not ok:
        thread_warning = "No workers are enabled. Jobs will wait until you enable a worker group."
    if not ok and not grouped:
        logger.warning(
            "Worker count check: {}. "
            "Processing has been auto-paused so no new jobs run until you increase a worker count. "
            "Open Settings → Workers and set GPU and/or CPU workers > 0, then save.",
            thread_warning,
        )
        _auto_pause_if_needed(settings)
    elif not grouped and settings.processing_paused:
        _auto_resume_if_needed(settings)

    # Invalidate the Plex library cache when connection details change so
    # the next libraries request fetches fresh data. Use the pre-routing
    # field keys so the hook still fires when plex_url / plex_token /
    # plex_verify_ssl get re-routed into media_servers[0].
    plex_fields = {"plex_url", "plex_token", "plex_verify_ssl"}
    if plex_fields & incoming_field_keys:
        from .api_libraries import clear_library_cache

        clear_library_cache()

    if "webhook_secret" in updates:
        reregistered = _reregister_plex_webhooks_after_secret_rotation(settings)
        if reregistered:
            response_fields["plex_webhooks_reregistered"] = reregistered

    log_fields = {"log_level", "log_rotation_size", "log_retention_count"}
    if log_fields & updates.keys():
        from ...logging_config import setup_logging

        setup_logging(
            log_level=settings.get("log_level", "INFO"),
            rotation=settings.get("log_rotation_size", "10 MB"),
            retention=settings.get("log_retention_count", 5),
        )

    # Propagate thumbnail_interval into every server's output.frame_interval.
    if "thumbnail_interval" in updates:
        new_interval = int(updates["thumbnail_interval"])
        media_servers = settings.get("media_servers") or []
        updated_servers = []
        changed = False
        for entry in media_servers:
            if not isinstance(entry, dict):
                updated_servers.append(entry)
                continue
            output = dict(entry.get("output") or {})
            if output.get("frame_interval") != new_interval:
                output["frame_interval"] = new_interval
                entry = dict(entry)
                entry["output"] = output
                changed = True
            updated_servers.append(entry)
        if changed:
            settings.update({"media_servers": updated_servers})
            logger.debug(
                "Propagated thumbnail_interval={} to all server output configs",
                new_interval,
            )

    if thread_warning:
        response_fields["warning"] = thread_warning
    return response_fields


def _translate_legacy_worker_updates(settings, updates: dict) -> dict:
    """Map unambiguous old count controls to the authoritative groups.

    Hardware tuning is merged independently. Multiple groups on the same resource
    require the group endpoint rather than silently changing an arbitrary group.
    Caller holds the settings lock through persistence.
    """
    from ...job_kinds import CPU_ONLY_KINDS, JOB_KINDS
    from ...worker_groups import validate_worker_groups

    if not isinstance(settings.get("worker_groups"), list):
        return updates
    updates = dict(updates)
    groups = settings.worker_groups
    changed = False

    def change_count(resource: str, count: int | None, device: str | None = None, enabled: bool | None = None) -> None:
        nonlocal changed
        matches = [
            (g, m)
            for g in groups
            for m in g["members"]
            if m["resource"] == resource and not m.get("node") and (device is None or m["device"] == device)
        ]
        if len(matches) > 1:
            raise ValueError("Several worker groups use this resource. Adjust the named group under Workers.")
        if not matches:
            if count in (None, 0) and not enabled:
                return
            if resource == "gpu" and not device:
                raise ValueError("Choose a GPU device in a worker group before setting its count")
            member: dict[str, Any] = {
                "id": "m1",
                "resource": resource,
                "device": device,
                "count": max(1, count or 1),
                "job_types": [kind for kind in JOB_KINDS if resource == "cpu" or kind not in CPU_ONLY_KINDS],
            }
            group: dict[str, Any] = {
                "id": str(uuid.uuid4()),
                "name": "CPU workers" if resource == "cpu" else "GPU workers",
                "enabled": True,
                "availability": {"mode": "always", "windows": []},
                "members": [member],
            }
            groups.append(group)
        else:
            group, member = matches[0]
        shared = len(group["members"]) > 1
        if count is not None:
            if type(count) is not int or count < 0:
                raise ValueError("Worker counts must be nonnegative integers")
            if shared and (count == 0 or not group["enabled"]):
                raise ValueError("This device shares a group with others. Remove it under Workers to use zero.")
            if not shared:
                group["enabled"] = count > 0
            if count > 0:
                member["count"] = count
        if enabled is not None:
            if not isinstance(enabled, bool):
                raise ValueError("Worker enabled must be true or false")
            if shared and enabled != group["enabled"]:
                raise ValueError("This device shares a group with others. Change the group under Workers.")
            if not shared:
                group["enabled"] = enabled and count != 0
        changed = True

    if "cpu_threads" in updates:
        change_count("cpu", updates.pop("cpu_threads"))
    if "gpu_threads" in updates:
        change_count("gpu", updates.pop("gpu_threads"))
    if "gpu_config" in updates:
        tuning = {entry["device"]: dict(entry) for entry in settings.gpu_config if entry.get("device")}
        for entry in updates["gpu_config"]:
            if "workers" in entry or "enabled" in entry:
                change_count("gpu", entry.get("workers"), entry["device"], entry.get("enabled"))
            if "ffmpeg_threads" in entry and (
                type(entry["ffmpeg_threads"]) is not int or not 0 <= entry["ffmpeg_threads"] <= 32
            ):
                raise ValueError("GPU FFmpeg threads must be between 0 and 32")
            tuning.setdefault(entry["device"], {"device": entry["device"]}).update(
                {key: value for key, value in entry.items() if key not in {"workers", "enabled"}}
            )
        updates["gpu_config"] = list(tuning.values())
    if changed:
        clean = validate_worker_groups(groups)
        if clean != settings.worker_groups:
            updates["worker_groups"] = clean
            updates["worker_groups_revision"] = settings.worker_groups_revision + 1
    return updates


@api.route("/settings", methods=["POST"])
@setup_or_auth_required
def save_settings():
    """Save settings."""
    from ..settings_manager import get_settings_manager

    settings = get_settings_manager()
    data = _json_object()

    updates, error_response = _validate_and_coerce_settings_updates(
        data, settings.get("markers"), settings.get("routing_rules")
    )
    if error_response is not None:
        body, status = error_response
        return body, status
    # The secret field keeps its text after a save, so every later auto-save resends it: only a new value rotates.
    if "webhook_secret" in updates and updates["webhook_secret"] == settings.get("webhook_secret"):
        del updates["webhook_secret"]

    # Route Plex-flavoured legacy fields into media_servers[0] instead of
    # writing them as top-level keys. Readers already prefer the
    # per-server view; this is the write half of the same flip.
    # Capture which fields the *caller* tried to update before we strip
    # them, so the post-save hooks (cache invalidation, webhook re-register)
    # still fire even though the keys ended up nested under media_servers.
    incoming_field_keys = set(updates.keys())
    updates, new_media_servers = _route_legacy_plex_fields_into_media_servers(settings, updates)
    if new_media_servers is not None:
        updates["media_servers"] = new_media_servers

    result = {"success": True}
    if updates:
        with settings.locked():
            try:
                updates = _translate_legacy_worker_updates(settings, updates)
            except ValueError as exc:
                return jsonify({"error": str(exc)}), 400
            settings.update(updates)
        logger.info("Settings updated: {}", list(updates.keys()))
        result.update(_apply_post_save_hooks(settings, updates, incoming_field_keys))
    return jsonify(result)


@api.route("/settings/log-level", methods=["PUT"])
@api_token_required
def update_log_level():
    """Hot-reload log level at runtime."""
    from ...logging_config import setup_logging
    from ..settings_manager import get_settings_manager

    data = _json_object()
    raw_level = data.get("log_level")
    if raw_level is not None and not isinstance(raw_level, str):
        return jsonify({"error": "log_level must be a string"}), 400
    level = (raw_level or "INFO").upper()

    if level not in _VALID_LOG_LEVELS:
        return jsonify({"error": f"Invalid log level. Must be one of {list(_VALID_LOG_LEVELS)}"}), 400

    sm = get_settings_manager()
    sm.set("log_level", level)

    rotation = sm.get("log_rotation_size", "10 MB")
    retention = sm.get("log_retention_count", 5)
    setup_logging(log_level=level, rotation=rotation, retention=retention)
    logger.info("Log level changed to {}", level)

    return jsonify({"success": True, "log_level": level})


@api.route("/settings/validate-local-path", methods=["POST"])
@setup_or_auth_required
def validate_local_path():
    """Check whether a single local path exists and is readable.

    Used for inline validation of the 'Path in this app' field in
    path mapping rows.  Only the local_prefix is validated because
    it is the only path the app can verify on disk.

    Request JSON: ``{"path": "/mnt/data"}``

    Returns JSON:
        ``{"exists": bool, "readable": bool, "error": str|null}``

    """
    data = _json_object()
    raw_path = (data.get("path") or "").strip()
    if not raw_path:
        return jsonify({"exists": False, "readable": False, "error": None})
    if "\x00" in raw_path:
        return jsonify({"exists": False, "readable": False, "error": "Invalid path"})

    resolved = _safe_resolve_within(raw_path, MEDIA_ROOT)
    if resolved is None:
        return jsonify(
            {
                "exists": False,
                "readable": False,
                "error": PATH_OUTSIDE_MEDIA_ROOT,
            }
        )
    if not os.path.exists(resolved):
        return jsonify({"exists": False, "readable": False, "error": None})
    if not os.path.isdir(resolved):
        return jsonify(
            {
                "exists": True,
                "readable": False,
                "error": "Path exists but is not a directory",
            }
        )
    if not os.access(resolved, os.R_OK):
        return jsonify(
            {
                "exists": True,
                "readable": False,
                "error": "Directory exists but is not readable",
            }
        )
    return jsonify({"exists": True, "readable": True, "error": None})


@api.route("/setup/preview-file-path", methods=["POST"])
@setup_or_auth_required
def preview_file_path():
    """Resolve one sample media path using draft mappings without opening or processing it."""
    from ...config.paths import path_to_canonical_local

    data = request.get_json(silent=True)
    if not isinstance(data, dict):
        return jsonify({"error": "Provide a file path and mapping rows."}), 400
    raw = data.get("path")
    rows = data.get("path_mappings", [])
    if not isinstance(raw, str) or not raw.strip() or len(raw) > 4096 or "\x00" in raw:
        return jsonify({"error": "Enter a valid absolute media file path."}), 400
    if not isinstance(rows, list) or len(rows) > 100:
        return jsonify({"error": "Path mappings must be a list of at most 100 rows."}), 400
    mappings = []
    for row in rows:
        if not isinstance(row, dict):
            return jsonify({"error": "Each mapping must be an object."}), 400
        remote = row.get("remote_prefix") or row.get("plex_prefix") or ""
        local = row.get("local_prefix", "")
        aliases = row.get("webhook_prefixes", [])
        if not isinstance(aliases, list) or len(aliases) > 100:
            return jsonify({"error": "Webhook prefixes must be a list."}), 400
        values = [remote, local, *aliases]
        if any(not isinstance(value, str) or len(value) > 4096 or "\x00" in value for value in values):
            return jsonify({"error": "Mapping paths must be valid text."}), 400
        if not remote and not local and not aliases:
            continue
        if not remote.strip() or not os.path.isabs(local):
            return jsonify({"error": "Each mapping needs a server prefix and an absolute local folder."}), 400
        if any(".." in value.replace("\\", "/").split("/") for value in values):
            return jsonify({"error": "Use absolute paths without parent-directory segments."}), 400
        mappings.append({"remote_prefix": remote.strip(), "local_prefix": local.strip(), "webhook_prefixes": aliases})
    path = raw.strip().replace("\\", "/")
    if not (path.startswith("/") or (len(path) >= 3 and path[0].isalpha() and path[1:3] == ":/")):
        return jsonify({"error": "Enter an absolute path reported by your media server or webhook."}), 400
    if ".." in path.split("/"):
        return jsonify({"error": "Use a file path without parent-directory segments."}), 400
    mapped = path_to_canonical_local(path, mappings)
    if not os.path.isabs(mapped):
        return jsonify({"error": "The resulting path must be absolute inside this container. Check the mapping."}), 400
    resolved = _safe_resolve_within(mapped, MEDIA_ROOT)
    if resolved is None:
        return jsonify({"error": PATH_OUTSIDE_MEDIA_ROOT}), 400
    try:
        exists = os.path.exists(resolved)
        is_file = os.path.isfile(resolved)
        readable = is_file and os.access(resolved, os.R_OK)
    except OSError:
        return jsonify({"error": "This container could not check the resulting path."}), 400
    return jsonify(
        {
            "input_path": path,
            "local_path": mapped,
            "mapping_applied": mapped != path,
            "exists": exists,
            "is_file": is_file,
            "readable": readable,
        }
    )


@api.route("/settings/validate-plex-config-folder", methods=["POST"])
@setup_or_auth_required
def validate_plex_config_folder():
    """Inline check that a path looks like a real Plex config folder.

    Used by the Servers > Edit Plex > General tab to give the user a confident
    "yes this is the right folder" message, instead of just "directory exists".
    Mirrors the structural checks in /setup/validate-paths but returns a tight,
    boolean-friendly shape suitable for live form validation.

    Request JSON: ``{"path": "/plex"}``

    Returns JSON:
        ``{"exists": bool, "valid_plex_structure": bool, "shard_count": int,
           "writable": bool, "detail": str, "error": str|null}``
    """
    data = _json_object()
    raw_path = (data.get("path") or "").strip()
    if not raw_path:
        return jsonify(
            {
                "exists": False,
                "valid_plex_structure": False,
                "shard_count": 0,
                "writable": False,
                "detail": "",
                "error": None,
            }
        )
    if "\x00" in raw_path:
        return jsonify(
            {
                "exists": False,
                "valid_plex_structure": False,
                "shard_count": 0,
                "writable": False,
                "detail": "",
                "error": "Invalid path",
            }
        )

    resolved = _safe_resolve_within(raw_path, PLEX_DATA_ROOT)
    if resolved is None:
        # Path is outside PLEX_DATA_ROOT (defaults to /plex). The previous
        # message ("Path is outside the allowed Plex data root") was
        # confusing — users on /setup don't know what the "allowed root"
        # is or how to fix it. Disambiguate based on whether the typed
        # path actually exists on disk so we can suggest the right Docker
        # bind, and tell them they need to mount the folder at /plex.
        canonical_root = os.path.realpath(PLEX_DATA_ROOT)
        try:
            probe_resolved = os.path.realpath(os.path.normpath(raw_path))
            exists_outside_root = os.path.isdir(probe_resolved)
        except OSError:
            exists_outside_root = False
        if exists_outside_root:
            msg = (
                f"Folder found at {raw_path}, but this app can only write to "
                f"{canonical_root} from inside the container. Mount your Plex "
                f"config folder there with: -v {raw_path}:{canonical_root}, "
                f"then enter {canonical_root} here."
            )
        else:
            msg = (
                f"Path must be inside {canonical_root} (the container's Plex config "
                f"mount). Mount your host Plex config folder there with "
                f"-v /your/host/path:{canonical_root}, then enter {canonical_root} here."
            )
        return jsonify(
            {
                "exists": exists_outside_root,
                "valid_plex_structure": False,
                "shard_count": 0,
                "writable": False,
                "detail": "",
                "error": msg,
            }
        )
    if not os.path.exists(resolved):
        return jsonify(
            {
                "exists": False,
                "valid_plex_structure": False,
                "shard_count": 0,
                "writable": False,
                "detail": "",
                "error": "Folder not found",
            }
        )

    media_path = os.path.join(resolved, "Media")
    localhost_path = os.path.join(media_path, "localhost")

    if not os.path.exists(media_path):
        return jsonify(
            {
                "exists": True,
                "valid_plex_structure": False,
                "shard_count": 0,
                "writable": os.access(resolved, os.W_OK),
                "detail": "",
                "error": "No Media folder inside it. Is this the Plex config folder?",
            }
        )
    if not os.path.exists(localhost_path):
        return jsonify(
            {
                "exists": True,
                "valid_plex_structure": False,
                "shard_count": 0,
                "writable": os.access(resolved, os.W_OK),
                "detail": "",
                "error": "No Media/localhost folder inside it. Is this the Plex config folder?",
            }
        )

    try:
        contents = os.listdir(localhost_path)
        shard_count = sum(1 for d in contents if len(d) == 1 and d in "0123456789abcdef")
    except OSError as exc:
        logger.warning(
            "validate-plex-config-folder: could not enumerate {} ({}: {})",
            localhost_path,
            type(exc).__name__,
            exc,
        )
        shard_count = 0

    writable = os.access(resolved, os.W_OK)
    if not writable:
        return jsonify(
            {
                "exists": True,
                "valid_plex_structure": True,
                "shard_count": shard_count,
                "writable": False,
                "detail": "",
                "error": "This app can't write to that folder. Check PUID and PGID, and that it isn't mounted :ro.",
            }
        )

    if shard_count >= 10:
        detail = f"valid Plex structure ({shard_count} of 16 hash folders under Media/localhost)"
    elif shard_count > 0:
        detail = f"Plex structure looks new: only {shard_count} of 16 hash folders so far. The rest appear as previews are made."
    else:
        detail = "Media/localhost exists but has no hash folders yet. They appear as previews are made."

    return jsonify(
        {
            "exists": True,
            "valid_plex_structure": True,
            "shard_count": shard_count,
            "writable": True,
            "detail": detail,
            "error": None,
        }
    )


@api.route("/settings/validate-jellyfin-config-folder", methods=["POST"])
@setup_or_auth_required
def validate_jellyfin_config_folder():
    """Inline check that a path looks like a real Jellyfin config folder.

    The Jellyfin analog of :func:`validate_plex_config_folder` — used by the
    Servers > Edit Jellyfin > General tab to give the user a confident "yes
    this is the right folder" on the off-media config-folder field, instead of
    a bare "directory exists". Shares the marker logic with the Setup Health
    probe (``looks_like_jellyfin_config_dir``) so the two never disagree.

    Unlike Plex (restricted to ``PLEX_DATA_ROOT``), the Jellyfin config dir is
    an arbitrary admin-chosen bind mount (e.g. ``/jellyfin-config``), so there
    is no fixed allowed root — we stat the typed path directly. Admin-only.

    Request JSON: ``{"path": "/jellyfin-config"}``
    Returns: ``{"exists": bool, "valid_jellyfin_structure": bool,
                "writable": bool, "detail": str, "error": str|null}``
    """
    from ...output.jellyfin_trickplay import jellyfin_config_data_marker, looks_like_jellyfin_config_dir

    def _resp(*, exists=False, valid=False, writable=False, detail="", error=None):
        return jsonify(
            {
                "exists": exists,
                "valid_jellyfin_structure": valid,
                "writable": writable,
                "detail": detail,
                "error": error,
            }
        )

    data = _json_object()
    raw_path = (data.get("path") or "").strip()
    if not raw_path:
        return _resp()
    if "\x00" in raw_path:
        return _resp(error="Invalid path")

    probe = os.path.realpath(os.path.normpath(raw_path))
    if not os.path.isdir(probe):
        return _resp(error="Folder not found in this container")

    writable = os.access(probe, os.W_OK)
    marker = jellyfin_config_data_marker()
    if not looks_like_jellyfin_config_dir(probe):
        return _resp(
            exists=True,
            writable=writable,
            error=(
                f"This doesn't look like Jellyfin's config folder: it has no '{marker}/', 'plugins/' or "
                "'config/' inside. Use the folder mounted into Jellyfin as /config "
                f"(the one containing '{marker}/')."
            ),
        )
    if not writable:
        return _resp(
            exists=True,
            valid=True,
            writable=False,
            error="This app can't write to that folder. Check PUID and PGID, and that it isn't mounted :ro.",
        )
    return _resp(exists=True, valid=True, writable=True, detail="valid Jellyfin config folder")


# ============================================================================
# Setup Wizard
# ============================================================================


@api.route("/setup/status")
def get_setup_status():
    """Check if setup is complete (no auth required for setup check)."""
    from ..settings_manager import get_settings_manager

    settings = get_settings_manager()

    return jsonify(
        {
            "configured": settings.is_configured(),
            "setup_complete": settings.is_setup_complete(),
            "current_step": settings.get_setup_step(),
            "plex_authenticated": settings.is_plex_authenticated(),
        }
    )


@api.route("/setup/state")
@setup_or_auth_required
def get_setup_state():
    """Get current setup wizard state."""
    from ..settings_manager import get_settings_manager

    settings = get_settings_manager()
    state = settings.get_setup_state()

    return jsonify(
        {
            "step": state.get("step", 1),
            "data": state.get("data", {}),
        }
    )


@api.route("/setup/state", methods=["POST"])
@setup_or_auth_required
def save_setup_state():
    """Save setup wizard progress."""
    from ..settings_manager import get_settings_manager

    settings = get_settings_manager()
    data = _json_object()

    step = data.get("step", 1)
    step_data = data.get("data", {})

    settings.set_setup_state(step, step_data)

    return jsonify({"success": True})


@api.route("/setup/complete", methods=["POST"])
@setup_or_auth_required
def complete_setup():
    """Mark setup as complete."""
    from ..settings_manager import get_settings_manager

    settings = get_settings_manager()
    settings.complete_setup()

    return jsonify({"success": True, "redirect": "/"})


@api.route("/setup/token-info", methods=["GET"])
@setup_or_auth_required
def get_setup_token_info():
    """Get information about the current authentication token for setup wizard."""
    from ..auth import get_token_info

    return jsonify(get_token_info())


@api.route("/setup/skip", methods=["POST"])
@setup_or_auth_required
def skip_setup():
    """Mark setup as complete without configuring any media server.

    Used by the "Skip setup — I'll add my server later" link on Step 1 of the
    setup wizard (Phase H8). Lets Emby/Jellyfin users bypass the Plex-first
    flow and add their server from the Servers page on the dashboard.
    """
    from ..settings_manager import get_settings_manager

    settings = get_settings_manager()
    settings.complete_setup()
    return jsonify({"success": True})


@api.route("/setup/set-token", methods=["POST"])
@setup_or_auth_required
def set_setup_token():
    """Set a custom authentication token during setup."""
    from ..auth import set_auth_token

    data = _json_object()
    new_token = data.get("token", "")
    confirm_token = data.get("confirm_token", "")

    if new_token != confirm_token:
        return jsonify({"success": False, "error": "Access tokens do not match."}), 400

    result = set_auth_token(new_token)

    if not result["success"]:
        return jsonify(result), 400

    return jsonify(result)


def _validate_plex_data_path(plex_data_path: str, result: dict) -> None:
    """Validate the Plex data folder: existence, Media/localhost structure, write perms.

    Mutates ``result`` in place — appends to ``errors``/``warnings``/``info``
    and flips ``valid=False`` on any blocking issue. Returns nothing; the
    setup-wizard validate-paths endpoint expects the result-dict pattern so
    multiple validators can co-write into the same response.
    """
    if not plex_data_path:
        result["errors"].append("The Plex config folder is required")
        result["valid"] = False
        return

    if "\x00" in plex_data_path:
        result["errors"].append("Invalid Plex config folder")
        result["valid"] = False
        return

    resolved = _safe_resolve_within(plex_data_path, PLEX_DATA_ROOT)
    if resolved is None:
        canonical_root = os.path.realpath(PLEX_DATA_ROOT)
        result["errors"].append(f"The Plex config folder must be inside {canonical_root}")
        result["valid"] = False
        return

    if not os.path.exists(resolved):
        result["errors"].append(f"Plex config folder not found: {resolved}")
        result["valid"] = False
        return

    media_path = os.path.join(resolved, "Media")
    localhost_path = os.path.join(media_path, "localhost")

    if not os.path.exists(media_path):
        result["errors"].append(f"Plex config folder ({resolved}): no Media folder inside it")
        result["valid"] = False
    elif not os.path.exists(localhost_path):
        result["errors"].append(f"Plex config folder ({resolved}): no Media/localhost folder inside it")
        result["valid"] = False
    else:
        try:
            contents = os.listdir(localhost_path)
            hex_dirs = [d for d in contents if len(d) == 1 and d in "0123456789abcdef"]
            if len(hex_dirs) >= 10:
                result["info"].append(
                    f"Plex config folder ({resolved}): valid structure ({len(hex_dirs)} hash folders)"
                )
            else:
                result["warnings"].append(
                    f"Plex config folder ({resolved}): structure looks incomplete ({len(hex_dirs)} of 16 hash folders)"
                )
        except Exception:
            logger.warning(
                "Setup Wizard: could not verify the Plex config folder's internal structure. "
                "The wizard will continue with a 'structure unverified' note instead of blocking. "
                "Check the folder is the correct Plex 'Media' parent (it should contain a 'localhost' "
                "subfolder with single-character hex directories like 0/1/2/.../f).",
                exc_info=True,
            )
            result["warnings"].append(f"Plex config folder ({resolved}): couldn't verify the structure")

    if os.access(resolved, os.W_OK):
        result["info"].append(f"Plex config folder ({resolved}): writable")
    else:
        result["errors"].append(f"Plex config folder ({resolved}): this app can't write to it. Check PUID and PGID.")
        result["valid"] = False


def _validate_local_media_folder(
    local_path: str,
    result: dict,
    *,
    label: str,
    log_context: str,
    warn_on_empty: bool = False,
) -> None:
    """Validate that a local media folder exists, sits inside MEDIA_ROOT, and is readable.

    Shared by the path_mappings row loop AND the legacy ``plex_local_videos_path_mapping``
    branch — both check identical things (sandbox containment, existence, readability)
    and previously inlined the same 12-line error-handling cascade twice. ``label`` is
    the user-facing prefix for messages (e.g. "Row 1 (path → local)" or "Local media
    path (/data/Movies)"); ``log_context`` is the slot in the loguru error template
    that names which validator failed.
    """
    if "\x00" in local_path:
        result["errors"].append(f"{label}: invalid path")
        result["valid"] = False
        return

    resolved = _safe_resolve_within(local_path, MEDIA_ROOT)
    if resolved is None:
        result["errors"].append(f"{label}: {PATH_OUTSIDE_MEDIA_ROOT}")
        result["valid"] = False
        return

    if not os.path.exists(resolved):
        result["errors"].append(f"{label}: folder not found")
        result["valid"] = False
        return

    try:
        contents = os.listdir(resolved)
    except Exception:
        logger.error(
            "Setup Wizard: cannot read {}. The wizard's validation will flag this in the UI. "
            "Check the folder exists, is readable by the app's user (Docker: PUID/PGID), "
            "and is inside the configured media root.",
            log_context,
            exc_info=True,
        )
        result["errors"].append(f"{label}: cannot read folder")
        result["valid"] = False
        return

    if warn_on_empty and len(contents) == 0:
        result["warnings"].append(f"{label}: folder is empty")
    else:
        result["info"].append(f"{label}: accessible ({len(contents)} items)")


@api.route("/setup/validate-paths", methods=["POST"])
@setup_or_auth_required
def validate_paths():
    """Validate path configuration (path_mappings or legacy plex/local pair)."""
    from ...config import normalize_path_mappings

    data = _json_object()
    plex_data_path = data.get("plex_config_folder", "/plex")
    path_mappings = normalize_path_mappings(data)
    plex_media_path = data.get("plex_videos_path_mapping", "")
    local_media_path = data.get("plex_local_videos_path_mapping", "")

    result = {"valid": True, "errors": [], "warnings": [], "info": []}

    _validate_plex_data_path(plex_data_path, result)

    # Validate Path Mapping (path_mappings rows or legacy pair)
    if path_mappings:
        for i, row in enumerate(path_mappings):
            # Accept either ``remote_prefix`` (the canonical multi-vendor key)
            # or the legacy ``plex_prefix`` alias — matches the read pattern
            # used in config/paths.py and web/routes/api_servers.py so a row
            # written via the modern API still gets a useful validation label.
            remote_prefix = (row.get("remote_prefix") or row.get("plex_prefix") or "").strip()
            local_prefix = (row.get("local_prefix") or "").strip()
            if not local_prefix:
                continue
            row_label = f"Row {i + 1}"
            path_desc = f"{remote_prefix} → {local_prefix}" if remote_prefix else local_prefix
            label = f"{row_label} ({path_desc})"
            _validate_local_media_folder(
                local_prefix,
                result,
                label=label,
                log_context="the local path for one of the path-mapping rows",
            )
    elif plex_media_path or local_media_path:
        if plex_media_path and not local_media_path:
            result["errors"].append("Local Media Path is required when Plex Media Path is set")
            result["valid"] = False
        elif local_media_path and not plex_media_path:
            result["errors"].append("Plex Media Path is required when Local Media Path is set")
            result["valid"] = False
        elif local_media_path:
            # Legacy single-pair branch — same per-folder checks as the new path_mappings
            # rows above, but with a "local media path" label and a warn-on-empty flag
            # (the legacy single-folder mount is more likely to be misconfigured than
            # one row of a multi-row mapping).
            resolved_preview = _safe_resolve_within(local_media_path, MEDIA_ROOT)
            label = f"Local media path ({resolved_preview or local_media_path})"
            _validate_local_media_folder(
                local_media_path,
                result,
                label=label,
                log_context="the configured Local Media Path",
                warn_on_empty=True,
            )
    else:
        result["info"].append("No path mapping configured (media mounted at same path as Plex)")

    return jsonify(result)


# ============================================================================
# Backup recovery (settings.json / schedules.json / webhook_history.json)
# ============================================================================
#
# Each writer that uses ``atomic_json_save_with_backup`` (J1+J2) leaves a
# rolling ``.bak`` next to the live file. These endpoints surface that on the
# Settings page so a clobbered live file is one click away from recovery.
# Job history (jobs.db) is not included — see the panel description.

_BACKUP_FILES = ("settings.json", "schedules.json", "webhook_history.json", "setup_state.json")

# Whether a file's contents have its shape. A backup that doesn't (cut short by a full disk during the copy, or edited
# by hand) is read as empty once restored: settings.json as a new install, open without signing in, and schedules.json
# as no schedules while their crons go on running.
_BACKUP_SHAPES: dict[str, Callable[[Any], bool]] = {
    "settings.json": lambda data: isinstance(data, dict),
    # Its schedules an object too: a load that meets anything else fails part way, as on a corrupt file.
    "schedules.json": lambda data: isinstance(data, dict) and isinstance(data.get("schedules", {}), dict),
    "webhook_history.json": lambda data: isinstance(data, list),
    "setup_state.json": lambda data: isinstance(data, dict),
    # Without a token, the app would make a new one and every script holding the old one would stop working.
    "auth.json": lambda data: isinstance(data, dict) and isinstance(data.get("token"), str) and bool(data["token"]),
}

_UNREADABLE_BACKUP = (
    "This backup can't be read: it may have been cut short when it was saved. Nothing was changed. Restore another one."
)


def _read_backup(name: str, path: str) -> tuple[bool, Any]:
    """Read a backup of ``name`` as the file's owner would read it.

    Args:
        name: The managed file it backs up.
        path: The backup file.

    Returns:
        ``(True, contents)``, or ``(False, None)`` when it doesn't parse as the file's shape.
    """
    import json

    try:
        with open(path, encoding="utf-8") as handle:
            data = json.load(handle)
    except (OSError, ValueError):
        return False, None
    return (True, data) if _BACKUP_SHAPES[name](data) else (False, None)


def _list_backups_for(live_path: str) -> list[dict]:
    """Return all backup snapshots for a single live file, newest first.

    Recognises both the new ``filepath.{YYYYMMDD-HHMMSS}.bak`` form and the
    legacy single ``filepath.bak`` left over from older app versions.
    """
    from ...utils import timestamped_backups

    out: list[dict] = []
    # New timestamped backups.
    for path in timestamped_backups(live_path):
        ts_raw = path[len(live_path) + 1 : -len(".bak")]  # e.g. "20260429-211544"
        try:
            mtime = os.path.getmtime(path)
        except OSError:
            continue
        out.append(
            {
                "filename": os.path.basename(path),
                "path": path,
                "timestamp": ts_raw,
                "mtime": mtime,
                "legacy": False,
            }
        )
    # Legacy single rolling backup.
    legacy = live_path + ".bak"
    if os.path.exists(legacy):
        try:
            out.append(
                {
                    "filename": os.path.basename(legacy),
                    "path": legacy,
                    "timestamp": None,
                    "mtime": os.path.getmtime(legacy),
                    "legacy": True,
                }
            )
        except OSError:
            pass
    # Newest first by mtime so the UI shows recent snapshots at the top.
    out.sort(key=lambda r: r["mtime"], reverse=True)
    return out


def _backup_inventory() -> list[dict]:
    """Inspect the config directory and report all backups per managed file."""
    from ..settings_manager import get_settings_manager

    cfg_dir = str(get_settings_manager().config_dir)
    rows = []
    for name in _BACKUP_FILES:
        live = os.path.join(cfg_dir, name)
        live_mtime = os.path.getmtime(live) if os.path.exists(live) else None
        backups = _list_backups_for(live)
        for backup in backups:
            backup["readable"] = _read_backup(name, backup["path"])[0]
        # If any backup is newer than the live file the user has likely been
        # clobbered (e.g. by an old container truncating settings.json) — UI
        # surfaces this as a "restore me" highlight. Never for one that can't be restored.
        readable = [b for b in backups if b["readable"]]
        newest_bak_mtime = readable[0]["mtime"] if readable else None
        bak_newer = live_mtime is not None and newest_bak_mtime is not None and newest_bak_mtime > live_mtime
        rows.append(
            {
                "name": name,
                "live_path": live,
                "live_mtime": live_mtime,
                "backups": backups,
                "has_bak": bool(backups),
                "bak_newer": bak_newer,
            }
        )
    return rows


@api.route("/settings/backups")
@setup_or_auth_required
def list_backups():
    """List per-file backup status for the Settings > Backups panel."""
    from ...markers.store import RESTORE_PENDING_SUFFIX
    from ..settings_manager import get_settings_manager

    pending = os.path.join(str(get_settings_manager().config_dir), "markers.db" + RESTORE_PENDING_SUFFIX)
    return jsonify({"files": _backup_inventory(), "markers_restore_pending": os.path.exists(pending)})


def _live_plex_server_id(live_servers: Any, restored_plex_url: Any) -> str | None:
    """The id of the live file's one Plex server, when the restored file's legacy Plex address is that server's.

    A 3.x settings.json has no server list: its upgrade builds the Plex server with a new random id, and what the app
    records from then on (job and webhook history, markers, the server's webhook address) names that id.

    Args:
        live_servers: ``media_servers`` before the restore.
        restored_plex_url: The restored file's ``plex_url``.
    """
    plex = (
        [s for s in live_servers if isinstance(s, dict) and s.get("type") == "plex"]
        if isinstance(live_servers, list)
        else []
    )
    if len(plex) != 1 or not isinstance(restored_plex_url, str):
        return None
    # A trailing slash doesn't name another server.
    address = restored_plex_url.strip().rstrip("/")
    if not address or str(plex[0].get("url") or "").strip().rstrip("/") != address:
        return None
    return str(plex[0].get("id") or "") or None


def _bring_restored_settings_up_to_date(
    settings: Any, live_revisions: tuple[int, int], *, setup_finished: bool, live_servers: Any
) -> None:
    """Run the start-up migrations on a restored settings.json from before this build's schema, and move its worker
    groups and nodes revisions past the live ones.

    A backup taken before an upgrade holds settings this build no longer reads as they are (a Plex helper's address
    on its server instead of on a node). Run on them until the next restart, any save would store them half-moved
    and lose what the migration would have moved.

    The running worker pool ignores groups older than the last revision it applied, so an older backup's groups (and
    every Workers save after it, until one passed the old number) would wait for a restart. And an editor still open
    on the old groups or nodes must get "changed elsewhere", not save over the restored ones at a matching number.

    A finished setup stays finished: until it is, the setup pages and the settings they save answer without signing
    in, and a backup from before it (every install's first one holds nothing else) would start it again. And a
    restored 3.x file's Plex server keeps the id the live one has (``_live_plex_server_id``).

    Args:
        settings: The settings manager, holding the restored file.
        live_revisions: ``worker_groups_revision`` and ``nodes_revision`` before the restore.
        setup_finished: Whether setup was finished before the restore.
        live_servers: ``media_servers`` before the restore.

    Raises:
        ValueError: The restored file couldn't be read; nothing is saved over it.
    """
    from ...upgrade import _CURRENT_SCHEMA_VERSION, run_migrations

    if settings.load_failed:
        # Migrated and saved, the nothing a failed read leaves would replace the file with a new install.
        raise ValueError("the restored file can't be read")
    try:
        if settings.get("_schema_version", 1) < _CURRENT_SCHEMA_VERSION:
            run_migrations(settings, plex_server_id=_live_plex_server_id(live_servers, settings.get("plex_url")))
    finally:
        # Even when a migration failed: the restored file is in place either way, and the pool must follow it.
        live_groups, live_nodes = live_revisions
        updates = {
            "worker_groups_revision": max(settings.worker_groups_revision, live_groups) + 1,
            "nodes_revision": max(settings.nodes_revision, live_nodes) + 1,
        }
        if setup_finished:
            updates["setup_complete"] = True
        settings.apply_changes(updates=updates)


def _settings_replaced(settings: Any) -> str | None:
    """Make everything that read the old settings.json read the restored one: the config cache, the node registry,
    the cached Intro & Credits checks and the running worker pool.

    Args:
        settings: The settings manager, holding the restored file.

    Returns:
        A warning when the worker pool couldn't be refreshed, else None.
    """
    from ...config import clear_config_cache
    from ...markers.inspect import clear_capability_cache
    from ...nodes.registry import get_registry

    clear_config_cache()
    get_registry().settings_replaced()
    # A server's cached check names only its Plex database node: the restored file can give that node another address.
    clear_capability_cache()
    if not isinstance(settings.get("worker_groups"), list):
        return None
    from .api_worker_groups import reconcile_group_settings

    return reconcile_group_settings(settings)


def _restored_pause_applied(settings: Any, paused_before: bool) -> None:
    """Apply the restored settings.json's quiet hours and built-in jobs as a start-up does, then do what Pause or Resume does when the
    restore pauses processing, or stops pausing it.

    Quiet hours pause and resume processing from a once-a-minute recheck that only a start-up or a quiet-hours save
    registers: without one, restored quiet hours wouldn't pause processing, and a restored quiet-hours pause wouldn't
    end. The pause is read from the settings, so the restore alone changes it, but nothing else: the jobs the old
    pause held would stay pending until the next Resume, and the dashboard would go on showing the old state.

    Args:
        settings: The settings manager, holding the restored file.
        paused_before: Whether processing was paused before the restore.
    """
    from ..jobs import get_job_manager
    from ..scheduler import get_schedule_manager
    from .job_runner import resume_running_and_drain_pending

    try:
        # Without draining: the pending jobs are started below, once, whichever owner's pause changed.
        get_schedule_manager().apply_quiet_hours(settings.get("quiet_hours") or {}, drain=False)
    except Exception:
        logger.exception("Could not apply the restored Pause schedule; they apply from the next restart")
    try:
        get_schedule_manager().apply_builtin_jobs()
    except Exception:
        logger.exception("Could not apply the restored built-in jobs; they apply from the next restart")
    paused = settings.processing_paused
    if paused == paused_before:
        return
    logger.info("Processing {} by the restored settings", "paused" if paused else "resumed")
    get_job_manager().emit_processing_paused_changed(paused)
    if not paused:
        resume_running_and_drain_pending()


def _restore_refusal(name: str, path: str, settings: Any) -> str:
    """Why a backup can't be put back by this build ("" when it can).

    A backup that can't be read is refused (``_BACKUP_SHAPES``). A settings.json a newer build wrote holds fields
    this one doesn't know: its next save would drop them, and the next start would refuse the file
    (``SchemaDowngradeError``). The setup wizard's progress is only kept while setup isn't finished: put back after
    that, it starts setup again, and setup's pages answer without signing in.

    Args:
        name: The managed file it backs up.
        path: The backup file.
        settings: The settings manager.
    """
    from ...upgrade import _CURRENT_SCHEMA_VERSION

    readable, data = _read_backup(name, path)
    if not readable:
        return _UNREADABLE_BACKUP
    version = data.get("_schema_version", 1) if name == "settings.json" else 1
    if isinstance(version, int) and version > _CURRENT_SCHEMA_VERSION:
        return (
            "This backup was saved by a newer version of the app, and this version can't read all of it. Nothing "
            "was changed. Update the app, then restore it."
        )
    if name == "setup_state.json" and settings.is_setup_complete():
        return "Setup is already finished, and this backup would start it again. Nothing was changed."
    return ""


def _snapshot_before_restore(live: str) -> None:
    """Save the live file as a fresh timestamped backup, so a restore can be undone by restoring that one in turn.

    Best-effort: a failed snapshot never blocks the restore.

    Args:
        live: The live file about to be replaced.
    """
    if not os.path.exists(live):
        return
    try:
        from ...utils import _backup_max_age_days, _backup_retention, _prune_old_backups, backup_file

        backup_file(live)
        _prune_old_backups(live, _backup_retention(), _backup_max_age_days())
    except OSError as exc:
        logger.debug("Pre-restore snapshot of {} failed: {}", live, exc)


def _put_back(name: str, src_path: str, live: str, settings: Any) -> tuple[bool, str | None, str | None]:
    """Copy ``src_path`` over the live file ``live``, after saving the live one as a backup, and make everything that
    read the old file read the new one.

    Each file's owner keeps it in memory, so it must re-read the restored file (under its lock where it has one);
    otherwise the next save would write the old in-memory content back over the restore.

    Args:
        name: The managed file: one of ``_BACKUP_FILES`` or ``auth.json``.
        src_path: The file to put back. It is copied, not moved.
        live: The live file to replace.
        settings: The settings manager.

    Returns:
        ``(replaced, failure, warning)``: whether the live file now holds the backup, what went wrong (None when
        nothing did; a file can be replaced and still fail to reload), and a warning to show beside a success.
    """
    from contextlib import nullcontext

    from ..scheduler import get_schedule_manager
    from ..webhooks import _load_history_from_disk

    # settings.json too: its pre-v4 upgrade creates a schedule, under this same order.
    schedules = get_schedule_manager() if name in ("schedules.json", "settings.json") else None
    tmp_path = f"{live}.restore.tmp"
    replaced = False
    paused_before = False
    failure = None
    try:
        # The schedules lock first: a schedule save takes it, then the settings lock.
        with schedules.locked() if schedules is not None else nullcontext(), settings.locked():
            live_revisions = (settings.worker_groups_revision, settings.nodes_revision)
            setup_finished = settings.is_setup_complete()
            paused_before = settings.processing_paused
            live_servers = settings.get("media_servers")
            # Copied before the snapshot: trimming the backups to the number kept (or by age) can delete this one.
            shutil.copy2(src_path, tmp_path)
            os.chmod(tmp_path, 0o600)
            _snapshot_before_restore(live)
            os.replace(tmp_path, live)
            replaced = True
            if name == "settings.json":
                settings.reload()
                _bring_restored_settings_up_to_date(
                    settings, live_revisions, setup_finished=setup_finished, live_servers=live_servers
                )
            elif name == "setup_state.json":
                settings.reload_setup_state()
            elif name == "schedules.json":
                assert schedules is not None
                schedules.reload_schedules()
            elif name == "webhook_history.json":
                _load_history_from_disk()
    except Exception as exc:
        if not replaced:
            failure = str(exc)
            logger.warning("Couldn't restore {} from {}: {}", live, src_path, exc)
        else:
            failure = f"Restored, but couldn't update it to this version: {exc}. Check the Logs page."
            logger.exception("Restored {} from {}, but updating it to this version failed", live, src_path)
    finally:
        if os.path.exists(tmp_path):
            os.unlink(tmp_path)
    # Whenever the file was replaced, even with its update failed: what read the old file must read this one.
    warning = _settings_replaced(settings) if replaced and name == "settings.json" else None
    if replaced and name == "settings.json" and not settings.load_failed:
        # Outside the locks: a resume starts the waiting jobs.
        _restored_pause_applied(settings, paused_before)
    return replaced, failure, warning


@api.route("/settings/backups/restore", methods=["POST"])
@api_token_required
def restore_backup():
    """Restore a specific backup snapshot for a managed file.

    Body: ``{"file": "settings.json", "backup": "settings.json.20260429-211544.bak"}``.
    The named backup is COPIED over the live file (the backup itself is
    preserved so the user can restore the same point-in-time again).
    Before overwriting, the current live contents are saved as a fresh
    timestamped backup so a misclick is recoverable via a second restore;
    like any save, that trims the oldest backups past the number kept, so
    the oldest of a full list is copied first and then trimmed.
    A settings.json from an older schema is then migrated, as at start-up.

    For backwards compatibility, ``backup`` is optional — if omitted, the
    newest available backup (timestamped or legacy) is restored.
    """
    data = _json_object()
    requested = (data.get("file") or "").strip()
    backup_filename = (data.get("backup") or "").strip()

    # The path is built from the managed list's own string, never the one from the request.
    name = next((managed for managed in _BACKUP_FILES if managed == requested), None)
    if name is None:
        return jsonify({"success": False, "error": f"Refusing to restore unknown file {requested!r}"}), 400

    from ..settings_manager import get_settings_manager

    cfg_dir = str(get_settings_manager().config_dir)
    live = os.path.join(cfg_dir, name)

    available = _list_backups_for(live)
    if not available:
        return jsonify({"success": False, "error": f"No backups available for {name}"}), 404

    if backup_filename:
        # Resolve by basename; reject anything that isn't one of ours
        # so we can't be talked into copying /etc/passwd over settings.json.
        match = next((b for b in available if b["filename"] == backup_filename), None)
        if match is None:
            return jsonify({"success": False, "error": f"No backup named {backup_filename!r} for {name}"}), 404
        bak_path = match["path"]
    else:
        # The newest backup that can be read, as the Backups panel offers it.
        readable = next((b for b in available if _read_backup(name, b["path"])[0]), None)
        if readable is None:
            return jsonify({"success": False, "error": f"No backup of {name} can be read"}), 409
        bak_path = readable["path"]
    settings = get_settings_manager()
    refusal = _restore_refusal(name, bak_path, settings)
    if refusal:
        return jsonify({"success": False, "error": refusal}), 409

    replaced, failure, warning = _put_back(name, bak_path, live, settings)
    if failure:
        return jsonify({"success": False, "error": failure}), 500

    logger.info("Restored {} from {}", live, bak_path)
    body = {"success": True, "file": name, "backup": os.path.basename(bak_path)}
    if warning:
        body["warning"] = warning
    return jsonify(body)


# Settings first: the others are read against it. auth.json last, so a restore that stops early keeps the token the
# script or browser in use already has.
_FULL_RESTORE_ORDER = ("settings.json", "schedules.json", "webhook_history.json", "auth.json")


@api.route("/settings/full-backup/download", methods=["POST"])
@login_required
def download_full_backup():
    """Download one zip of the config files and the Intro & Credits database.

    A form POST (not a fetch) so the browser streams the file to disk. Signed-in browser sessions only: the zip
    holds the access token, so a script's token header is not enough.
    """
    from datetime import UTC, datetime

    from ..settings_manager import get_settings_manager

    config_dir = str(get_settings_manager().config_dir)
    archive = tempfile.TemporaryFile()
    try:
        names = write_full_backup(config_dir, auth.AUTH_FILE, archive)
    except (OSError, sqlite3.Error) as exc:
        archive.close()
        logger.warning("Couldn't make the full backup: {}", exc)
        return jsonify({"success": False, "error": f"Couldn't make the backup: {exc}"}), 500
    archive.seek(0)
    logger.info("Full backup downloaded: {}", ", ".join(names))
    stamp = datetime.now(UTC).strftime("%Y%m%d-%H%M%S")
    return send_file(
        archive,
        mimetype="application/zip",
        as_attachment=True,
        download_name=f"media-preview-generator-backup-{stamp}.zip",
    )


@api.route("/settings/full-backup/restore", methods=["POST"])
@login_required
def restore_full_backup():
    """Restore the files in an uploaded full backup (multipart field ``backup``).

    Everything is checked before anything is replaced. Each live file is saved as a backup first. The Intro & Credits
    database is staged beside the live one and swapped in at the next start.
    """
    from ..settings_manager import get_settings_manager

    upload = request.files.get("backup")
    if upload is None:
        return jsonify(
            {"success": False, "error": "Couldn't restore the backup: no file was sent. Nothing was changed."}
        ), 400
    settings = get_settings_manager()
    config_dir = str(settings.config_dir)
    staging = tempfile.mkdtemp(dir=config_dir, prefix=".restore-")
    try:
        try:
            staged = extract_full_backup(upload.stream, staging)
        except BackupRejected as exc:
            return jsonify({"success": False, "error": str(exc)}), 400
        return _restore_staged(staged, config_dir, settings)
    finally:
        shutil.rmtree(staging, ignore_errors=True)


def _restore_staged(staged: dict[str, str], config_dir: str, settings: Any):
    from ...markers.store import RESTORE_PENDING_SUFFIX

    todo: list[str] = []
    for name in _FULL_RESTORE_ORDER:
        if name not in staged:
            continue
        refusal = _restore_refusal(name, staged[name], settings)
        if refusal:
            return jsonify({"success": False, "error": refusal}), 409
        todo.append(name)

    restored: list[str] = []
    warnings: list[str] = []
    for name in todo:
        live = auth.AUTH_FILE if name == "auth.json" else os.path.join(config_dir, name)
        replaced, failure, warning = _put_back(name, staged[name], live, settings)
        if replaced:
            restored.append(name)
        if warning:
            warnings.append(warning)
        if failure:
            return jsonify({"success": False, "error": _partial_failure(name, failure, restored)}), 500

    markers_pending = False
    if "markers.db" in staged:
        try:
            os.replace(staged["markers.db"], os.path.join(config_dir, "markers.db" + RESTORE_PENDING_SUFFIX))
        except OSError as exc:
            return jsonify({"success": False, "error": _partial_failure("markers.db", str(exc), restored)}), 500
        markers_pending = True

    logger.info("Restored from a full backup: {}", ", ".join([*restored, *(["markers.db"] if markers_pending else [])]))
    body: dict[str, Any] = {
        "success": True,
        "restored": restored,
        "markers_restore_pending": markers_pending,
        "token_from_env": auth.is_token_env_controlled(),
    }
    if warnings:
        body["warning"] = " ".join(warnings)
    return jsonify(body)


def _partial_failure(name: str, reason: str, restored: list[str]) -> str:
    message = f"Couldn't restore {name}: {reason.rstrip('.')}."
    if not restored:
        return f"{message} Nothing was changed."
    return f"{message} Restored: {', '.join(restored)}. Each replaced file has a backup in the list below."
