"""System, health, config, library, and log-history API routes."""

import copy
import glob
import gzip
import json as _json
import os
import pathlib
import re as _re
import threading
import time
import zlib
from collections import deque
from collections.abc import Callable, Iterable, Iterator
from typing import Any

from flask import current_app, jsonify, request
from loguru import logger

from ... import release_notes
from ...logging_config import LEVEL_ORDER, get_app_log_path
from ..auth import api_token_required, setup_or_auth_required
from ..jobs import get_job_manager
from . import api
from ._helpers import (
    _ensure_gpu_cache,
    gpu_check_error,
    gpu_check_unfinished,
    read_json_object,
    rescan_gpu_cache,
)


def _get_timezone_info() -> dict:
    """Detect container timezone configuration.

    Returns a dict with the current timezone name and whether the TZ env var
    is set.  Includes a ``warning`` key when the container appears to be using
    the default UTC timezone without an explicit TZ variable — a common Docker
    misconfiguration that causes schedules and timestamps to be wrong.
    """
    tz_env = os.environ.get("TZ", "")
    system_tz = time.tzname[0]

    # No explicit TZ *and* system reports UTC → likely misconfigured container
    needs_warning = not tz_env and system_tz == "UTC"

    result: dict = {"timezone": system_tz, "tz_env_set": bool(tz_env)}
    if needs_warning:
        # HTML — the dashboard injects this into an alert via innerHTML
        # and the help lines need proper breaks to be readable.  The
        # Settings page has its own static markup for the same message.
        result["warning"] = (
            "Your container timezone is UTC (default). "
            "Scheduled jobs and log timestamps may not match your local time."
            "<br><br>"
            '<span class="small">To fix, either:</span>'
            '<ul class="small mb-0 mt-1">'
            "<li>Add <code>-v /etc/localtime:/etc/localtime:ro</code> to your "
            "Docker run command <em>(recommended)</em></li>"
            "<li>Or set <code>-e TZ=America/New_York</code> "
            "(replace with your timezone)</li>"
            "</ul>"
        )
    return result


@api.route("/system/timezone")
@setup_or_auth_required
def get_timezone():
    """Return container timezone info and warn if misconfigured."""
    return jsonify(_get_timezone_info())


@api.route("/system/notifications")
@setup_or_auth_required
def list_notifications():
    """Return active system notifications for the bell-icon dropdown.

    Filters out notifications the user has permanently dismissed (stored
    in ``settings.json``) and those dismissed for this process session.
    """
    from ..notifications import build_active_notifications
    from ..settings_manager import get_settings_manager

    try:
        dismissed = get_settings_manager().dismissed_notifications
    except Exception as exc:
        logger.warning(
            "Notifications: could not read the list of notifications you've previously dismissed "
            "({}: {}). For now, every active notification will be shown: including any you'd "
            "previously hidden. They'll hide again automatically once the settings file becomes "
            "readable. Check the recent log lines for any settings-load errors.",
            type(exc).__name__,
            exc,
        )
        dismissed = []

    notifications = build_active_notifications(dismissed_permanent=dismissed)
    return jsonify({"notifications": notifications})


@api.route("/system/notifications/<notification_id>/dismiss", methods=["POST"])
@setup_or_auth_required
def dismiss_notification_session(notification_id: str):
    """Dismiss a notification for the current process session only.

    Cleared on container restart.

    The schema-migration card is special: dismissing it clears the
    persistent ``_pending_migration_notice`` flag too, so the card never
    reappears (it was a one-shot announcement, not a recurring warning).
    The switched-off worker groups card is marked read in settings the same way.
    """
    from ..notifications import (
        RESULTS_VERSIONS_ID,
        SCHEMA_MIGRATION_ID,
        WORKER_GROUPS_SWITCHED_OFF_ID,
        dismiss_schema_migration_notice,
        dismiss_session,
        dismiss_switched_off_worker_groups,
        is_known_notification_id,
    )

    if not is_known_notification_id(notification_id):
        return jsonify({"ok": False, "error": "Unknown notification"}), 400

    if notification_id == RESULTS_VERSIONS_ID:
        from ...results_versions.report import build_reports
        from ...results_versions.state import keep_pending

        # Only what the card showed: a feature pending with nothing to redo gets its own offer when it has something.
        keep_pending([row.key for row in build_reports() if row.offer == "pending" and row.show])
        return jsonify({"ok": True, "id": notification_id, "persisted": True})

    dismiss_session(notification_id)
    if notification_id == SCHEMA_MIGRATION_ID:
        try:
            dismiss_schema_migration_notice()
        except Exception:
            logger.opt(exception=True).debug("Could not clear pending migration notice on dismiss")
    elif notification_id == WORKER_GROUPS_SWITCHED_OFF_ID:
        try:
            dismiss_switched_off_worker_groups()
        except Exception:
            logger.opt(exception=True).debug("Could not mark the switched-off worker groups as read on dismiss")
    return jsonify({"ok": True, "id": notification_id, "persisted": False})


@api.route("/system/notifications/<notification_id>/dismiss-permanent", methods=["POST"])
@setup_or_auth_required
def dismiss_notification_permanent(notification_id: str):
    """Dismiss a notification permanently (persist to ``settings.json``).

    Survives container restarts.

    Two cards are special. A session-only one (``is_session_only_dismissal``) is refused: it can only be hidden until
    the next restart. The schema-migration card is dismissed by clearing ``_pending_migration_notice``, as the session
    route does; its id is not stored, because a stored id would also hide the notice of every later migration. The
    switched-off worker groups card works the same way, so a group switched off later still shows.
    """
    from ..notifications import (
        SCHEMA_MIGRATION_ID,
        WORKER_GROUPS_SWITCHED_OFF_ID,
        dismiss_schema_migration_notice,
        dismiss_switched_off_worker_groups,
        is_known_notification_id,
        is_session_only_dismissal,
    )
    from ..settings_manager import get_settings_manager

    if not is_known_notification_id(notification_id):
        return jsonify({"ok": False, "error": "Unknown notification"}), 400

    if is_session_only_dismissal(notification_id):
        return (
            jsonify({"ok": False, "error": "This notification can only be dismissed until the next restart"}),
            400,
        )

    try:
        if notification_id == SCHEMA_MIGRATION_ID:
            dismiss_schema_migration_notice()
        elif notification_id == WORKER_GROUPS_SWITCHED_OFF_ID:
            dismiss_switched_off_worker_groups()
        else:
            get_settings_manager().dismiss_notification_permanent(notification_id)
    except Exception:
        logger.exception(
            "Notifications: could not save your dismissal of notification {!r}. "
            "The notification will reappear on the next page reload. "
            "Check the config directory is writable (Docker: confirm volume mount permissions and PUID/PGID).",
            notification_id,
        )
        return (
            jsonify({"ok": False, "error": "Couldn't save the dismissal"}),
            500,
        )
    return jsonify({"ok": True, "id": notification_id, "persisted": True})


@api.route("/system/notifications/reset-dismissed", methods=["POST"])
@setup_or_auth_required
def reset_dismissed_notifications():
    """Clear all permanently-dismissed notifications.

    Exposed as a settings-page action so users who accidentally
    dismissed a notification can bring them back.  Requires auth because
    it modifies persistent settings state.
    """
    from ..notifications import reset_session
    from ..settings_manager import get_settings_manager

    try:
        get_settings_manager().reset_dismissed_notifications()
    except Exception:
        logger.exception(
            "Notifications: could not reset your list of dismissed notifications. "
            "Your dismissals are unchanged and the previously-hidden notifications will remain hidden. "
            "Check the config directory is writable (Docker: confirm volume mount permissions and PUID/PGID)."
        )
        return jsonify({"ok": False, "error": "Couldn't reset dismissed notifications"}), 500
    reset_session()
    return jsonify({"ok": True})


@api.route("/system/rescan-gpus", methods=["POST"])
@setup_or_auth_required
def rescan_gpus():
    """Force GPU re-detection and return updated list."""
    try:
        from ...gpu.vulkan_check import clear_vulkan_check_cache
        from .api_vulkan import gpus_with_vulkan

        clear_vulkan_check_cache()
        gpus = rescan_gpu_cache()
        return jsonify(
            {
                "gpus": gpus_with_vulkan(gpus),
                "gpu_check_unfinished": gpu_check_unfinished(),
                "gpu_check_error": gpu_check_error(),
            }
        )
    except Exception:
        logger.exception(
            "GPU re-scan failed. "
            "The GPU list shown in Settings won't refresh: the previous list is still in effect. "
            "The app log has the traceback; if your GPU isn't visible to the container, "
            "verify the device is forwarded (Docker: --runtime=nvidia or --device /dev/dri:/dev/dri)."
        )
        return jsonify({"error": "Couldn't scan GPUs"}), 500


@api.route("/system/status")
@setup_or_auth_required
def get_system_status():
    """Get system status including GPU info.

    GPU detection runs lazily on first access and is cached for the lifetime
    of the process. rescan_gpu_cache() runs it again.
    """
    try:
        from .api_vulkan import gpus_with_vulkan

        gpus = gpus_with_vulkan(_ensure_gpu_cache())

        job_manager = get_job_manager()
        running_job = job_manager.get_running_job()

        resp = {
            "gpus": gpus,
            "gpu_check_unfinished": gpu_check_unfinished(),
            "gpu_check_error": gpu_check_error(),
            "running_job": running_job.to_dict() if running_job else None,
            "pending_jobs": job_manager.get_stats()["pending"],
        }
        return jsonify(resp)
    except Exception:
        logger.exception(
            "Could not load the system status panel for the dashboard. "
            "GPU info and running-job summary won't load until this is resolved: "
            "actual job processing is unaffected. "
            "The app log has the traceback."
        )
        return jsonify({"error": "Couldn't load system status"}), 500


def _current_media_mount_issues() -> list[dict[str, str]]:
    """Live re-probe of configured media mounts for the dashboard banner.

    A stale bind-mount (empty underlay), an unmounted share or one that has stopped answering is visible the same
    way a read-only /config is, instead of surfacing job-by-job as "missing on disk" failures. Recomputed per poll
    so the banner clears once the share mounts, without a restart.
    """
    from ...config import media_mount_issues
    from ..app import _get_media_servers_from_settings

    config_dir = current_app.config.get("CONFIG_DIR", "/config")
    return media_mount_issues(_get_media_servers_from_settings(config_dir))


@api.route("/system/config-health")
@setup_or_auth_required
def get_config_health():
    """Report config-dir writability + media-mount health for the UI banner.

    Kept intentionally cheap (no GPU detection) so every page can poll it to
    render the "config folder isn't writable" / "media mount missing" banner.
    Available during setup too, since a read-only /config blocks the wizard.
    """
    from ..config_health import (
        DISMISSED_WARNINGS_SETTING,
        filter_dismissed_warnings,
        probe_config_health,
    )

    config_dir = current_app.config.get("CONFIG_DIR", "/config")
    health = probe_config_health(config_dir)
    try:
        from ..settings_manager import get_settings_manager

        dismissed = get_settings_manager().get(DISMISSED_WARNINGS_SETTING, [])
        health["warnings"] = filter_dismissed_warnings(health["warnings"], dismissed)
    except Exception:
        # A settings-read failure must never hide a real advisory — fall through
        # showing all of them.
        logger.opt(exception=True).debug("Could not read dismissed config-health advisories")

    payload = {"config": health}
    try:
        payload["media_mount_issues"] = _current_media_mount_issues()
    except Exception:
        # A settings-read failure must never break the health banner itself.
        logger.opt(exception=True).debug("Could not probe media-mount health for the config-health banner")
        payload["media_mount_issues"] = []
    return jsonify(payload)


@api.route("/system/config-health/dismiss", methods=["POST"])
@setup_or_auth_required
def dismiss_config_health_warning():
    """Permanently dismiss one non-fatal config-health advisory.

    Only the advisories in ``DISMISSIBLE_WARNING_KINDS`` can be dismissed. The
    blocking ``writable=False`` state is not among them on purpose: it is the
    explanation for why nothing saves, so it must stay on screen until fixed.
    """
    from ..config_health import DISMISSED_WARNINGS_SETTING, DISMISSIBLE_WARNING_KINDS
    from ..settings_manager import get_settings_manager

    kind = read_json_object().get("kind")
    # isinstance first: ``x in frozenset`` raises TypeError on an unhashable
    # body value (``{"kind": ["network_fs"]}``), and this route is reachable
    # unauthenticated before setup — a 500 there is a bad-input bug, not a 400.
    if not isinstance(kind, str) or kind not in DISMISSIBLE_WARNING_KINDS:
        return jsonify({"error": f"'{kind}' is not a dismissible advisory"}), 400

    settings = get_settings_manager()
    with settings.locked():
        dismissed = settings.get(DISMISSED_WARNINGS_SETTING, [])
        if not isinstance(dismissed, list):
            dismissed = []
        if kind not in dismissed:
            dismissed = [*dismissed, kind]
            settings.set(DISMISSED_WARNINGS_SETTING, dismissed)
            logger.info("Config-health advisory '{}' dismissed by the user", kind)
    return jsonify({"ok": True, "dismissed": dismissed})


# ``entries`` is the server list that was probed: an answer is only reused while the saved list still equals it.
_media_server_status_cache: dict = {"result": None, "entries": None, "fetched_at": 0.0}
_media_server_status_lock = threading.Lock()
_MEDIA_SERVER_STATUS_TTL = 30  # seconds


def _probe_media_server_entry(entry: dict) -> dict:
    """Probe a single media-server registry entry for the dashboard.

    Returns a wire-friendly summary: id, name, type, enabled flag, url, and
    a coarse ``status`` ("connected" | "unreachable" | "unauthorised" |
    "disabled" | "misconfigured"). Errors are caught and surfaced via
    ``status`` + ``error`` so a single bad server can't break the dashboard.
    """
    from ...servers import ServerRegistry, server_config_from_dict
    from ...utils import redact_secrets

    summary = {
        "id": str(entry.get("id") or ""),
        "name": str(entry.get("name") or ""),
        "type": str(entry.get("type") or "").lower(),
        "enabled": bool(entry.get("enabled", True)),
        "url": str(entry.get("url") or ""),
    }

    if not summary["enabled"]:
        summary["status"] = "disabled"
        return summary

    try:
        cfg = server_config_from_dict(entry)
    except Exception as exc:
        summary["status"] = "misconfigured"
        summary["error"] = redact_secrets(str(exc))
        return summary

    try:
        live = ServerRegistry.build_server(cfg)
    except Exception as exc:
        summary["status"] = "misconfigured"
        summary["error"] = redact_secrets(str(exc))
        return summary

    try:
        result = live.test_connection()
    except Exception as exc:
        summary["status"] = "unreachable"
        summary["error"] = redact_secrets(str(exc))
        return summary

    if result.ok:
        summary["status"] = "connected"
        if result.server_id:
            summary["server_id"] = result.server_id
        return summary

    summary["status"] = "unauthorised" if result.auth_rejected else "unreachable"
    if result.message:
        summary["error"] = redact_secrets(result.message)
    return summary


@api.route("/system/media-servers")
@setup_or_auth_required
def get_media_servers_status() -> Any:
    """Per-server reachability summary for the dashboard.

    Returns one row per configured ``media_servers`` entry, each tagged
    with a status string the UI maps to a coloured badge. Cached for 30s, or until a saved server changes,
    so a busy dashboard doesn't open a TCP connection per refresh; the
    settings UI can call ``/api/servers/<id>/test-connection`` for an
    immediate probe.
    """
    from ..settings_manager import get_settings_manager

    raw = get_settings_manager().get("media_servers") or []
    # A copy: what was probed must not change when the stored list does.
    entries = copy.deepcopy([e for e in raw if isinstance(e, dict)]) if isinstance(raw, list) else []

    now = time.time()
    with _media_server_status_lock:
        cached = _media_server_status_cache["result"]
        probed = _media_server_status_cache["entries"]
        fetched = _media_server_status_cache["fetched_at"]
        if cached is not None and probed == entries and (now - fetched) < _MEDIA_SERVER_STATUS_TTL:
            return jsonify({"servers": cached, "cached": True, "ttl": _MEDIA_SERVER_STATUS_TTL})

    # Probe servers in parallel so N offline servers don't each consume
    # the full timeout serially (cold-cache 3-server probe was 90s with
    # the default 30s timeout). Cap concurrency so a busy install with
    # many servers doesn't burst-spawn worker threads.
    summaries: list[dict] = []
    if entries:
        from concurrent.futures import ThreadPoolExecutor

        max_workers = min(8, max(1, len(entries)))
        with ThreadPoolExecutor(max_workers=max_workers, thread_name_prefix="media-probe") as pool:
            summaries = list(pool.map(_probe_media_server_entry, entries))

    with _media_server_status_lock:
        _media_server_status_cache["result"] = summaries
        _media_server_status_cache["entries"] = entries
        _media_server_status_cache["fetched_at"] = time.time()

    return jsonify({"servers": summaries, "cached": False, "ttl": _MEDIA_SERVER_STATUS_TTL})


@api.route("/system/config")
@api_token_required
def get_config():
    """Get current configuration."""
    try:
        from ...config import MAX_CPU_THREADS, get_cached_config
        from ...config.validation import node_worker_total
        from ..settings_manager import get_settings_manager

        config = get_cached_config()
        settings = get_settings_manager()
        if config is None:
            return jsonify(
                {
                    "plex_url": settings.plex_url or "",
                    "plex_token": "****" if settings.plex_token else "",
                    "plex_config_folder": settings.plex_config_folder or "",
                    "plex_verify_ssl": settings.plex_verify_ssl,
                    "config_error": "Configuration incomplete. Finish the Setup Wizard.",
                    "gpu_config": settings.gpu_config,
                    "gpu_threads": settings.gpu_threads,
                    "cpu_threads": settings.cpu_threads,
                    "cpu_threads_max": MAX_CPU_THREADS,
                    "ffmpeg_threads": settings.get("ffmpeg_threads", 2),
                }
            )

        resp = {
            "plex_url": config.plex_url or "",
            "plex_token": "****" if config.plex_token else "",
            "plex_config_folder": config.plex_config_folder or "",
            "plex_verify_ssl": config.plex_verify_ssl,
            "thumbnail_interval": config.plex_bif_frame_interval,
            "thumbnail_quality": config.thumbnail_quality,
            "regenerate_thumbnails": config.regenerate_thumbnails,
            "gpu_config": config.gpu_config,
            "gpu_threads": config.gpu_threads,
            "cpu_threads": config.cpu_threads,
            "cpu_threads_max": MAX_CPU_THREADS,
            "ffmpeg_threads": config.ffmpeg_threads,
            "log_level": config.log_level,
        }
        if config.gpu_threads == 0 and config.cpu_threads == 0 and not node_worker_total(settings.get_all()):
            resp["config_warning"] = (
                "No workers configured: jobs will remain pending until GPU or CPU workers are added."
            )
        return jsonify(resp)
    except Exception:
        logger.exception(
            "Could not load the runtime config for the API. "
            "The /api/system/config endpoint will return an error until this is resolved. "
            "The app log has the traceback; verify settings.json is readable and valid JSON."
        )
        return jsonify({"error": "Couldn't load configuration"}), 500


_version_cache: dict = {"result": None, "fetched_at": 0.0}
_version_cache_lock = threading.Lock()
_VERSION_CACHE_TTL = 3600  # seconds


def _installed_build() -> dict:
    """Identify the running build from env vars and package metadata alone (no network).

    Returns:
        Dict with current_version and install_type, plus the GIT_BRANCH / GIT_SHA they came
        from (empty when unset or left at the Dockerfile's "unknown" default).
    """
    from ...utils import is_docker_environment
    from ...version_check import get_current_version, parse_version

    git_branch_raw = (os.environ.get("GIT_BRANCH") or "").strip()
    git_sha_raw = (os.environ.get("GIT_SHA") or "").strip()

    # Dockerfile ARG defaults are the literal string "unknown".
    is_local_docker = git_branch_raw == "unknown" and git_sha_raw == "unknown"
    git_branch = "" if git_branch_raw == "unknown" else git_branch_raw
    git_sha = "" if git_sha_raw == "unknown" else git_sha_raw

    if is_local_docker:
        # Local Docker build (Dockerfile defaults, not CI)
        install_type, current_version = "local_docker", "local build"
    elif git_branch.lower().startswith("pr-") and git_sha:
        install_type, current_version = "pr_build", f"PR-{git_branch.split('-', 1)[1]}"
    elif git_branch and git_sha:
        # CI Docker build: a version tag (e.g. 3.4.1) is a release image, any other branch a dev image.
        try:
            parse_version(git_branch)
            install_type, current_version = "docker", git_branch.lstrip("v")
        except ValueError:
            install_type, current_version = "dev_docker", f"{git_branch}@{git_sha[:7]}"
    else:
        # Non-Docker: source checkout or pip install
        install_type = "source" if not is_docker_environment() else "docker"
        current_version = get_current_version()

    return {
        "current_version": current_version,
        "install_type": install_type,
        "git_branch": git_branch,
        "git_sha": git_sha,
    }


def _get_version_info() -> dict:
    """Build version info, using a 1-hour TTL cache for the GitHub API call.

    The installed version and install_type are cheap to compute and never
    change at runtime, but the latest-release lookup hits the GitHub API,
    so we cache the full result for ``_VERSION_CACHE_TTL`` seconds.

    Returns:
        Dict with current_version, latest_version, update_available,
        and install_type.
    """
    with _version_cache_lock:
        if (
            _version_cache["result"] is not None
            and (time.monotonic() - _version_cache["fetched_at"]) < _VERSION_CACHE_TTL
        ):
            return _version_cache["result"]

    from ...version_check import get_branch_head_sha, get_latest_github_release, parse_version

    build = _installed_build()
    install_type = build["install_type"]
    current_version = build["current_version"]
    update_available = False

    if install_type in ("local_docker", "pr_build"):
        # Reference the latest release only: these builds never show the update banner.
        latest_version = get_latest_github_release()
    elif install_type == "dev_docker":
        head_sha = get_branch_head_sha(build["git_branch"])
        if head_sha and not head_sha.startswith(build["git_sha"]):
            update_available = True
        latest_version = f"{build['git_branch']}@{head_sha[:7]}" if head_sha else None
    else:
        latest_version = get_latest_github_release()
        if latest_version:
            try:
                update_available = parse_version(latest_version) > parse_version(current_version)
            except ValueError:
                logger.debug("Could not compare versions for update check")

    result = {
        "current_version": current_version,
        "latest_version": latest_version,
        "update_available": update_available,
        "install_type": install_type,
    }

    with _version_cache_lock:
        _version_cache["result"] = result
        _version_cache["fetched_at"] = time.monotonic()

    return result


def _present_version(info: dict) -> dict:
    """A version check with the words every screen shows: the version's ``label`` and the update ``state``.

    Args:
        info: ``current_version``, ``install_type``, ``latest_version`` and ``update_available``.

    Returns:
        ``info`` plus ``label`` (``v3.4.1``, ``dev@a9c8177``, ``PR-12``, ``local build``) and ``state``
        (``update``, ``current``, ``unreleased`` or ``unknown``).
    """
    current = info["current_version"] or "unknown"
    if info["install_type"] in ("local_docker", "pr_build"):
        state = "unreleased"
    elif info["update_available"]:
        state = "update"
    elif info["latest_version"]:
        state = "current"
    else:
        state = "unknown"
    return {**info, "label": f"v{current}" if current[:1].isdigit() else current, "state": state}


def navbar_version_info() -> dict:
    """The version every page's navbar shows, built without waiting on GitHub.

    Reads the last cached check whatever its age: it only flags a newer release, and the
    startup pre-warm, the Dashboard and Settings refresh it. Until the first check lands it
    falls back to the installed version with no update flag.

    Returns:
        Dict with label, update_available, and latest_version.
    """
    with _version_cache_lock:
        cached = _version_cache["result"]
    info = cached or {**_installed_build(), "latest_version": None, "update_available": False}
    return {
        "label": _present_version(info)["label"],
        "update_available": bool(info["update_available"]),
        "latest_version": info["latest_version"],
    }


@api.route("/system/version")
@setup_or_auth_required
def get_version_info():
    """Get installed version and latest available version.

    Returns:
        JSON with current_version, latest_version, update_available,
        install_type, label and state fields. latest_version may be null if the
        GitHub API is unreachable. Results are cached for 1 hour.
    """
    return jsonify(_present_version(_get_version_info()))


@api.route("/health")
def health_check():
    """Health check endpoint (no auth required)."""
    return jsonify({"status": "healthy"})


# ---------------------------------------------------------------------------
# Log history (reads from the JSONL app.log file)
# ---------------------------------------------------------------------------

_MAX_HISTORY_LINES = 2000
_READ_CHUNK = 64 * 1024  # 64 KB chunks for reverse reading


def _iter_lines_newest_first(path: str) -> Iterator[str]:
    """Yield the lines of *path* from last to first, reading it backwards in chunks. Nothing when it can't be read."""
    try:
        f = open(path, "rb")
    except OSError:
        return

    with f:
        offset = f.seek(0, os.SEEK_END)
        partial = b""
        while offset > 0:
            read_size = min(_READ_CHUNK, offset)
            offset -= read_size
            f.seek(offset)
            chunk_lines = (f.read(read_size) + partial).split(b"\n")
            partial = chunk_lines[0]
            for raw in reversed(chunk_lines[1:]):
                if raw:
                    yield raw.decode("utf-8", errors="replace")
        if partial:
            yield partial.decode("utf-8", errors="replace")


def _parse_log_entry(raw: str) -> dict | None:
    """The log entry on one line of app.log, or None for a traceback line or anything else that isn't an entry."""
    try:
        entry = _json.loads(raw)
    except ValueError:
        return None
    if not isinstance(entry, dict) or not isinstance(entry.get("ts"), str) or not isinstance(entry.get("level"), str):
        return None
    return entry


def _iter_rotated_lines(path: str) -> Iterator[str]:
    """Yield the lines of one rotated log, first to last, as a stream. Stops at whatever can't be read."""
    try:
        with (gzip.open if path.endswith(".gz") else open)(path, "rt", encoding="utf-8", errors="replace") as f:
            yield from f
    except (OSError, EOFError, zlib.error):
        return


def _rotated_logs_newest_first(app_log: str) -> list[str]:
    """The rotated files of app.log, newest first. Their names carry the time each one was rotated."""
    stem = glob.escape(os.path.splitext(app_log)[0])
    plain = glob.glob(f"{stem}.*.log")
    # While a file is being compressed both exist: the plain one is the complete one.
    compressed = [path for path in glob.glob(f"{stem}.*.log.gz") if path.removesuffix(".gz") not in plain]
    return sorted(plain + compressed, reverse=True)


def _newest_of(entries: Iterator[dict], limit: int) -> Iterator[dict]:
    """The newest *limit* entries of an oldest-first stream, with all that share the oldest one's timestamp, newest
    first; then one older entry, if there is one, so the caller can tell. Holds no more than that in memory."""
    kept: deque[dict] = deque()
    older = None
    for entry in entries:
        kept.append(entry)
        while len(kept) > limit and kept[0]["ts"] != kept[-limit]["ts"]:
            older = kept.popleft()
    yield from reversed(kept)
    if older is not None:
        yield older


def _iter_history(wanted: Callable[[dict], bool], limit: int) -> Iterator[dict]:
    """The log entries *wanted* accepts, newest first, from app.log and then its rotated files."""

    def matching(lines: Iterable[str]) -> Iterator[dict]:
        return (entry for entry in map(_parse_log_entry, lines) if entry is not None and wanted(entry))

    app_log = get_app_log_path()
    yield from matching(_iter_lines_newest_first(app_log))
    for path in _rotated_logs_newest_first(app_log):
        yield from _newest_of(matching(_iter_rotated_lines(path)), limit)


@api.route("/logs/history")
@setup_or_auth_required
def get_log_history() -> Any:
    """Return log entries from app.log and its rotated files, newest page first.

    Query params:
        limit: Entries to return (default 500, max 2000). A page also takes every further entry that shares its
            oldest timestamp, because the next page's cursor would skip them.
        level: Minimum log level filter (default: no filter).
        before: ISO timestamp cursor: only return entries older than this.
    """
    try:
        limit = max(1, min(int(request.args.get("limit", 500)), _MAX_HISTORY_LINES))
    except (ValueError, TypeError):
        limit = 500
    min_level = (request.args.get("level") or "").upper()
    before = request.args.get("before", "")
    # Lexical compare of ISO timestamps works only when `before` actually
    # looks like one (digits + colon-separated time). A bogus cursor would
    # otherwise silently filter every entry — confusing for a user who
    # typo'd the URL. Reject with 400 so the bug is visible.
    if before and not _re.match(r"^\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}", before):
        return jsonify({"error": f"Invalid 'before' cursor: {before!r}: expected ISO 8601 timestamp"}), 400
    # app.log separates date and time with a space, which sorts before "T".
    before = before.replace("T", " ", 1)

    min_level_val = LEVEL_ORDER.get(min_level, 0)

    def wanted(entry: dict) -> bool:
        if min_level_val and LEVEL_ORDER.get(entry["level"], 0) < min_level_val:
            return False
        return not before or entry["ts"] < before

    newest_first: list[dict] = []
    has_more = False
    for entry in _iter_history(wanted, limit):
        if len(newest_first) >= limit and entry["ts"] != newest_first[-1]["ts"]:
            has_more = True
            break
        newest_first.append(entry)

    result = newest_first[::-1]
    return jsonify(
        {
            "lines": result,
            "has_more": has_more,
            "oldest_ts": result[0]["ts"] if result else "",
        }
    )


_RELEASES_CACHE: dict = {"result": None, "fetched_at": 0.0, "ttl": 0}
_RELEASES_CACHE_TTL = 3600
# Long enough that an unreachable GitHub costs one Dashboard load its 5 s timeout, short enough to recover soon.
_RELEASES_FAILURE_TTL = 300
# gthread worker: concurrent dashboard loads race to fill the cache.
_RELEASES_CACHE_LOCK = threading.Lock()
_RELEASE_NOTES_BUNDLE = pathlib.Path(__file__).resolve().parents[2] / "release_notes.json"


def _load_bundled_releases() -> list[dict] | None:
    """Read the bundled ``release_notes.json`` produced by ``scripts/refresh_release_notes.py``.

    Returns ``None`` when the bundle is missing or unparseable so callers
    fall back to the live GitHub fetch. The bundle is the fast path —
    docker images ship it pre-generated, so the dashboard's "What's new"
    modal needs no network call and is immune to GitHub-API rate limits.

    Entries here are already in the shape :func:`_fetch_github_releases`
    returns (``version``, ``name``, ``date``, ``body``, ``url``).
    """
    try:
        if not _RELEASE_NOTES_BUNDLE.is_file():
            return None
        data = _json.loads(_RELEASE_NOTES_BUNDLE.read_text(encoding="utf-8"))
    except (OSError, ValueError) as e:
        logger.debug("Could not read bundled release notes at {}: {}", _RELEASE_NOTES_BUNDLE, e)
        return None
    if not isinstance(data, list) or not data:
        return None
    return data


def _store_releases(releases: list[dict], ttl: int) -> None:
    _RELEASES_CACHE.update(result=releases, fetched_at=time.monotonic(), ttl=ttl)


def _cached_releases() -> list[dict] | None:
    cached = _RELEASES_CACHE["result"]
    if cached is None or time.monotonic() - _RELEASES_CACHE["fetched_at"] >= _RELEASES_CACHE["ttl"]:
        return None
    return cached


def _fetch_github_releases() -> list[dict]:
    """Return the app's recent releases, preferring the in-image bundle.

    Resolution order:

    1. **In-memory cache**: an hour for a list that loaded, a few minutes after a failed fetch.
    2. **Bundled JSON** (``media_preview_generator/release_notes.json``,
       refreshed by ``scripts/refresh_release_notes.py`` at release prep):
       zero network, instant.
    3. **Live GitHub API**, 5s timeout, for images and source checkouts without the bundle.

    The request is made outside ``_RELEASES_CACHE_LOCK``: callers that arrive while it runs get the previous list
    (empty on a cold start) instead of queueing behind it.

    Returns:
        List of dicts with version, name, date, body (markdown), url.
    """
    cached = _cached_releases()
    if cached is not None:
        return cached

    with _RELEASES_CACHE_LOCK:
        cached = _cached_releases()
        if cached is not None:
            return cached

        bundled = _load_bundled_releases()
        if bundled is not None:
            _store_releases(bundled, _RELEASES_CACHE_TTL)
            return bundled

        # Stored as a failure before asking: that is what others get meanwhile, and what stays if the request fails.
        stale = _RELEASES_CACHE["result"] or []
        _store_releases(stale, _RELEASES_FAILURE_TTL)

    import requests as req

    try:
        resp = req.get(
            release_notes.RELEASES_URL,
            headers={"User-Agent": "media-preview-generator"},
            params={"per_page": release_notes.PAGE_SIZE},
            timeout=5,
        )
        resp.raise_for_status()
        entries = release_notes.app_releases(resp.json())
    except Exception as e:
        logger.debug("Failed to fetch GitHub releases: {}", e)
        return stale
    _store_releases(entries, _RELEASES_CACHE_TTL)
    return entries


# ``get_current_version``'s "version unknown" fallbacks. They parse, so storing one would make every release look new.
_UNKNOWN_VERSIONS = ("0.0.0", "0.0.0.dev0")


def _version_to_mark_seen(current: str) -> str | None:
    """The ``last_seen_version`` to store for a user who has seen everything the running build contains.

    Args:
        current: The running build's version.

    Returns:
        ``current`` when it is a version number; for a build that isn't one (``dev@sha``, ``PR-42``,
        ``local build``) the newest known release, so the stored value can always be compared. None when the version
        is unknown or no release is known: store nothing and try again later.
    """
    from ...version_check import parse_version

    if not current or current in _UNKNOWN_VERSIONS:
        return None
    try:
        parse_version(current)
        return current
    except ValueError:
        pass

    parsed: list[tuple[tuple[int, int, int], str]] = []
    for entry in _fetch_github_releases():
        version = (entry or {}).get("version") or ""
        try:
            parsed.append((parse_version(version), version))
        except ValueError:
            continue
    return max(parsed)[1] if parsed else None


@api.route("/system/whats-new")
@setup_or_auth_required
def get_whats_new():
    """Return changelog entries the user hasn't seen yet.

    Compares the current running version against ``last_seen_version``
    stored in settings.  On first install (no ``last_seen_version``),
    silently marks the running build as seen and returns nothing.
    """
    from ..settings_manager import get_settings_manager

    settings = get_settings_manager()
    version_info = _get_version_info()
    current = version_info.get("current_version", "")

    if not current or current in (*_UNKNOWN_VERSIONS, "local build"):
        return jsonify({"has_new": False, "entries": []})

    last_seen = settings.get("last_seen_version", "")

    if not last_seen:
        baseline = _version_to_mark_seen(current)
        if baseline:
            settings.update({"last_seen_version": baseline})
        return jsonify({"has_new": False, "entries": []})

    if last_seen == current:
        return jsonify({"has_new": False, "entries": []})

    from ...version_check import parse_version

    # A stored value that isn't a version number (``dev@sha``, a hand edit) counts as older than every release, so
    # the notes still show after an upgrade.
    try:
        last_seen_parsed = parse_version(last_seen)
    except ValueError:
        last_seen_parsed = parse_version("0.0.0")

    unseen = []
    for entry in _fetch_github_releases():
        v = entry["version"]
        if not v:
            continue
        try:
            if parse_version(v) > last_seen_parsed:
                unseen.append(entry)
        except ValueError:
            continue

    return jsonify({"has_new": len(unseen) > 0, "entries": unseen})


@api.route("/system/whats-new/dismiss", methods=["POST"])
@setup_or_auth_required
def dismiss_whats_new() -> Any:
    """Mark the running build's changelog as seen (:func:`_version_to_mark_seen`).

    A build without a version number stores the newest release, so the notes don't come back on every visit.
    """
    from ..settings_manager import get_settings_manager

    seen = _version_to_mark_seen(_get_version_info().get("current_version", ""))
    if seen:
        get_settings_manager().update({"last_seen_version": seen})
    return jsonify({"ok": True})


# Folders considered system-internal — never browsable through the UI even
# though docker would happily mount them. The picker is for media + config
# folders, not /proc inspection.
_BROWSE_DENYLIST = (
    "/proc",
    "/sys",
    "/dev",
    "/run",
    "/var/run",
    "/var/log",
    "/boot",
    # Sensitive container-host dirs the picker should never surface:
    # the picker is for media + config folders, not credential discovery.
    # /home is intentionally allowed — many users mount their library
    # under /home/<user>/Media or similar.
    "/etc",
    "/root",
)


def _is_in_denylist(path: str) -> bool:
    """True when the canonical path lives under one of the system dirs."""
    p = os.path.normpath(path)
    for prefix in _BROWSE_DENYLIST:
        if p == prefix or p.startswith(prefix + "/"):
            return True
    return False


@api.route("/system/browse")
@api_token_required
def browse_directories():
    """List sub-directories (and optionally video files) of an absolute path.

    Used by the folder-picker modal. By default lists directories only —
    every legacy caller (path-mapping locals, Plex config folder) stores a
    directory. The Manual Generation picker passes ``include_files=1`` so the
    user can also pick an individual video file.

    Query params:
        path: absolute path to list (default ``/``).
        show_hidden: ``1`` to include dot-prefixed entries (default ``0``).
        include_files: ``1`` to also return video files (default ``0``).

    Returns JSON:
        ``{"path": str, "parent": str|null, "entries": [{"name", "path",
        "is_dir"}], "error": str|null}``
    """
    raw_path = (request.args.get("path") or "/").strip() or "/"
    show_hidden = request.args.get("show_hidden") in ("1", "true", "yes")
    include_files = request.args.get("include_files") in ("1", "true", "yes")

    if "\x00" in raw_path:
        return jsonify({"path": "/", "parent": None, "entries": [], "error": "Invalid path"}), 400

    if not raw_path.startswith("/"):
        return jsonify({"path": "/", "parent": None, "entries": [], "error": "Path must be absolute"}), 400

    try:
        canonical = os.path.realpath(raw_path)
    except OSError as exc:
        return jsonify({"path": raw_path, "parent": None, "entries": [], "error": str(exc)}), 400

    if _is_in_denylist(canonical):
        return jsonify({"path": canonical, "parent": None, "entries": [], "error": "Path is not browsable"}), 403

    if not os.path.exists(canonical):
        return jsonify({"path": canonical, "parent": None, "entries": [], "error": "Folder not found"}), 404
    if not os.path.isdir(canonical):
        return jsonify({"path": canonical, "parent": None, "entries": [], "error": "Not a directory"}), 400

    parent = None if canonical == "/" else os.path.dirname(canonical) or "/"

    from ...utils import VIDEO_EXTENSIONS

    try:
        with os.scandir(canonical) as it:
            entries = []
            for entry in it:
                if not show_hidden and entry.name.startswith("."):
                    continue
                try:
                    is_dir = entry.is_dir()
                    is_link = entry.is_symlink()
                except OSError:
                    continue
                if not is_dir:
                    # Only surface files when asked, and only playable video —
                    # a flat media folder shouldn't drown the picker in .nfo,
                    # .srt and artwork.
                    if not include_files:
                        continue
                    if os.path.splitext(entry.name)[1].lower() not in VIDEO_EXTENSIONS:
                        continue
                child = os.path.join(canonical, entry.name)
                if _is_in_denylist(child):
                    continue
                # A link is listed only when it leads somewhere browsable.
                if is_link and (not os.path.exists(child) or _is_in_denylist(os.path.realpath(child))):
                    continue
                entries.append({"name": entry.name, "path": child, "is_dir": is_dir})
    except PermissionError:
        return jsonify({"path": canonical, "parent": parent, "entries": [], "error": "Permission denied"}), 403
    except OSError as exc:
        return jsonify({"path": canonical, "parent": parent, "entries": [], "error": str(exc)}), 500

    # Directories first, then files, each alphabetical — the conventional
    # file-browser ordering.
    entries.sort(key=lambda e: (not e["is_dir"], e["name"].lower()))
    return jsonify({"path": canonical, "parent": parent, "entries": entries, "error": None})
