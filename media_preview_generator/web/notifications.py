"""Notification center source registry.

Assembles the list of active system notifications shown in the dashboard
bell-icon dropdown.  Each notification has a stable ``id`` so users can
dismiss it permanently (persisted in ``settings.json`` via
``settings_manager.dismissed_notifications``) without being unsuppressed
when the warning body evolves between releases.

``_SOURCES`` lists where the cards come from. ``GET /api/system/notifications`` answers without signing in only until
setup is complete (``auth.setup_or_auth_required``).

Session-only dismissals live in ``_SESSION_DISMISSED`` (process memory,
cleared on restart); permanent dismissals live in ``settings.json``.
"""

from __future__ import annotations

import os
import re
import threading
from collections.abc import Callable
from typing import Any

from loguru import logger

from ..jobs.gpu_fallback import GPU_FALLBACK_STREAK, get_gpu_fallback_tracker, is_gpu_notification_id, notification_id
from . import settings_manager

VULKAN_SOFTWARE_FALLBACK_ID = "vulkan_software_fallback"
TIMEZONE_MISCONFIGURED_ID = "timezone_misconfigured"
NVIDIA_DRIVER_MISSING_ID = "nvidia_driver_missing"
SCHEMA_MIGRATION_ID = "schema_migration_completed"
MEDIA_MOUNT_UNHEALTHY_ID = "media_mount_unhealthy"
LIBRARY_HEALTH_NOT_SHOWING_ID = "library_health_not_showing"
LIBRARY_HEALTH_CHECK_FAILED_ID = "library_health_check_failed"
RESULTS_VERSIONS_ID = "results_versions"
WORKER_GROUPS_SWITCHED_OFF_ID = "worker_groups_switched_off"

CREDITS_ON_CPU_ID_PREFIX = "credits_on_cpu_"
# ``node:<node id>:<kind>``, one per node in an alert state; the kind is a key of ``_NODE_CARD_TEXT``.
NODE_ID_PREFIX = "node:"
# The ``<state>`` of a Plex database node's card when it reports a new id its key must confirm.
NODE_UNCONFIRMED = "unconfirmed"

# The cards with one fixed id each. True: it can only be hidden until the next restart, because the problem it reports
# comes and goes and a permanent dismissal would hide the next occurrence too (one an older version stored is ignored).
_FIXED_CARD_IDS: dict[str, bool] = {
    NVIDIA_DRIVER_MISSING_ID: False,
    VULKAN_SOFTWARE_FALLBACK_ID: False,
    TIMEZONE_MISCONFIGURED_ID: False,
    SCHEMA_MIGRATION_ID: False,
    WORKER_GROUPS_SWITCHED_OFF_ID: False,
    LIBRARY_HEALTH_NOT_SHOWING_ID: False,
    MEDIA_MOUNT_UNHEALTHY_ID: True,
    LIBRARY_HEALTH_CHECK_FAILED_ID: True,
    RESULTS_VERSIONS_ID: True,
}

# An id comes back in the dismiss URL and is kept, so one made per GPU or per node is held to what its builder writes.
_GPU_CARD_ID_RE = re.compile(r"[A-Za-z0-9_.-]{1,128}")
_NODE_CARD_ID_RE = re.compile(r"node:[0-9a-f]{1,64}:([a-z_]{1,32})")


def _is_gpu_card(notification_id_value: str) -> bool:
    return is_gpu_notification_id(notification_id_value) or notification_id_value.startswith(CREDITS_ON_CPU_ID_PREFIX)


def is_known_notification_id(notification_id_value: str) -> bool:
    """Whether ``build_active_notifications`` can return a card with this id.

    A permanently dismissed id is stored in ``settings.json``, so the open-ended ids are held to a length and a
    character set.
    """
    if notification_id_value in _FIXED_CARD_IDS:
        return True
    if node_card := _NODE_CARD_ID_RE.fullmatch(notification_id_value):
        return node_card.group(1) in {*NODE_CARD_KINDS, NODE_UNCONFIRMED}
    return _is_gpu_card(notification_id_value) and _GPU_CARD_ID_RE.fullmatch(notification_id_value) is not None


def is_session_only_dismissal(notification_id_value: str) -> bool:
    """Whether a card can only be hidden until the next restart, as every card made per GPU or per node is."""
    per_device = _is_gpu_card(notification_id_value) or notification_id_value.startswith(NODE_ID_PREFIX)
    return _FIXED_CARD_IDS.get(notification_id_value, per_device)


_SESSION_DISMISSED: set[str] = set()
_SESSION_DISMISSED_LOCK = threading.Lock()
# The media folders with a problem when last asked, as (path, issue). ``_SESSION_DISMISSED_LOCK`` guards it.
_LAST_MOUNT_ISSUES: set[tuple[str, str]] = set()


def _session_is_dismissed(notification_id: str) -> bool:
    with _SESSION_DISMISSED_LOCK:
        return notification_id in _SESSION_DISMISSED


def dismiss_session(notification_id: str) -> None:
    """Mark a notification as dismissed for the current process only.

    Cleared on container restart.  Used by the "Dismiss" button in the
    bell-icon dropdown when users want to hide a notification now but
    might want to see it again next time the app restarts.
    """
    with _SESSION_DISMISSED_LOCK:
        _SESSION_DISMISSED.add(notification_id)
    logger.debug("notifications: session-dismissed {}", notification_id)


def undismiss_session(notification_id: str) -> None:
    """Clear a session-dismissed notification (used by reset button)."""
    with _SESSION_DISMISSED_LOCK:
        _SESSION_DISMISSED.discard(notification_id)


def reset_session() -> None:
    """Clear all session-only dismissals."""
    with _SESSION_DISMISSED_LOCK:
        _SESSION_DISMISSED.clear()
        _LAST_MOUNT_ISSUES.clear()


def _vulkan_failures() -> list[tuple[dict[str, Any], Any]]:
    """The detected GPUs that can't use Vulkan, each with its check; empty when none is known to fail."""
    from ..gpu import vulkan_check
    from ..gpu.cache import ensure_gpu_cache

    try:
        gpus = list(ensure_gpu_cache())
        checks = vulkan_check.get_vulkan_checks(gpus)
    except Exception as exc:  # the card still shows, with the general text
        logger.debug("Couldn't check why Vulkan is unavailable for the notification: {}", exc)
        return []
    return [(gpu, check) for gpu, check in zip(gpus, checks, strict=True) if check is not None and not check.ok]


def _vulkan_card_body(failures: list[tuple[dict[str, Any], Any]]) -> str:
    """The bell card's body: what this means, why, what to do (plain text escaped; NVIDIA keeps its detailed HTML)."""
    from markupsafe import escape

    from ..gpu import vulkan_diagnosis
    from ..gpu.enumeration import VULKAN_WEBGPU_VENDORS

    several = len(failures) > 1
    effects = []
    if any(gpu.get("type") in VULKAN_WEBGPU_VENDORS for gpu, _ in failures):
        effects.append("Credits text is read on the CPU: just as accurate, slower.")
    from ..gpu.vulkan_probe import dv5_needs_vulkan

    # When no failing GPU needs Vulkan for Profile 5, the card is only up because the CPU does.
    made_on = "" if any(dv5_needs_vulkan(gpu) for gpu, _ in failures) else " made on the CPU"
    effects.append(f"Dolby Vision Profile 5 previews{made_on} get a green and purple tint.")
    effects.append("Previews and Intro & Credits still use the GPU.")
    html = "<strong>What this means</strong><ul>" + "".join(f"<li>{escape(e)}</li>" for e in effects) + "</ul>"

    why_items, fix_items = [], []
    for gpu, check in failures:
        name = escape(gpu.get("name") or gpu.get("type") or "GPU")
        if check.cause.startswith("nvidia_"):
            detail = vulkan_diagnosis.nvidia_body_html(
                check.cause, vulkan_diagnosis.diagnose_vulkan_environment(), gpu.get("name") or "NVIDIA GPU"
            )
            why_items.append(detail)
            continue
        fix = (
            "Nothing, if the CPU keeps up. A host OS update with a newer kernel fixes it."
            if (check.cause == "kernel_too_old")
            else check.fix
        )
        why_items.append(f"{f'<strong>{name}:</strong> ' if several else ''}{escape(check.why)}")
        fix_items.append(f"{f'<strong>{name}:</strong> ' if several else ''}{escape(fix)}")
    html += "<strong>Why</strong>" + _paragraph_or_list(why_items)
    if fix_items:
        html += "<strong>What to do</strong>" + _paragraph_or_list(fix_items)
    return html


def _paragraph_or_list(items: list[str]) -> str:
    """One item as a paragraph, several as a list: a one-bullet list reads as if something is missing."""
    if len(items) == 1:
        return f"<p class='mb-2'>{items[0]}</p>"
    return "<ul>" + "".join(f"<li>{item}</li>" for item in items) + "</ul>"


def _build_vulkan_software_fallback_notification() -> dict[str, Any] | None:
    """Return a notification dict when the Vulkan probe fell back to software.

    Returns ``None`` when Vulkan is healthy, or when no GPU that can't use it needs it for Dolby Vision Profile 5
    (``dv5_needs_vulkan``) and no CPU worker makes previews: the card is about Profile 5 (each GPU's own Vulkan line in
    GPU device tuning still says why Vulkan is missing). A GPU worker's CPU retry after a failed GPU run can then still
    tint a Profile 5 file; that file's job log says so. When a GPU's check says why it can't use Vulkan, the card names
    that GPU and the cause. Otherwise (no GPU known to fail) it keeps the general Dolby Vision text from
    ``gpu.vulkan_diagnosis.get_vulkan_info``.
    """
    from ..gpu import vulkan_diagnosis

    info = vulkan_diagnosis.get_vulkan_info()
    warning_html = info.get("warning")
    if not warning_html:
        return None

    card = {
        "id": VULKAN_SOFTWARE_FALLBACK_ID,
        "severity": "warning",
        "title": "Dolby Vision Profile 5 previews will have the wrong colors",
        "body_html": warning_html,
        "dismissable": True,
        "source": "vulkan_probe",
        "device": info.get("device"),
    }
    from ..gpu.vulkan_probe import dv5_needs_vulkan

    failures = _vulkan_failures()
    if (
        failures
        and not any(dv5_needs_vulkan(gpu) for gpu, _ in failures)
        and not vulkan_diagnosis.cpu_preview_workers_configured()
    ):
        return None
    if not failures:
        return card
    if len(failures) == 1:
        gpu, check = failures[0]
        card["title"] = (
            f"{gpu.get('name') or gpu.get('type')} can't use Vulkan: {check.title[:1].lower()}{check.title[1:]}"
        )
    else:
        card["title"] = f"Vulkan isn't working on {len(failures)} GPUs"
    card["body_html"] = _vulkan_card_body(failures)
    card["action"] = {"href": "/settings#section-processing", "label": "Open GPU check"}
    return card


def _build_nvidia_driver_missing_notification() -> dict[str, Any] | None:
    """Return a notification dict when an NVIDIA GPU is passed in without its driver (issue #419), else None."""
    from markupsafe import escape

    from ..gpu.detect import NVIDIA_DRIVER_MISSING_FIX, NVIDIA_DRIVER_MISSING_WHY, nvidia_gpu_without_driver

    if not nvidia_gpu_without_driver():
        return None
    return {
        "id": NVIDIA_DRIVER_MISSING_ID,
        "severity": "warning",
        "title": "NVIDIA GPU passed in without its driver",
        "body_html": (
            f"<p class='mb-2'>{escape(NVIDIA_DRIVER_MISSING_WHY)}</p>"
            f"<strong>What to do</strong><p class='mb-0'>{escape(NVIDIA_DRIVER_MISSING_FIX[:1].upper())}"
            f"{escape(NVIDIA_DRIVER_MISSING_FIX[1:])}</p>"
        ),
        "dismissable": True,
        "source": "gpu_detection",
    }


def _build_timezone_misconfigured_notification() -> dict[str, Any] | None:
    """Return a notification dict when the container is running UTC without TZ.

    Reuses the warning HTML produced by ``system_info.get_timezone_info``
    so there's a single source of truth for the remediation text.
    """
    from .system_info import get_timezone_info

    info = get_timezone_info()
    warning_html = info.get("warning")
    if not warning_html:
        return None

    return {
        "id": TIMEZONE_MISCONFIGURED_ID,
        "severity": "warning",
        "title": "Timezone not configured",
        "body_html": warning_html,
        "dismissable": True,
        "source": "timezone_probe",
    }


def _build_schema_migration_notification() -> dict[str, Any] | None:
    """One-shot card shown after run_migrations actually moved the schema.

    Reads ``_pending_migration_notice`` from settings.json — set by
    ``upgrade._migrate_schema`` — and renders a friendly "we migrated your
    config" card with a pointer at the .bak file. Dismissing the card
    clears the flag so it never reappears (see ``dismiss_schema_migration_notice``).
    """
    from markupsafe import escape

    notice = settings_manager.get_settings_manager().get("_pending_migration_notice")
    if not isinstance(notice, dict):
        return None
    from_v = notice.get("from")
    to_v = notice.get("to")
    backup = notice.get("backup") or ""
    # Name the backup only while it is on disk: later saves prune old backups, and notices written by older
    # versions name a file that was never created.
    if not (isinstance(backup, str) and os.path.isfile(backup)):
        backup = ""
    notes = notice.get("notes") or []
    notes_html = ""
    if isinstance(notes, list) and notes:
        # cursor: pointer is wired via .notification-bell-wrapper .notification-details summary
        # in style.css — inline style would be stripped by sanitizeNotificationHtml.
        notes_html = (
            "<details class='mt-2'><summary class='small text-muted'>"
            "What changed</summary><ul class='small mb-0'>"
            + "".join(f"<li>{escape(n)}</li>" for n in notes)
            + "</ul></details>"
        )
    backup_html = (
        f"<div class='small mt-2'>A backup of your previous settings is at <code>{escape(backup)}</code>. "
        "You only need it to roll back.</div>"
        if backup
        else ""
    )
    earlier = notice.get("earlier_backup") or ""
    if backup and isinstance(earlier, str) and os.path.isfile(earlier):
        backup_html += (
            "<div class='small mt-2'>An update was interrupted, and settings.json changed before it ran again. "
            f"The copy from before the first try is at <code>{escape(earlier)}</code>.</div>"
        )
    # A retry boot finishes a migration whose schema bump already happened,
    # so there is no version move to report — printing "from v14 to v14" (or
    # "from v? to v?") reads like a bug. Lead with the change itself instead.
    if from_v is None or to_v is None or from_v == to_v:
        headline = "<p class='mb-0'>Your settings were updated.</p>"
    else:
        headline = f"<p class='mb-0'>Your settings were updated from version {from_v} to {to_v}.</p>"
    body = f"{headline}{backup_html}{notes_html}"
    return {
        "id": SCHEMA_MIGRATION_ID,
        "severity": "info",
        "title": "Settings migrated",
        "body_html": body,
        "dismissable": True,
        "source": "schema_migration",
    }


def dismiss_schema_migration_notice() -> None:
    """Clear the one-shot migration flag from settings.

    Called by the notification dismiss endpoint when the user closes the
    "Settings migrated" card. Survives a restart (the flag stays gone),
    unlike session-only dismissals.
    """

    sm = settings_manager.get_settings_manager()
    if sm.get("_pending_migration_notice") is not None:
        sm.set("_pending_migration_notice", None)


def _unread_switched_off_worker_groups() -> list[dict]:
    """The records of worker groups switched off at load that the user hasn't dismissed."""

    records = settings_manager.get_settings_manager().get("worker_groups_switched_off")
    records = records if isinstance(records, list) else []
    return [record for record in records if isinstance(record, dict) and not record.get("dismissed")]


def _build_switched_off_worker_groups_notification() -> dict[str, Any] | None:
    """The card naming each worker group this app can't use (``SettingsManager._repair_hand_written_worker_groups``)."""
    from markupsafe import escape

    from ..worker_groups import WORKERS_URL

    records = _unread_switched_off_worker_groups()
    if not records:
        return None
    items = []
    for record in records:
        group = record.get("group")
        name = (group.get("name") or group.get("id")) if isinstance(group, dict) else None
        items.append(f"<li>{escape(name or 'Worker groups')}: {escape(record.get('reason') or '')}</li>")
    return {
        "id": WORKER_GROUPS_SWITCHED_OFF_ID,
        "severity": "warning",
        "title": "Worker groups switched off",
        "body_html": "<p class='mb-1'>This app can't use these worker groups from settings.json, so they are "
        f"switched off:</p><ul class='small mb-1'>{''.join(items)}</ul>"
        "<p class='small mb-0'>Their settings are kept in settings.json. Add them again under Settings → Workers.</p>",
        "dismissable": True,
        "source": "worker_groups",
        "action": {"href": WORKERS_URL, "label": "Open Workers"},
    }


def dismiss_switched_off_worker_groups() -> None:
    """Mark the switched-off groups as read: the card goes, their settings stay, and a new one shows again."""

    sm = settings_manager.get_settings_manager()
    records = sm.get("worker_groups_switched_off")
    if isinstance(records, list):
        sm.set("worker_groups_switched_off", [{**r, "dismissed": True} for r in records if isinstance(r, dict)])


# Per ``media_mount_issues`` issue: what the card says of one folder, of several, and what to do about it.
_MOUNT_ISSUE_TEXT = {
    "not_answering": ("isn't answering", "aren't answering", "Check the share or disk on the host."),
    "empty": (
        "is empty inside the container",
        "are empty inside the container",
        "Mount the share, then restart the container.",
    ),
    "missing": (
        "doesn't exist inside the container",
        "don't exist inside the container",
        "Check the volume mount and the path mapping on the Servers page.",
    ),
}


def _undismiss_mounts_card_for(issues: set[tuple[str, str]]) -> None:
    """Show a dismissed media folder card again when a folder has a problem it didn't have when last asked."""
    with _SESSION_DISMISSED_LOCK:
        if issues - _LAST_MOUNT_ISSUES:
            _SESSION_DISMISSED.discard(MEDIA_MOUNT_UNHEALTHY_ID)
        _LAST_MOUNT_ISSUES.clear()
        _LAST_MOUNT_ISSUES.update(issues)


def _build_unhealthy_media_mounts_notification() -> dict[str, Any] | None:
    """The card naming each media folder this app can't use, and what to do about it.

    An ``empty`` folder is the stale bind mount signature: jobs don't find files that exist on the host.
    """
    from ..config import media_mount_issues

    issues = media_mount_issues(settings_manager.get_settings_manager().get("media_servers", []))
    _undismiss_mounts_card_for({(issue["path"], issue["issue"]) for issue in issues})
    if not issues:
        return None

    folders: dict[str, list[str]] = {}
    for issue in issues:
        folders.setdefault(issue["issue"], []).append(issue["path"])
    lines = []
    for kind, paths in folders.items():
        one, several, fix = _MOUNT_ISSUE_TEXT[kind]
        names = " and ".join(filter(None, [", ".join(paths[:-1]), paths[-1]]))
        lines.append(f"{names} {one if len(paths) == 1 else several}. {fix}")
    lines.append("Jobs for files there wait or fail until this is fixed.")
    return {
        "id": MEDIA_MOUNT_UNHEALTHY_ID,
        "severity": "warning",
        "title": "Can't read a media folder" if len(issues) == 1 else f"Can't read {len(issues)} media folders",
        "body_html": "<p class='mb-0'>If the share is mounted on the host, the container started before it was. Recreate "
        "the container, or give the media volume slave bind-mount propagation so it picks up later mounts.</p>"
        if "empty" in folders
        else "",
        "sections": [{"text": line} for line in lines],
        "dismissable": True,
        "dismiss_title": "Hide until a folder has a new problem",
        "source": "media_mount_health",
    }


def _credits_on_cpu_notification_id(key: str) -> str:
    return CREDITS_ON_CPU_ID_PREFIX + re.sub(r"[^A-Za-z0-9_.-]+", "_", key)


def _build_credits_on_cpu_notifications() -> list[dict[str, Any]]:
    """One warning card per GPU whose credit text self-test failed, so its credits are read on the CPU until restart."""
    from markupsafe import escape

    from ..markers.credits.textdet_helper import credits_on_cpu_devices

    devices = credits_on_cpu_devices()
    if not devices:
        return []
    names = {state.key: state.name for state in get_gpu_fallback_tracker().states()}
    cards = []
    for device in devices:
        key = device["key"]
        name = names.get(key) or key
        driver_suspect = bool(device.get("driver_suspect"))
        body = (
            f"<p class='{'mb-1' if driver_suspect else 'mb-0'}'>In its accuracy check, {escape(device['reason'])}. "
            "A GPU that reads text wrong could put credits markers in the wrong place, so credits on this GPU are "
            "read on the CPU until the app restarts. That's slower, but the markers are just as accurate. "
            "Previews still use the GPU.</p>"
        )
        if driver_suspect:
            body += (
                "<p class='mb-0 small text-muted'>This usually points to a GPU driver problem. Check the host's "
                'kernel log for GPU hangs (<code>dmesg | grep -iE "i915|amdgpu|GPU HANG"</code>), then restart '
                "the app.</p>"
            )
        cards.append(
            {
                "id": _credits_on_cpu_notification_id(key),
                "severity": "warning",
                "title": f"Credits are being read on the CPU on {name}",
                "body_html": body,
                "dismissable": True,
                "source": "credits_text_selftest",
                "device": key,
            }
        )
    return cards


def _build_gpu_keeps_failing_notifications() -> list[dict[str, Any]]:
    """One warning card per GPU whose last ``GPU_FALLBACK_STREAK`` files all needed the CPU fallback.

    The streak lives in ``jobs.gpu_fallback`` (fed by every GPU worker, across jobs); the card goes when that GPU
    finishes a file on its own again, and its session dismissal is lifted then so a later streak shows again.
    """
    from markupsafe import escape

    cards = []
    for state in get_gpu_fallback_tracker().flagged():
        node_id = _gpu_streak_node_id(state.key)
        if node_id is None:
            todo = "Check the GPU driver, and the GPU in Settings → Processing options → GPU device tuning."
        else:
            todo = f"Check the GPU driver on {_node_name(node_id)}, then Rescan GPUs on its Nodes page."
        body = (
            f"<p class='mb-0'>{escape(state.name)} couldn't process the last {GPU_FALLBACK_STREAK} files, so they "
            f"ran on the CPU (slower). Last reason: {escape(state.last_reason or 'GPU processing failed')}. "
            f"{escape(todo)}</p>"
        )
        card = {
            "id": notification_id(state.key),
            "severity": "warning",
            "title": "GPU keeps failing: files are running on the CPU",
            "body_html": body,
            "dismissable": True,
            "source": "gpu_fallback_streak",
            "device": state.key,
        }
        if node_id is not None:
            card["action"] = {"href": f"/nodes#node-{node_id}", "label": "Open node"}
        cards.append(card)
    return cards


def _gpu_streak_node_id(key: str) -> str | None:
    """The node a GPU streak key (``node:<id>:<device>``, from a node worker) belongs to; None for this app's GPU."""
    if not key.startswith("node:"):
        return None
    node_id = key.split(":", 2)[1]
    return node_id or None


def _node_name(node_id: str) -> str:
    """The node's name for a card, or "the node" once it is gone."""
    from ..nodes.registry import get_registry

    try:
        view = get_registry().view(node_id)
    except Exception as exc:
        logger.debug("node name for a GPU card unavailable: {}", exc)
        view = None
    return view.name if view is not None and view.name else "the node"


def _not_showing_by_plex_server() -> dict[str, int]:
    """Previews Plex isn't showing, per Plex server id, from the last stored check."""
    from ..library_health.models import CellState, Feature
    from ..library_health.store import default_store

    counts: dict[str, int] = {}
    for server in default_store().load():
        if server.type != "plex":
            continue
        total = sum(
            cell.not_showing
            for lib in server.libraries
            if (cell := lib.cells.get(Feature.PREVIEWS)) is not None and cell.state is CellState.COUNTED
        )
        if total > 0:
            counts[server.server_id] = total
    return counts


def _build_library_health_not_showing_notification() -> dict[str, Any] | None:
    """Previews made on disk that Plex hasn't flagged, so it doesn't show them; links to Review & fix.

    Hidden while Library Health is already asking Plex to re-read them. The body names no libraries or files: until
    setup is complete, the bell answers without signing in.
    """
    from urllib.parse import quote

    from ..library_health.runner import get_runner

    progress = get_runner().progress()
    if progress is not None and progress.kind == "reread":
        return None
    counts = _not_showing_by_plex_server()
    if not counts:
        return None

    total = sum(counts.values())
    href = f"/library-health?fix={quote(next(iter(counts)), safe='')}" if len(counts) == 1 else "/library-health"
    if total == 1:
        title = "1 preview is made but Plex isn't showing it"
        body = (
            "<p class='mb-0'>The preview file is on disk, but Plex hasn't re-read that video since, so it doesn't "
            "know about it. Review &amp; fix asks Plex to re-read it; nothing new is made.</p>"
        )
    else:
        title = f"{total:,} previews are made but Plex isn't showing them"
        body = (
            "<p class='mb-0'>The preview files are on disk, but Plex hasn't re-read those videos since, so it doesn't "
            "know about them. Review &amp; fix asks Plex to re-read them; nothing new is made.</p>"
        )
    return {
        "id": LIBRARY_HEALTH_NOT_SHOWING_ID,
        "severity": "warning",
        "title": title,
        "body_html": body,
        "action": {"label": "Review & fix", "href": href},
        "dismissable": True,
        "source": "library_health",
    }


def _build_library_health_check_failed_notification() -> dict[str, Any] | None:
    """The latest Library Health check failed, for the whole run or for a server.

    Session-only dismissal: the next check that works clears it anyway. The error text stays on the Library Health
    page, which needs login.
    """
    from ..library_health.runner import get_runner

    runner = get_runner()
    if not (runner.last_error() or runner.failed_servers()):
        return None
    return {
        "id": LIBRARY_HEALTH_CHECK_FAILED_ID,
        "severity": "warning",
        "title": "Library Health check failed",
        "body_html": "<p class='mb-0'>The last check couldn't finish. Library Health shows why.</p>",
        "action": {"label": "Open Library Health", "href": "/library-health"},
        "dismissable": True,
        "source": "library_health",
    }


_NODE_CARD_TEXT = {
    # kind (the node's state, or its cause when that has a card of its own, ``_node_card_kind``):
    # (title, what to do when the node has no reason, action label, where on the node dialog the action lands)
    "offline": (
        "{name} is offline",
        "Check that the node is running and that this app can reach it.",
        "Open Nodes",
        "",
    ),
    # It answered: offline only until its restart is done.
    "restarting": (
        "{name} is restarting",
        "It gets no files until it is back.",
        "Open Nodes",
        "",
    ),
    # It answered too: it only holds this app back for a while (too many wrong keys from here).
    "rate_limited": (
        "{name} asks this app to wait",
        "Something else at this app's address has an old key: give it the right one, or stop it.",
        "Open Nodes",
        "",
    ),
    "update_needed": (
        "{name} needs an update",
        "Update the node so its version matches this app.",
        "Open Nodes",
        "health",
    ),
    # A worker node ahead of this app: this app is the one to update. Setup Health's version row says so too.
    "app_behind": (
        "Update this app for {name}",
        "The node runs a newer version. Update this app so its version matches the node.",
        "Open Nodes",
        "health",
    ),
    "key_refused": (
        "{name} refused the key",
        "Copy the node's key into its settings on the Nodes page.",
        "Fix key",
        "settings",
    ),
    "access_problem": (
        "{name} can't see your media",
        "Its workers are paused until it can see your media again. Run Test access and fix its folder mappings.",
        "Test access",
        # The Media tab, with Test access started.
        "media/test",
    ),
    "gpu_lost": (
        "{name} lost its GPU",
        "Its CPU workers keep running. Check the GPU driver on the node.",
        "Open Nodes",
        "health",
    ),
    "no_ffmpeg": (
        "{name} can't find FFmpeg",
        "Nothing is sent to it until FFmpeg is installed there.",
        "Open Nodes",
        "health",
    ),
    "duplicate": (
        "{name} is added twice",
        "Nothing is sent to it until one of the two is removed.",
        "Open Nodes",
        # Its Remove button.
        "settings",
    ),
    "temp_problem": (
        "{name} can't use its temp folder",
        "Nothing is sent to it until it can write to its temp folder again.",
        "Open Nodes",
        "health",
    ),
}


# Every ``<kind>`` a node card id can end in (``is_known_notification_id`` accepts these).
NODE_CARD_KINDS = tuple(_NODE_CARD_TEXT)


def node_notification_id(node_id: str, kind: str) -> str:
    """The bell card id for one node in one state (``_node_card_kind``)."""
    return f"{NODE_ID_PREFIX}{node_id}:{kind}"


def _node_card_kind(state: str, cause: str) -> str:
    """Which card a node gets: its state, or its cause when that has a card of its own.

    An offline node that answered (restarting, asks this app to wait) and a worker node ahead of this app get their own
    card and id, so dismissing "is restarting" doesn't hide the "is offline" that follows when the node never comes
    back.
    """
    from ..nodes.registry import (
        OFFLINE_RATE_LIMITED,
        OFFLINE_RESTARTING,
        STATE_OFFLINE,
        STATE_UPDATE_NEEDED,
        UPDATE_APP_BEHIND,
    )

    carded = {
        OFFLINE_RESTARTING: STATE_OFFLINE,
        OFFLINE_RATE_LIMITED: STATE_OFFLINE,
        UPDATE_APP_BEHIND: STATE_UPDATE_NEEDED,
    }
    return cause if cause and carded.get(cause) == state else state


def _build_node_notifications() -> list[dict[str, Any]]:
    """One card per node in use that is offline, needs an update, refused the key, can't see media, lost its GPU,
    has no FFmpeg, is added twice or can't use its temp folder, plus one for a Plex database node whose new id waits
    for its key to be typed again.

    A node nothing uses (no switched-on worker group with a member on it, no switched-on Plex server with its Plex
    database node switched on pointing at it) raises no card: whatever its state, no work waits on it.

    The id carries the card's kind (``_node_card_kind``), so a dismissed "offline" card doesn't hide a later "refused
    the key" one; the session dismissal of a kind the node has left is lifted, so the next time it happens the card
    shows again.
    """
    from markupsafe import escape

    from ..nodes.registry import get_registry
    from ..nodes.settings import node_users

    views = get_registry().views()
    settings = settings_manager.get_settings_manager()
    groups, servers = settings.worker_groups, settings.get("media_servers")
    cards = []
    for view in views:
        kind = _node_card_kind(view.state, view.cause)
        for other in NODE_CARD_KINDS:
            if other != kind:
                undismiss_session(node_notification_id(view.id, other))
        users = node_users(view.id, groups, servers, switched_on_only=True)
        if not view.plex_db_unconfirmed:
            undismiss_session(node_notification_id(view.id, NODE_UNCONFIRMED))
        elif users["servers"]:
            cards.append(_unconfirmed_node_card(view.id, view.name or "A node"))
        text = _NODE_CARD_TEXT.get(kind)
        if text is None or not any(users.values()):
            continue
        title, todo, label, target = text
        name = view.name or "A node"
        # The node's reason already ends with what to do, so the card's own line is only for a node without one.
        body = view.reason or todo
        href = f"/nodes#node-{view.id}/{target}" if target else f"/nodes#node-{view.id}"
        cards.append(
            {
                "id": node_notification_id(view.id, kind),
                "severity": "warning",
                "title": title.format(name=name),
                "body_html": f"<p class='mb-0'>{escape(body)}</p>",
                "dismissable": True,
                "source": "nodes",
                "action": {"href": href, "label": label},
            }
        )
    return cards


def _unconfirmed_node_card(node_id: str, name: str) -> dict[str, Any]:
    """The card for a Plex database node that reports a new id (``NodeRegistry.plex_db_hold``)."""
    return {
        "id": node_notification_id(node_id, NODE_UNCONFIRMED),
        "severity": "warning",
        "title": f"{name} reports a new id",
        "body_html": "<p class='mb-0'>This app sends it no Plex database work until you confirm it is the same Plex. "
        "Type the node's key again on its Settings tab.</p>",
        "dismissable": True,
        "source": "nodes",
        "action": {"href": f"/nodes#node-{node_id}/settings", "label": "Type the key again"},
    }


def _build_results_versions_notification() -> dict[str, Any] | None:
    """The card that offers to redo older results, one section per feature with a pending offer; None when none."""
    from ..results_versions.report import build_reports

    sections = []
    for row in build_reports():
        if row.offer != "pending" or not row.show:
            continue
        text = f"{row.label}: {row.improvement}. {row.line}" if row.improvement else row.line
        base = f"/api/results-versions/{row.key}"
        sections.append(
            {
                "text": text,
                "buttons": [
                    {
                        "label": "Redo them",
                        "post": f"{base}/redo",
                        "done": {
                            "title": "Job started",
                            "text": f"Redo older {row.label.lower()} is on the Dashboard.",
                        },
                        "failed": "start the redo",
                    },
                    {"label": "Keep", "post": f"{base}/keep", "failed": "keep the results"},
                ],
            }
        )
    if not sections:
        return None
    return {
        "id": RESULTS_VERSIONS_ID,
        "severity": "info",
        "title": "This update improves results",
        "body_html": "",
        "sections": sections,
        "dismissable": True,
        "dismiss_title": "Same as Keep for every feature in this card",
        "dismissed_text": "Older results are kept.",
        "source": "results_versions",
    }


# Where the bell's cards come from, in the order it shows them, each with what the log calls it when it fails. The
# lambdas look the builder up when called, so a test can replace one.
_SOURCES: tuple[tuple[str, Callable[[], list[Any]]], ...] = (
    ("the NVIDIA driver", lambda: [_build_nvidia_driver_missing_notification()]),
    ("Vulkan", lambda: [_build_vulkan_software_fallback_notification()]),
    ("the timezone", lambda: [_build_timezone_misconfigured_notification()]),
    ("the settings upgrade", lambda: [_build_schema_migration_notification()]),
    ("the worker groups", lambda: [_build_switched_off_worker_groups_notification()]),
    ("the media folders", lambda: [_build_unhealthy_media_mounts_notification()]),
    ("previews that Plex isn't showing", lambda: [_build_library_health_not_showing_notification()]),
    ("the last Library Health check", lambda: [_build_library_health_check_failed_notification()]),
    ("credits read on the CPU", lambda: _build_credits_on_cpu_notifications()),
    ("GPUs that keep failing", lambda: _build_gpu_keeps_failing_notifications()),
    ("the nodes", lambda: _build_node_notifications()),
    ("results from earlier versions", lambda: [_build_results_versions_notification()]),
)

# The sources that failed when last asked. Every open page asks once a minute, so only the first failure is a warning.
_FAILING_SOURCES: set[str] = set()


def _notification_sources() -> list[dict[str, Any]]:
    """Every source's cards. A source that fails is logged and left out, so it can't hide the others' cards."""
    cards: list[dict[str, Any]] = []
    for name, build in _SOURCES:
        try:
            built = build()
        except Exception as exc:
            logger.log(
                "DEBUG" if name in _FAILING_SOURCES else "WARNING",
                "Couldn't load the notification about {}: {}: {}. The other notifications still show.",
                name,
                type(exc).__name__,
                exc,
            )
            _FAILING_SOURCES.add(name)
            continue
        _FAILING_SOURCES.discard(name)
        cards.extend(card for card in built if card is not None)
    return cards


def build_active_notifications(
    dismissed_permanent: list[str] | None = None,
) -> list[dict[str, Any]]:
    """Return the list of notifications the UI should currently display.

    Filters out any notification whose ID is in ``dismissed_permanent``
    (from ``settings.json``) or in the in-process session dismissal set.
    A session-only card (``is_session_only_dismissal``) is never hidden by ``dismissed_permanent``, and says so in
    ``permanent_dismissable``: the bell then offers no "Dismiss permanently", which the route would refuse.

    Args:
        dismissed_permanent: IDs the user has permanently dismissed.

    Returns:
        List of active notification dicts, each with at minimum
        ``id``, ``severity``, ``title``, ``body_html``, ``dismissable``,
        ``permanent_dismissable``.
    """
    persisted = set(dismissed_permanent or [])
    notifications: list[dict[str, Any]] = []
    for entry in _notification_sources():
        notif_id = entry.get("id")
        if not notif_id:
            continue
        entry["permanent_dismissable"] = not is_session_only_dismissal(notif_id)
        if notif_id in persisted and entry["permanent_dismissable"]:
            logger.debug("notifications: {} suppressed (permanently dismissed)", notif_id)
            continue
        if _session_is_dismissed(notif_id):
            logger.debug("notifications: {} suppressed (session dismissed)", notif_id)
            continue
        notifications.append(entry)
    return notifications
